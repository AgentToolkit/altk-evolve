import argparse
import logging
import os
import socket
import sys
import threading
import uvicorn
from typing import Any

from pydantic import ValidationError, field_validator
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, DotEnvSettingsSource, EnvSettingsSource, PydanticBaseSettingsSource, SettingsConfigDict

if __name__ == "__main__":
    # `python -m altk_evolve.frontend.mcp`. The evolve-mcp command does this in altk_evolve.launch,
    # before importing this module: Evolve's settings objects are built when the imports below run,
    # so --local, --home and EVOLVE_PROXY have to be applied first.
    from altk_evolve.local import prepare_server

    prepare_server(sys.argv[1:])

import litellm  # noqa: E402

from altk_evolve.frontend.mcp.mcp_server import app, get_client, mcp  # noqa: E402
from altk_evolve.local import start_llm_check  # noqa: E402
from altk_evolve.frontend.mcp.http_transport import create_resilient_sse_app  # noqa: E402
from altk_evolve.retention.scheduler import retention_runtime  # noqa: E402

logger = logging.getLogger("evolve-mcp")

# Where the stdio launcher serves the web UI and REST API.
DASHBOARD_HOST = "127.0.0.1"
DASHBOARD_PORT = 8000


def _is_truthy_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def warmup_mcp_runtime() -> None:
    """Pre-initialize MCP backend state to reduce first-tool-call latency."""
    logger.info("Warming up MCP runtime...")
    get_client()
    logger.info("MCP runtime warmup complete")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the Evolve MCP server")
    parser.add_argument(
        "--transport",
        choices=("stdio", "sse"),
        default="stdio",
        help="MCP transport to use (default: stdio)",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host for SSE transport (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8201,
        help="Port for SSE transport (default: 8201)",
    )
    parser.add_argument(
        "--dashboard",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            f"With stdio transport, also serve the web UI and REST API on http://{DASHBOARD_HOST}:{DASHBOARD_PORT} "
            "(default: on; EVOLVE_DASHBOARD=false turns it off). The API has no authentication."
        ),
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help=(
            "Run for one user on this machine, from a home directory: settings from <home>/config.env, "
            "data and database under <home>, retrieval injection, telemetry off. Settings already in the "
            "environment win. On whenever $EVOLVE_HOME is set."
        ),
    )
    parser.add_argument(
        "--home",
        metavar="DIR",
        help="The home directory for --local (default: $EVOLVE_HOME, else ~/.evolve). Implies --local.",
    )
    return parser


def _blank_is_unset(value: Any) -> Any:
    # env_ignore_empty drops only an exactly empty value; treat whitespace-only the same way.
    return None if isinstance(value, str) and not value.strip() else value


class _EnvSource(EnvSettingsSource):
    def prepare_field_value(self, field_name: str, field: FieldInfo, value: Any, value_is_complex: bool) -> Any:
        return super().prepare_field_value(field_name, field, _blank_is_unset(value), value_is_complex)


class _DotEnvSource(DotEnvSettingsSource):
    def prepare_field_value(self, field_name: str, field: FieldInfo, value: Any, value_is_complex: bool) -> Any:
        return super().prepare_field_value(field_name, field, _blank_is_unset(value), value_is_complex)


