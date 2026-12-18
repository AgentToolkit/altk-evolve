"""Running Evolve for one user on this machine, from one home directory and one settings file.

Evolve reads its settings from the environment (and ``EVOLVE_*`` ones from a ``.env`` in the
working directory), and its defaults put data where it is started: ``evolve_data`` and
``entities.sqlite.db`` are relative paths. Running it as a long-lived local server, and reviewing
what it learned with the ``evolve`` CLI, therefore needed the same environment, the same working
directory and absolute paths in both. ``--local`` (on ``evolve-mcp`` and ``evolve``, and on whenever
``$EVOLVE_HOME`` is set) replaces that with:

- a home directory: ``--home``, else ``$EVOLVE_HOME``, else ``~/.evolve``;
- one settings file, ``<home>/config.env``, loaded into the process environment, so it can hold the
  model name and the provider's credentials as well as ``EVOLVE_*`` settings. (A ``.env`` covers
  only the ``EVOLVE_*`` settings Evolve's config classes read: ``EVOLVE_MODEL_NAME`` and LiteLLM's
  credentials are read from the environment itself.);
- defaults for what is still unset: the filesystem backend with its data and database under the
  home directory, retrieval injection, and OpenTelemetry off.

A variable already in the environment wins over the file, and the file wins over the defaults.

``EVOLVE_PROXY`` (``inherit``, ``none`` or a URL) chooses the proxy for Evolve's own outbound
connections, with or without ``--local``. It exists because an agent routed through a local proxy,
such as Cortex, passes ``HTTPS_PROXY`` to everything it starts, an MCP server included.

A server started with ``--local`` also checks, in the background, that its models answer, and says
so on stderr; ``EVOLVE_LLM_CHECK`` turns that on or off, with or without ``--local``.

Both run before anything imports Evolve's configuration: its settings objects are built when their
modules are imported, so the environment has to be ready first.
"""

from __future__ import annotations

import ipaddress
import os
import re
import stat
import sys
import threading
from collections.abc import Iterable, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

HOME_ENV = "EVOLVE_HOME"
DEFAULT_HOME = "~/.evolve"
SETTINGS_FILE = "config.env"
HOOKS_FILE = "evolve.hooks.yaml"
PROXY_ENV = "EVOLVE_PROXY"
# Every spelling an HTTP client may read. httpx, requests and botocore read both cases.
PROXY_VARS = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy")
LLM_CHECK_ENV = "EVOLVE_LLM_CHECK"
# Seconds a model has to answer the startup check: long enough for a slow gateway, short enough to
# report a hung connection while you're still looking at the terminal.
LLM_CHECK_TIMEOUT = 20.0
# Variable names whose values are secrets, to keep out of a reported error.
_SECRET_NAME = re.compile(r"(API_?KEY|TOKEN|SECRET|PASSWORD)", re.IGNORECASE)

# The credentials LiteLLM reads for a model's provider, by the model string's prefix, for the
# missing-credentials warning. Not exhaustive: a prefix that isn't here gets no warning.
_PROVIDER_CREDENTIALS: dict[str, tuple[str, ...]] = {
    "litellm_proxy": ("LITELLM_PROXY_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "azure": ("AZURE_API_KEY", "AZURE_AD_TOKEN"),
    "bedrock": ("AWS_ACCESS_KEY_ID", "AWS_PROFILE", "AWS_BEARER_TOKEN_BEDROCK", "AWS_WEB_IDENTITY_TOKEN_FILE"),
    "gemini": ("GEMINI_API_KEY",),
    "watsonx": ("WATSONX_APIKEY", "WATSONX_API_KEY", "WATSONX_TOKEN"),
    "groq": ("GROQ_API_KEY",),
}


@dataclass
class LocalSetup:
    """What ``apply_local`` did, for the startup report."""

    home: Path
    settings_file: Path
    settings_loaded: bool
    from_file: list[str] = field(default_factory=list)
    defaults: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def resolve_home(home: str | os.PathLike[str] | None = None, environ: MutableMapping[str, str] | None = None) -> Path:
    """``home``, else ``$EVOLVE_HOME``, else ``~/.evolve``, as an absolute path."""
    environ = os.environ if environ is None else environ
    raw = os.fspath(home) if home is not None else (environ.get(HOME_ENV, "").strip() or DEFAULT_HOME)
    return Path(raw).expanduser().resolve()


def apply_local(home: str | os.PathLike[str] | None = None, environ: MutableMapping[str, str] | None = None) -> LocalSetup:
    """Prepare ``environ`` for a local Evolve rooted at ``home``. See the module docstring."""
    environ = os.environ if environ is None else environ
    from dotenv import dotenv_values
    from dotenv.variables import parse_variables

    root = resolve_home(home, environ)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings = root / SETTINGS_FILE
    setup = LocalSetup(home=root, settings_file=settings, settings_loaded=settings.is_file())

    if setup.settings_loaded:
        if settings.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            setup.warnings.append(f"{settings} can be read by other users, and it may hold API keys: chmod 600 {settings}")
        values: dict[str, str | None] = {}
        for key, value in dotenv_values(settings, interpolate=False).items():
            # ${VAR} takes VAR's value as the merge below does: the environment's, even an empty one,
            # else the file's. (python-dotenv's own expansion puts the file first, so a reference to a
            # setting the environment overrides would get the value that isn't used.)
            values[key] = None if value is None else "".join(atom.resolve({**values, **environ}) for atom in parse_variables(value))
        for key, value in values.items():
            # A variable already in the environment wins, even an empty one: HTTPS_PROXY= is a choice.
            if value is None or key in environ:
                continue
            environ[key] = value
            setup.from_file.append(key)

    defaults = {
        "EVOLVE_BACKEND": "filesystem",
        "EVOLVE_DATA_DIR": str(root / "data"),
        "EVOLVE_SQLITE_PATH": str(root / "evolve.sqlite.db"),
        "EVOLVE_INJECTION_MODE": "retrieval",
        "EVOLVE_OTEL_ENABLED": "false",
    }
    # Evolve reads EVOLVE_SQLITE_PATH before EVOLVE_SQLITE_URI, so a default path would hide a database
    # the URI already names.
    if environ.get("EVOLVE_SQLITE_URI", "").strip():
        del defaults["EVOLVE_SQLITE_PATH"]
    # Evolve has no "no hooks" value: an empty EVOLVE_HOOKS_CONFIG falls through to ./evolve.hooks.yaml
    # and ~/.config/evolve/hooks.yaml. So the home directory's file is used when there is one, and the
    # usual lookup otherwise.
    if (root / HOOKS_FILE).is_file():
        defaults["EVOLVE_HOOKS_CONFIG"] = str(root / HOOKS_FILE)
    for key, value in defaults.items():
        if key not in environ:
            environ[key] = value
            setup.defaults[key] = value
    # So anything started from here runs locally too, from the same home (see local_from_environment).
    environ[HOME_ENV] = str(root)
    return setup


def local_from_environment(environ: MutableMapping[str, str] | None = None) -> bool:
    """Whether ``$EVOLVE_HOME`` is set (to anything but blanks), which turns ``--local`` on: one line
    in a shell profile, ``export EVOLVE_HOME=~/.evolve``, then saves giving the flag to every
    command. Nothing else in Evolve reads ``EVOLVE_HOME``."""
    environ = os.environ if environ is None else environ
    return bool(environ.get(HOME_ENV, "").strip())


def apply_proxy(environ: MutableMapping[str, str] | None = None) -> str | None:
    """Apply ``EVOLVE_PROXY`` to ``environ`` and return the proxy Evolve will use, if any.

    ``inherit`` (or unset) leaves the proxy variables alone; ``none`` removes them, so every
    connection Evolve makes goes direct; a URL makes it Evolve's proxy. It applies to all of
    Evolve's outbound connections (its LLM calls, and also, say, downloading its embedding model),
    because clients read the proxy from the environment.

    ``none`` also sets ``NO_PROXY=*``. With no proxy variable set, urllib, and httpx through it,
    fall back to the system's proxy settings on macOS and Windows; a ``NO_PROXY`` that bypasses
    every host keeps them from doing so.

    ``EVOLVE_PROXY`` itself is then removed from ``environ``. urllib, requests and botocore read
    every variable ending in ``_proxy`` as the proxy for the scheme its prefix names, so left in
    place it would read to them as a proxy for ``evolve://`` URLs.
    """
    environ = os.environ if environ is None else environ
    choice = environ.get(PROXY_ENV, "").strip()
    if choice and choice.lower() not in ("inherit", "none"):
        try:
            parts = urlsplit(choice)
            valid = parts.scheme in ("http", "https", "socks5", "socks5h") and bool(parts.hostname)
        except ValueError:  # such as an unclosed [ in an IPv6 address
            valid = False
        if not valid:
            raise ValueError(
                f"{PROXY_ENV} must be inherit, none or a proxy URL such as http://proxy.example:3128, got {redact_url(choice)!r}"
            )
        for key in PROXY_VARS:
            environ.pop(key, None)
        for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
            environ[key] = choice
    elif choice.lower() == "none":
        for key in PROXY_VARS:
            environ.pop(key, None)
        environ["NO_PROXY"] = environ["no_proxy"] = "*"
    environ.pop(PROXY_ENV, None)
    return effective_proxy(environ)


def proxy_for(scheme: str, environ: MutableMapping[str, str] | None = None) -> str | None:
    """The proxy a request from Evolve to a ``scheme`` URL would use, chosen as urllib and httpx
    choose it: ``<scheme>_proxy``, else ``all_proxy`` (which httpx reads); for each, the lowercase
    spelling wins over the uppercase one when both are set, even when it is empty. ``NO_PROXY``,
    which depends on the destination, isn't considered."""
    environ = os.environ if environ is None else environ
    for name in (scheme, "all"):
        lower = environ.get(f"{name}_proxy")
        value = (lower if lower is not None else environ.get(f"{name.upper()}_PROXY", "")).strip()
        if value:
            return value
    return None


def effective_proxy(environ: MutableMapping[str, str] | None = None) -> str | None:
    """The proxy an HTTPS request from Evolve, such as an LLM call, would use."""
    return proxy_for("https", environ)


def redact_url(url: str) -> str:
    """``url`` with any user name and password in it replaced by ``***``, for printing: a proxy URL
    may carry the proxy's credentials."""
    return re.sub(r"^([A-Za-z][A-Za-z0-9+.-]*://)?[^/?#]*@", lambda m: f"{m.group(1) or ''}***@", url)


def describe_proxies(environ: MutableMapping[str, str] | None = None) -> str:
    """The proxies for HTTPS and HTTP requests, for the startup report, without credentials."""
    https, http = proxy_for("https", environ), proxy_for("http", environ)
    if https == http:
        return redact_url(https) if https else "none (direct)"
    return f"{redact_url(https) if https else 'none (direct)'} for https, {redact_url(http) if http else 'none (direct)'} for http"


def is_loopback(url: str) -> bool:
    try:
        host = urlsplit(url if "://" in url else f"http://{url}").hostname or ""
    except ValueError:  # malformed: not this check's to report; the connection will fail on its own
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _llm_setting(name: str, environ: MutableMapping[str, str]) -> str | None:
    """A field of altk_evolve.config.llm's LLMSettings, read as it reads it: from the environment,
    else from a ``.env`` in the working directory. (Its defaults read the environment only.)"""
    value = environ.get(name, "").strip()
    if value:
        return value
    from dotenv import dotenv_values

    return (dotenv_values(".env").get(name) or "").strip() or None


def guidelines_model(environ: MutableMapping[str, str] | None = None) -> str:
    """The model guideline generation will use, chosen as altk_evolve.config.llm chooses it."""
    environ = os.environ if environ is None else environ
    if value := _llm_setting("EVOLVE_GUIDELINES_MODEL", environ):
        return value
    for key in ("EVOLVE_TIPS_MODEL", "EVOLVE_MODEL_NAME"):
        value = environ.get(key, "").strip()
        if value:
            return value
    return "gpt-4o"


def custom_llm_provider(environ: MutableMapping[str, str] | None = None) -> str | None:
    """The provider Evolve's LLM calls name, if any, chosen as altk_evolve.config.llm chooses it."""
    environ = os.environ if environ is None else environ
    if value := _llm_setting("EVOLVE_CUSTOM_LLM_PROVIDER", environ):
        return value
    return "openai" if environ.get("OPENAI_BASE_URL") or environ.get("OPENAI_API_KEY") else None


def missing_credentials(model: str, environ: MutableMapping[str, str] | None = None) -> tuple[str, ...]:
    """The credential variables ``model``'s provider takes when none of them is set, else (). The
    provider is the one Evolve's calls name, else the model's prefix, as LiteLLM chooses it."""
    environ = os.environ if environ is None else environ
    provider = custom_llm_provider(environ) or (model.split("/", 1)[0] if "/" in model else "openai")
    wanted = _PROVIDER_CREDENTIALS.get(provider, ())
    if any(environ.get(key, "").strip() for key in wanted):
        return ()
    return wanted


def startup_warnings(environ: MutableMapping[str, str] | None = None, proxy_chosen: bool | None = None) -> list[str]:
    """Warnings worth printing whenever a server starts, local or not. ``proxy_chosen`` says
    whether EVOLVE_PROXY was set, which apply_proxy consumes; without it, ``environ`` is asked."""
    environ = os.environ if environ is None else environ
    if proxy_chosen is None:
        proxy_chosen = bool(environ.get(PROXY_ENV, "").strip())
    warnings = []
    for scheme, which in (
        ("https", "Evolve's outbound connections, its LLM calls included,"),
        ("http", "Evolve's connections to http:// URLs, such as a Phoenix endpoint,"),
    ):
        proxy = proxy_for(scheme, environ)
        if proxy and is_loopback(proxy) and not proxy_chosen:
            warnings.append(
                f"{which} go through the local proxy {redact_url(proxy)}. "
                f"If that is Cortex or another proxy recording agent traffic, set {PROXY_ENV}=none; "
                f"set {PROXY_ENV}=inherit to keep it and silence this warning."
            )
            break
    model = guidelines_model(environ)
    if wanted := missing_credentials(model, environ):
        warnings.append(f"No credentials for {model}: set {' or '.join(wanted)}, or guideline generation will fail.")
    return warnings


def report(setup: LocalSetup | None, environ: MutableMapping[str, str] | None = None, proxy_chosen: bool | None = None) -> list[str]:
    """The lines the server prints at startup. Values of credentials are never printed."""
    environ = os.environ if environ is None else environ
    lines = []
    if setup is not None:
        source = (
            f"{setup.settings_file} ({len(setup.from_file)} set from it)"
            if setup.settings_loaded
            else f"none ({setup.settings_file} not found)"
        )
        lines += [
            f"Evolve home: {setup.home}",
            f"  settings file: {source}",
            f"  backend: {environ.get('EVOLVE_BACKEND', '')}, data: {environ.get('EVOLVE_DATA_DIR', '')}",
            f"  database: {environ.get('EVOLVE_SQLITE_PATH') or environ.get('EVOLVE_SQLITE_URI', '')}",
            f"  injection mode: {environ.get('EVOLVE_INJECTION_MODE', '')}",
            f"  hooks: {environ.get('EVOLVE_HOOKS_CONFIG') or 'the usual lookup (./evolve.hooks.yaml, ~/.config/evolve/hooks.yaml)'}",
        ]
    lines.append(f"  model: {guidelines_model(environ)}")
    lines.append(f"  proxy: {describe_proxies(environ)}")
    lines += [f"warning: {w}" for w in ((setup.warnings if setup else []) + startup_warnings(environ, proxy_chosen))]
    return lines


def llm_check_enabled(environ: MutableMapping[str, str] | None = None) -> bool:
    """Whether a starting server checks that its models answer. ``EVOLVE_LLM_CHECK`` decides when
    it is set (``false``, ``0``, ``no``, ``off``, ``f`` and ``n`` turn it off, as they do Evolve's
    other switches; anything else, on). Otherwise it is on with ``--local``, which sets
    ``$EVOLVE_HOME``, and off without."""
    environ = os.environ if environ is None else environ
    raw = environ.get(LLM_CHECK_ENV, "").strip().lower()
    if raw:
        return raw not in ("false", "0", "no", "off", "f", "n")
    return local_from_environment(environ)


def check_models(
    models: Iterable[str], custom_llm_provider: str | None = None, environ: MutableMapping[str, str] | None = None
) -> list[str]:
    """Send each of ``models``, once each, one small request the way Evolve's LLM calls go: with
    ``custom_llm_provider``, and through the proxy the environment sets. Return a line for each:
    how long it took to answer, or a warning saying why it didn't.

    Each request carries a random word, so a gateway that caches replies has to reach the model
    rather than answer from its cache. No retries, and a timeout of ``LLM_CHECK_TIMEOUT``."""
    import time
    import uuid

    import litellm

    environ = os.environ if environ is None else environ
    proxy = effective_proxy(environ)
    via = f" through the proxy {redact_url(proxy)}" if proxy else ""
    lines = []
    for model in dict.fromkeys(m for m in models if m):
        started = time.monotonic()
        try:
            litellm.completion(
                model=model,
                messages=[{"role": "user", "content": f"Reply with the word OK. (check {uuid.uuid4().hex[:12]})"}],
                custom_llm_provider=custom_llm_provider,
                max_tokens=16,
                timeout=LLM_CHECK_TIMEOUT,
                num_retries=0,
            )
        except Exception as exc:
            lines.append(f"warning: LLM check: {model} did not answer{via} ({time.monotonic() - started:.1f} s): {_brief(exc, environ)}")
        else:
            lines.append(f"LLM check: {model} answered{via} in {time.monotonic() - started:.1f} s")
    return lines


def _brief(exc: BaseException, environ: MutableMapping[str, str]) -> str:
    """``exc`` in one line, at most 300 characters: without LiteLLM's repetition, with the error it
    started from when that says more (LiteLLM's "Connection error." hides, say, a certificate that
    didn't verify), and with any credential's value taken out, since a provider's error may quote
    the key it was given."""
    name = type(exc).__name__
    text = " ".join(str(exc).split())
    # "litellm.AuthenticationError: AuthenticationError: OpenAIException - ..." and a closing
    # "Handle with `litellm.InternalServerError`."
    text = re.sub(r"^litellm\.(\w+): (?:\1: )?", r"\1: ", text)
    text = re.sub(r"\s*Handle with `litellm\.\w+`\.?$", "", text)
    if not text.startswith(name):
        text = f"{name}: {text}" if text else name
    root, seen = exc, {id(exc)}
    while True:
        nxt = root.__cause__ if root.__cause__ is not None else (None if root.__suppress_context__ else root.__context__)
        if nxt is None or id(nxt) in seen:
            break
        root = nxt
        seen.add(id(root))
    detail = " ".join(str(root).split())
    if root is not exc and detail and detail not in text:
        text = f"{text.rstrip('.')}. Caused by {type(root).__name__}: {detail}"
    secrets = {v for k, v in environ.items() if _SECRET_NAME.search(k) and len(v.strip()) >= 6}
    secrets |= {environ[k] for keys in _PROVIDER_CREDENTIALS.values() for k in keys if len(environ.get(k, "").strip()) >= 6}
    for value in sorted(secrets, key=len, reverse=True):
        text = text.replace(value, "<redacted>")
    # A URL's user name and password, such as a proxy's credentials in a connection error.
    text = re.sub(r"\b([A-Za-z][A-Za-z0-9+.-]*://)[^/?#\s]*@", r"\1***@", text)
    return text if len(text) <= 300 else text[:299] + "…"


def start_llm_check(environ: MutableMapping[str, str] | None = None) -> threading.Thread | None:
    """If ``llm_check_enabled``, check Evolve's models (``check_models``) in a background thread, so
    the server doesn't wait for them, and print what it finds to stderr: over stdio, stdout is the
    MCP channel. Returns the thread, or None when the check is off."""
    if not llm_check_enabled(environ):
        return None
    thread = threading.Thread(target=_run_llm_check, args=(environ,), name="evolve-llm-check", daemon=True)
    thread.start()
    return thread


def _run_llm_check(environ: MutableMapping[str, str] | None) -> None:
    try:
        from altk_evolve.config.llm import llm_settings

        models = (llm_settings.guidelines_model, llm_settings.conflict_resolution_model, llm_settings.fact_extraction_model)
        lines = check_models(models, llm_settings.custom_llm_provider, environ)
    except Exception as exc:  # the check reports; it never takes the server down
        lines = [f"warning: LLM check could not run: {_brief(exc, os.environ if environ is None else environ)}"]
    for line in lines:
        print(line, file=sys.stderr, flush=True)


def parse_local_options(argv: list[str]) -> tuple[bool, str | None]:
    """``--local`` and ``--home DIR`` (or ``--home=DIR``) among the options before the first
    positional argument, which is where ``evolve`` takes them. ``--home`` implies ``--local``."""
    local, home = False, None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--local":
            local = True
        elif arg == "--home" and i + 1 < len(argv):
            local, home = True, argv[i + 1]
            i += 1
        elif arg.startswith("--home="):
            local, home = True, arg.split("=", 1)[1]
        elif not arg.startswith("-"):
            break
        i += 1
    return local, home


def _server_local_options(argv: list[str]) -> tuple[bool, str | None]:
    """``--local`` and ``--home`` anywhere in ``evolve-mcp``'s options, which take no positionals."""
    import argparse

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--local", action="store_true")
    parser.add_argument("--home")
    known, _ = parser.parse_known_args(argv)
    return known.local or known.home is not None, known.home


def _apply(local: bool, home: str | None) -> tuple[LocalSetup | None, bool]:
    """Apply --local, given or implied by $EVOLVE_HOME, then EVOLVE_PROXY, which may come from the
    settings file; return the setup, and whether EVOLVE_PROXY was set, since applying it removes it."""
    setup = apply_local(home) if local or local_from_environment() else None
    chosen = bool(os.environ.get(PROXY_ENV, "").strip())
    try:
        apply_proxy()
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    return setup, chosen


def prepare_server(argv: list[str]) -> LocalSetup | None:
    """For a server starting with ``argv``: apply ``--local``, ``--home`` and ``EVOLVE_PROXY``, then
    print to stderr (stdout is the MCP channel over stdio) the report with ``--local``, or only the
    warnings without it."""
    local, home = _server_local_options(argv)
    setup, chosen = _apply(local, home)
    lines = report(setup, proxy_chosen=chosen) if setup is not None else [f"warning: {w}" for w in startup_warnings(proxy_chosen=chosen)]
    for line in lines:
        print(line, file=sys.stderr)
    return setup


def prepare_cli(argv: list[str]) -> LocalSetup | None:
    """For the ``evolve`` CLI: apply ``--local``, ``--home`` and ``EVOLVE_PROXY`` given before the
    command. ``evolve serve`` reports as a server does; other commands print only the settings
    file's warnings."""
    local, home = parse_local_options(argv)
    setup, chosen = _apply(local, home)
    if _command(argv) == "serve":
        lines = (
            report(setup, proxy_chosen=chosen) if setup is not None else [f"warning: {w}" for w in startup_warnings(proxy_chosen=chosen)]
        )
    else:
        lines = [f"warning: {w}" for w in (setup.warnings if setup else [])]
    for line in lines:
        print(line, file=sys.stderr)
    return setup


def _command(argv: list[str]) -> str | None:
    """The first positional argument, the command; ``--home`` takes a value."""
    skip = False
    for arg in argv:
        if skip:
            skip = False
        elif arg == "--home":
            skip = True
        elif not arg.startswith("-"):
            return arg
    return None