class _DashboardSettings(BaseSettings):
    """EVOLVE_DASHBOARD, read like every other EVOLVE_ setting: the environment, then `.env`.

    It is a pydantic bool, like the other EVOLVE_ switches, so `f`, `n`, `no` and `off` mean off.
    An empty or whitespace-only value counts as unset, so it doesn't hide a value in `.env`.
    """

    model_config = SettingsConfigDict(env_prefix="EVOLVE_", env_file=".env", extra="ignore", env_ignore_empty=True)
    dashboard: bool | None = None

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return init_settings, _EnvSource(settings_cls), _DotEnvSource(settings_cls), file_secret_settings

    @field_validator("dashboard", mode="before")
    @classmethod
    def _strip(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


def _dashboard_enabled(flag: bool | None) -> bool:
    """The command-line flag wins; otherwise EVOLVE_DASHBOARD, which defaults to on.

    An unrecognised value turns the dashboard off: a mistyped off switch must not leave an
    unauthenticated listener running.
    """
    if flag is not None:
        return flag
    try:
        setting = _DashboardSettings().dashboard
    except ValidationError as exc:
        value = exc.errors()[0].get("input")
        logger.warning(
            "EVOLVE_DASHBOARD=%r is not a boolean (use true or false); leaving the dashboard off. Pass --dashboard to turn it on.",
            value,
        )
        return False
    return True if setting is None else setting


def _http_url(host: str, port: int) -> str:
    """The dashboard's URL, with an IPv6 host in brackets (RFC 3986), e.g. http://[::1]:8000/."""
    return f"http://[{host}]:{port}/" if ":" in host else f"http://{host}:{port}/"


class _DashboardServer(uvicorn.Server):
    """Announces the dashboard once its socket is bound, so the log never claims a port it lost."""

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if self.started:
            bound = [sock.getsockname() for server in self.servers for sock in server.sockets or ()]
            host, port = bound[0][:2] if bound else (self.config.host, self.config.port)
            logger.warning(
                "Evolve dashboard and REST API listening on %s without authentication: any local process can "
                "read and change memories. Disable with --no-dashboard or EVOLVE_DASHBOARD=false.",
                _http_url(host, port),
            )


def run_api_server(host: str = DASHBOARD_HOST, port: int = DASHBOARD_PORT) -> None:
    """Run the FastAPI server for UI and API in a background thread."""
    # log_level="warning" keeps uvicorn's own logging (access logs go to stdout) off the
    # MCP stdio channel.
    server = _DashboardServer(uvicorn.Config(app, host=host, port=port, log_level="warning"))
    try:
        server.run()
    except SystemExit:
        # uvicorn logs the bind error (e.g. the port is in use) and exits; only this thread stops.
        pass
    except Exception as e:
        logger.error(f"Failed to start UI server: {e}")
        return
    if not server.started:
        # A bind failure lands here via SystemExit; a failed app lifespan startup returns
        # from run() without one. uvicorn has already logged the cause in both cases.
        logger.warning("Evolve dashboard did not start on %s. The MCP server keeps running over stdio.", _http_url(host, port))


def run_sse_server(host: str, port: int) -> None:
    """Run the MCP server over SSE with disconnect-tolerant teardown."""
    if _is_truthy_env("EVOLVE_MCP_WARMUP", True):
        try:
            warmup_mcp_runtime()
        except Exception as exc:
            # Keep startup resilient: failed warmup should not block server boot.
            logger.warning("MCP warmup failed; continuing without warmup: %s", exc)

    uvicorn.run(
        create_resilient_sse_app(mcp),
        host=host,
        port=port,
        lifespan="on",
        timeout_graceful_shutdown=3,
        ws="websockets-sansio",
    )


def main(argv: list[str] | None = None):
    """
    Main entry point for the server. ``argv`` defaults to the command line.

    ``--local`` and ``--home`` are applied before this module is imported (by altk_evolve.launch, or
    at the top of this module under ``python -m``); here they are only parsed.
    """
    args = _build_parser().parse_args(argv)

    # LiteLLM prints a banner to stdout whenever a request fails, and over stdio stdout is the MCP
    # channel. The failure itself still reaches the logs, as an exception.
    litellm.suppress_debug_info = True
    start_llm_check()

    try:
        with retention_runtime(get_client()):
            if args.transport == "stdio":
                if _dashboard_enabled(args.dashboard):
                    # Start the HTTP API/UI server in a daemon thread so it dies when the parent dies
                    api_thread = threading.Thread(target=run_api_server, daemon=True)
                    api_thread.start()
                else:
                    logger.info("Evolve dashboard disabled; serving MCP over stdio only.")
                # Start FastMCP using stdio (which blocks)
                mcp.run()
            else:
                if args.dashboard:
                    logger.warning("--dashboard applies to the stdio transport only; the SSE server does not serve the dashboard.")
                run_sse_server(args.host, args.port)
    except KeyboardInterrupt:
        logger.info("MCP server stopped by user (KeyboardInterrupt)")
        sys.exit(0)


if __name__ == "__main__":
    main()
