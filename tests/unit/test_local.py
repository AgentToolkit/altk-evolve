"""--local (one home directory and settings file) and EVOLVE_PROXY: altk_evolve.local and the launchers."""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from altk_evolve import local

pytestmark = pytest.mark.unit


@pytest.fixture
def restore_environ():
    """For tests that go through os.environ, as the launchers do: put it back afterwards."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


def write_settings(home: Path, text: str, mode: int = 0o600) -> Path:
    path = home / local.SETTINGS_FILE
    path.write_text(text)
    path.chmod(mode)
    return path


# --- The settings file and defaults ------------------------------------------------------------


def test_the_settings_file_is_loaded_into_the_environment(home):
    write_settings(home, '# the model\nEVOLVE_MODEL_NAME=litellm_proxy/m\nLITELLM_PROXY_API_KEY="sk-x"\n')  # pragma: allowlist secret
    env: dict[str, str] = {}
    setup = local.apply_local(home, env)
    # LITELLM_PROXY_API_KEY isn't an EVOLVE_ setting: a .env file can't supply it, this file can.
    assert env["EVOLVE_MODEL_NAME"] == "litellm_proxy/m"
    assert env["LITELLM_PROXY_API_KEY"] == "sk-x"
    assert sorted(setup.from_file) == ["EVOLVE_MODEL_NAME", "LITELLM_PROXY_API_KEY"]


def test_the_environment_wins_over_the_file_and_the_file_over_the_defaults(home):
    write_settings(home, "EVOLVE_MODEL_NAME=from-file\nEVOLVE_INJECTION_MODE=static\n")
    env = {"EVOLVE_MODEL_NAME": "from-env"}
    setup = local.apply_local(home, env)
    assert env["EVOLVE_MODEL_NAME"] == "from-env"
    assert env["EVOLVE_INJECTION_MODE"] == "static"  # the file's, not the default
    assert env["EVOLVE_BACKEND"] == "filesystem"  # nothing else set it
    assert "EVOLVE_INJECTION_MODE" not in setup.defaults


def test_an_empty_variable_in_the_environment_still_wins(home):
    # HTTPS_PROXY= is a choice (no proxy), not an absence.
    write_settings(home, "HTTPS_PROXY=http://proxy.example:3128\n")
    env = {"HTTPS_PROXY": ""}
    local.apply_local(home, env)
    assert env["HTTPS_PROXY"] == ""


def test_a_reference_in_the_file_takes_the_value_that_is_used(home):
    """${VAR} is the environment's VAR when it has one, even an empty one, as for the values
    themselves; else the file's."""
    write_settings(
        home,
        "EVOLVE_DATA_DIR=/file/data\nEVOLVE_SQLITE_PATH=${EVOLVE_DATA_DIR}/profiles.db\n"
        "BASE=/from-file\nFROM_BASE=${BASE}/x\nEMPTY=file\nFROM_EMPTY=[${EMPTY}]\n",
    )
    env = {"EVOLVE_DATA_DIR": "/external/data", "EMPTY": ""}
    local.apply_local(home, env)
    assert env["EVOLVE_SQLITE_PATH"] == "/external/data/profiles.db"
    assert env["FROM_BASE"] == "/from-file/x"
    assert env["FROM_EMPTY"] == "[]"


@pytest.mark.parametrize("where", ["environment", "file"])
def test_an_explicit_sqlite_uri_is_not_hidden_by_the_default_path(home, where):
    uri = "/existing/profiles.sqlite.db"
    env = {"EVOLVE_SQLITE_URI": uri} if where == "environment" else {}
    if where == "file":
        write_settings(home, f"EVOLVE_SQLITE_URI={uri}\n")
    setup = local.apply_local(home, env)
    assert "EVOLVE_SQLITE_PATH" not in env and env["EVOLVE_SQLITE_URI"] == uri
    assert f"  database: {uri}" in local.report(setup, env)


def test_defaults_put_the_data_under_the_home_whatever_the_working_directory(home, tmp_path, monkeypatch):
    seen = []
    for cwd in (tmp_path, home):
        monkeypatch.chdir(cwd)
        env: dict[str, str] = {}
        local.apply_local(home, env)
        seen.append((env["EVOLVE_DATA_DIR"], env["EVOLVE_SQLITE_PATH"]))
    assert seen[0] == seen[1] == (str(home / "data"), str(home / "evolve.sqlite.db"))
    assert Path(seen[0][0]).is_absolute()


def test_defaults_without_a_settings_file(home):
    env: dict[str, str] = {}
    setup = local.apply_local(home, env)
    assert not setup.settings_loaded
    assert env["EVOLVE_INJECTION_MODE"] == "retrieval"
    assert env["EVOLVE_OTEL_ENABLED"] == "false"
    assert env[local.HOME_ENV] == str(home)


def test_the_home_is_the_flag_then_the_environment_then_the_default(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    assert local.resolve_home("/flag", {local.HOME_ENV: "/env"}) == Path("/flag").resolve()
    assert local.resolve_home(None, {local.HOME_ENV: "/env"}) == Path("/env").resolve()
    assert local.resolve_home(None, {}) == (tmp_path / "user" / ".evolve").resolve()


def test_the_home_is_created_private(tmp_path):
    local.apply_local(tmp_path / "new-home", {})
    assert stat.S_IMODE((tmp_path / "new-home").stat().st_mode) == 0o700


@pytest.mark.parametrize(("mode", "warned"), [(0o644, True), (0o640, True), (0o600, False)])
def test_a_settings_file_others_can_read_is_reported(home, mode, warned):
    write_settings(home, "EVOLVE_MODEL_NAME=m\n", mode=mode)
    setup = local.apply_local(home, {})
    assert any("can be read by other users" in w for w in setup.warnings) is warned


def test_a_hooks_file_in_the_home_is_used(home):
    (home / local.HOOKS_FILE).write_text("plugins: []\n")
    env: dict[str, str] = {}
    local.apply_local(home, env)
    assert env["EVOLVE_HOOKS_CONFIG"] == str(home / local.HOOKS_FILE)


def test_without_a_hooks_file_the_usual_lookup_stays(home):
    env: dict[str, str] = {}
    local.apply_local(home, env)
    assert "EVOLVE_HOOKS_CONFIG" not in env


# --- EVOLVE_PROXY -------------------------------------------------------------------------------

ALL_PROXIES = {key: "http://127.0.0.1:47600" for key in local.PROXY_VARS}


def test_evolve_proxy_is_consumed_so_no_client_reads_it_as_a_proxy(restore_environ):
    """urllib, requests and botocore read every *_proxy variable as a proxy for the scheme its
    prefix names: left in place, EVOLVE_PROXY=none read as {'evolve': 'none'}."""
    import urllib.request

    for key in local.PROXY_VARS:
        os.environ.pop(key, None)
    os.environ.update({"HTTPS_PROXY": "http://127.0.0.1:47600", local.PROXY_ENV: "none"})
    local.apply_proxy()
    assert local.PROXY_ENV not in os.environ
    proxies = urllib.request.getproxies()
    assert "evolve" not in proxies and "https" not in proxies and "http" not in proxies


def test_a_chosen_loopback_proxy_is_not_pointed_out_after_it_is_consumed(home, restore_environ, capsys):
    for key in [k for k in os.environ if k.startswith("EVOLVE_") or k in local.PROXY_VARS]:
        del os.environ[key]
    os.environ["OPENAI_API_KEY"] = "sk"  # pragma: allowlist secret
    write_settings(home, "HTTPS_PROXY=http://127.0.0.1:47600\nEVOLVE_PROXY=inherit\n")
    local.prepare_server(["--local", "--home", str(home)])
    err = capsys.readouterr().err
    assert "proxy: http://127.0.0.1:47600" in err and "go through the local proxy" not in err


def test_proxy_none_removes_every_spelling_and_bypasses_every_host():
    env = {**ALL_PROXIES, local.PROXY_ENV: "none", "NO_PROXY": "example.com"}
    assert local.apply_proxy(env) is None
    assert not any(key in env for key in local.PROXY_VARS)
    assert env["NO_PROXY"] == env["no_proxy"] == "*"


def test_proxy_none_keeps_urllib_from_the_systems_proxy_settings(restore_environ):
    """With no proxy variable set, urllib (and httpx, which asks it) reads macOS's or Windows'
    proxy settings instead; it doesn't while any proxy variable, NO_PROXY included, is set."""
    import urllib.request

    os.environ.update({**ALL_PROXIES, local.PROXY_ENV: "none"})
    local.apply_proxy()
    assert urllib.request.getproxies_environment()  # so getproxies() doesn't fall back
    assert urllib.request.proxy_bypass_environment("api.example.com")


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"HTTPS_PROXY": "http://proxy.corp.example:8080", "https_proxy": "http://127.0.0.1:47600"}, "http://127.0.0.1:47600"),
        ({"HTTPS_PROXY": "http://proxy.corp.example:8080", "https_proxy": ""}, None),  # an empty lowercase one wins too
        ({"HTTPS_PROXY": "http://proxy.corp.example:8080"}, "http://proxy.corp.example:8080"),
        ({}, None),
    ],
)
def test_the_proxy_is_chosen_as_urllib_chooses_it(env, expected, restore_environ):
    import urllib.request

    for key in [k for k in os.environ if k.lower().endswith("_proxy")]:
        del os.environ[key]
    os.environ.update(env)
    assert local.effective_proxy() == expected == urllib.request.getproxies_environment().get("https")


def test_all_proxy_is_the_fallback_httpx_reads():
    assert local.effective_proxy({"https_proxy": "", "ALL_PROXY": "socks5://127.0.0.1:1080"}) == "socks5://127.0.0.1:1080"
    assert local.effective_proxy({"HTTPS_PROXY": "http://a:1", "all_proxy": "http://b:2"}) == "http://a:1"


@pytest.mark.parametrize("value", ["", "inherit", "INHERIT"])
def test_proxy_inherit_leaves_the_environment_alone(value):
    env = {**ALL_PROXIES, local.PROXY_ENV: value}
    assert local.apply_proxy(env) == "http://127.0.0.1:47600"
    assert all(env[key] == "http://127.0.0.1:47600" for key in local.PROXY_VARS)


def test_a_proxy_url_becomes_evolves_proxy():
    env = {**ALL_PROXIES, local.PROXY_ENV: "http://proxy.example:3128"}
    assert local.apply_proxy(env) == "http://proxy.example:3128"
    assert env["HTTPS_PROXY"] == env["http_proxy"] == "http://proxy.example:3128"
    assert "ALL_PROXY" not in env


@pytest.mark.parametrize("value", ["bogus", "proxy.example:3128", "ftp://proxy.example", "http://", "http://[bad"])
def test_a_bad_proxy_value_is_an_error(value):
    with pytest.raises(ValueError, match="EVOLVE_PROXY must be inherit, none or a proxy URL"):
        local.apply_proxy({local.PROXY_ENV: value})


def test_a_malformed_inherited_proxy_does_not_stop_startup():
    assert local.is_loopback("http://[bad") is False
    assert not any("local proxy" in w for w in local.startup_warnings({"HTTPS_PROXY": "http://[bad", "OPENAI_API_KEY": "k"}))


def test_a_local_http_proxy_is_pointed_out_too():
    env = {"HTTP_PROXY": "http://localhost:47600", "OPENAI_API_KEY": "k"}  # pragma: allowlist secret
    assert any("connections to http:// URLs" in w and "localhost:47600" in w for w in local.startup_warnings(env))
    assert "  proxy: none (direct) for https, http://localhost:47600 for http" in local.report(None, env)


# --- A proxy's credentials are never printed ---------------------------------------------------

PROXY_PASSWORD = "proxy-pw-123"  # pragma: allowlist secret
AUTH_PROXY = f"http://user:{PROXY_PASSWORD}@proxy.example:3128"  # pragma: allowlist secret


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (AUTH_PROXY, "http://***@proxy.example:3128"),
        (f"user:{PROXY_PASSWORD}@proxy.example:3128", "***@proxy.example:3128"),  # pragma: allowlist secret
        (f"http://user:p@ss{PROXY_PASSWORD}@proxy.example:3128/x@y", "http://***@proxy.example:3128/x@y"),  # pragma: allowlist secret
        ("http://proxy.example:3128", "http://proxy.example:3128"),
    ],
)
def test_redact_url_takes_out_the_user_name_and_password(url, expected):
    assert local.redact_url(url) == expected


def test_a_chosen_proxys_credentials_are_not_reported(home, restore_environ, capsys):
    for key in [k for k in os.environ if k.startswith("EVOLVE_") or k.lower().endswith("_proxy")]:
        del os.environ[key]
    write_settings(home, f"EVOLVE_PROXY={AUTH_PROXY}\nOPENAI_API_KEY=k\n")
    local.prepare_server(["--local", "--home", str(home)])
    err = capsys.readouterr().err
    assert "proxy: http://***@proxy.example:3128" in err and PROXY_PASSWORD not in err
    assert os.environ["HTTPS_PROXY"] == AUTH_PROXY  # the connections still have them


def test_an_inherited_proxys_credentials_are_not_reported():
    env = {"HTTPS_PROXY": f"http://user:{PROXY_PASSWORD}@127.0.0.1:47600", "OPENAI_API_KEY": "k"}  # pragma: allowlist secret
    text = "\n".join(local.report(None, env))
    assert "go through the local proxy http://***@127.0.0.1:47600" in text and PROXY_PASSWORD not in text


def test_a_rejected_proxys_credentials_are_not_in_the_error():
    with pytest.raises(ValueError) as error:
        local.apply_proxy({local.PROXY_ENV: f"ftp://user:{PROXY_PASSWORD}@proxy.example"})  # pragma: allowlist secret
    assert PROXY_PASSWORD not in str(error.value) and "ftp://***@proxy.example" in str(error.value)


@pytest.mark.parametrize(
    ("env", "warned"),
    [
        ({"HTTPS_PROXY": "http://127.0.0.1:47600"}, True),
        ({"https_proxy": "http://localhost:47600"}, True),
        ({"HTTPS_PROXY": "http://[::1]:47600"}, True),
        ({"HTTPS_PROXY": "http://127.0.0.1:47600", local.PROXY_ENV: "inherit"}, False),
        ({"HTTPS_PROXY": "http://proxy.corp.example:8080"}, False),
        ({}, False),
    ],
)
def test_a_loopback_proxy_is_pointed_out_until_chosen(env, warned):
    env = {**env, "OPENAI_API_KEY": "sk"}  # pragma: allowlist secret
    assert any("go through the local proxy" in w for w in local.startup_warnings(env)) is warned


# --- Credentials and the report -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "missing"),
    [
        ({"EVOLVE_MODEL_NAME": "litellm_proxy/aws/m"}, True),
        ({"EVOLVE_MODEL_NAME": "litellm_proxy/aws/m", "LITELLM_PROXY_API_KEY": "k"}, False),
        ({}, True),  # gpt-4o, and no OPENAI_API_KEY
        ({"OPENAI_API_KEY": "k"}, False),
        ({"EVOLVE_MODEL_NAME": "bedrock/anthropic.claude", "AWS_PROFILE": "dev"}, False),
        ({"EVOLVE_MODEL_NAME": "someprovider/model"}, False),  # a provider the check doesn't know
        ({"EVOLVE_GUIDELINES_MODEL": "anthropic/claude", "EVOLVE_MODEL_NAME": "openai/gpt"}, True),  # the guidelines model's
        # OPENAI_API_KEY makes Evolve's calls name the openai provider (altk_evolve.config.llm), whose key is set.
        ({"EVOLVE_GUIDELINES_MODEL": "anthropic/claude", "OPENAI_API_KEY": "k"}, False),
    ],
)
def test_missing_model_credentials_are_reported(env, missing, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no .env
    assert any(w.startswith("No credentials for") for w in local.startup_warnings(env)) is missing


@pytest.mark.parametrize(
    ("env", "wanted"),
    [
        ({"EVOLVE_MODEL_NAME": "my-deployment", "EVOLVE_CUSTOM_LLM_PROVIDER": "azure"}, ("AZURE_API_KEY", "AZURE_AD_TOKEN")),
        ({"EVOLVE_MODEL_NAME": "my-deployment", "EVOLVE_CUSTOM_LLM_PROVIDER": "azure", "AZURE_API_KEY": "k"}, ()),
        ({"EVOLVE_MODEL_NAME": "litellm_proxy/m"}, ("LITELLM_PROXY_API_KEY",)),  # no provider named: the prefix's
    ],
)
def test_the_credentials_asked_for_are_the_named_providers(env, wanted, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert local.missing_credentials(local.guidelines_model(env), env) == wanted


def test_the_model_and_provider_come_from_a_dotenv_as_evolves_settings_read_them(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("EVOLVE_GUIDELINES_MODEL=anthropic/my-model\n")
    assert local.guidelines_model({}) == "anthropic/my-model"
    assert local.missing_credentials("anthropic/my-model", {}) == ("ANTHROPIC_API_KEY",)
    assert local.guidelines_model({"EVOLVE_GUIDELINES_MODEL": "openai/gpt"}) == "openai/gpt"  # the environment wins
    (tmp_path / ".env").write_text("EVOLVE_CUSTOM_LLM_PROVIDER=azure\n")
    assert local.missing_credentials("my-deployment", {}) == ("AZURE_API_KEY", "AZURE_AD_TOKEN")


def test_the_report_never_shows_a_credential(home):
    write_settings(home, "EVOLVE_MODEL_NAME=litellm_proxy/m\nLITELLM_PROXY_API_KEY=sk-secret-value\n")
    env: dict[str, str] = {}
    setup = local.apply_local(home, env)
    text = "\n".join(local.report(setup, env))
    assert "sk-secret-value" not in text
    assert f"Evolve home: {home}" in text and "model: litellm_proxy/m" in text


# --- Where the options are read -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--local", "entities", "list"], (True, None)),
        (["--home", "/h", "serve"], (True, "/h")),
        (["--home=/h", "namespaces", "list"], (True, "/h")),
        (["entities", "list", "--local"], (False, None)),  # after the command it is the command's
        (["--help"], (False, None)),
    ],
)
def test_evolve_takes_local_before_the_command(argv, expected):
    assert local.parse_local_options(argv) == expected


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--transport", "sse", "--local"], (True, None)),
        (["--port", "9300", "--home", "/h"], (True, "/h")),
        (["--transport", "sse"], (False, None)),
    ],
)
def test_evolve_mcp_takes_local_anywhere(argv, expected):
    assert local._server_local_options(argv) == expected


# --- A set EVOLVE_HOME turns --local on ---------------------------------------------------------------


def _without_evolve_settings() -> None:
    for key in [k for k in os.environ if k.startswith("EVOLVE_")]:
        del os.environ[key]


@pytest.mark.parametrize(("value", "expected"), [("/h", True), ("~/.evolve", True), ("", False), ("  ", False)])
def test_only_a_non_blank_evolve_home_turns_local_on(value, expected):
    assert local.local_from_environment({local.HOME_ENV: value}) is expected
    assert local.local_from_environment({}) is False


def test_a_set_evolve_home_turns_local_on_for_the_cli_and_the_server(home, restore_environ, capsys):
    _without_evolve_settings()
    os.environ[local.HOME_ENV] = str(home)
    setup = local.prepare_cli(["entities", "list", "cortex"])
    assert setup is not None and setup.home == home
    assert os.environ["EVOLVE_DATA_DIR"] == str(home / "data")
    _without_evolve_settings()
    os.environ[local.HOME_ENV] = str(home)
    local.prepare_server(["--transport", "sse"])
    assert f"Evolve home: {home}" in capsys.readouterr().err


def test_home_wins_over_evolve_home(home, tmp_path, restore_environ):
    _without_evolve_settings()
    os.environ[local.HOME_ENV] = str(tmp_path / "other")
    setup = local.prepare_cli(["--home", str(home), "entities", "list"])
    assert setup is not None and setup.home == home


def test_a_blank_evolve_home_changes_nothing(restore_environ, capsys):
    _without_evolve_settings()
    os.environ[local.HOME_ENV] = ""
    assert local.prepare_cli(["entities", "list"]) is None
    assert "EVOLVE_DATA_DIR" not in os.environ
    assert local.prepare_server(["--transport", "sse"]) is None
    assert "Evolve home" not in capsys.readouterr().err


def _run_python(code: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    clean = {k: v for k, v in os.environ.items() if not k.startswith("EVOLVE_") and k not in local.PROXY_VARS}
    return subprocess.run([sys.executable, "-c", code], cwd=cwd, env={**clean, **env}, capture_output=True, text=True, timeout=120)


def test_evolves_configuration_reads_the_local_settings(home, tmp_path):
    """The point of applying --local first: settings objects are built when their modules load."""
    write_settings(home, "EVOLVE_MODEL_NAME=litellm_proxy/from-file\nEVOLVE_RETRIEVAL_TOP_K=4\n")
    code = (
        "import json, sys\n"
        "from altk_evolve.local import prepare_server\n"
        f"prepare_server(['--local', '--home', {str(home)!r}])\n"
        "from altk_evolve.config.evolve import evolve_config\n"
        "from altk_evolve.config.filesystem import filesystem_settings\n"
        "from altk_evolve.config.llm import llm_settings\n"
        "print(json.dumps([filesystem_settings.data_dir, evolve_config.injection_mode, evolve_config.retrieval_top_k, llm_settings.guidelines_model]))\n"
    )
    out = _run_python(code, cwd=tmp_path, env={"HOME": str(tmp_path)})
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == [str(home / "data"), "retrieval", 4, "litellm_proxy/from-file"]


def test_a_set_evolve_home_reaches_evolves_configuration(home, tmp_path):
    """No flag: EVOLVE_HOME alone puts the settings and data in place before the modules load."""
    write_settings(home, "EVOLVE_MODEL_NAME=litellm_proxy/from-file\n")
    code = (
        "import json\n"
        "from altk_evolve.local import prepare_server\n"
        "prepare_server(['--transport', 'sse'])\n"
        "from altk_evolve.config.evolve import evolve_config\n"
        "from altk_evolve.config.filesystem import filesystem_settings\n"
        "from altk_evolve.config.llm import llm_settings\n"
        "print(json.dumps([filesystem_settings.data_dir, evolve_config.injection_mode, llm_settings.guidelines_model]))\n"
    )
    out = _run_python(code, cwd=tmp_path, env={"HOME": str(tmp_path), local.HOME_ENV: str(home)})
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == [str(home / "data"), "retrieval", "litellm_proxy/from-file"]


def test_evolve_mcp_reports_on_stderr_before_the_server_loads(home, tmp_path):
    # stdout is the MCP channel over stdio, so nothing of the report may reach it.
    code = f"import sys\nsys.argv = ['evolve-mcp', '--local', '--home', {str(home)!r}, '--help']\nfrom altk_evolve import launch\nlaunch.mcp_main()\n"
    out = _run_python(code, cwd=tmp_path, env={"HOME": str(tmp_path)})
    assert out.returncode == 0, out.stderr
    assert f"Evolve home: {home}" in out.stderr
    assert "Evolve home" not in out.stdout and "--local" in out.stdout


# --- evolve serve, and evolve's options -----------------------------------------------------------


def test_evolve_serve_runs_the_same_server(monkeypatch):
    from altk_evolve.cli.cli import app
    from altk_evolve.frontend.mcp import __main__ as server

    calls: list[list[str]] = []
    monkeypatch.setattr(server, "main", lambda argv=None: calls.append(argv))
    result = CliRunner().invoke(app, ["serve", "--transport", "sse", "--port", "9300", "--no-dashboard"])
    assert result.exit_code == 0, result.output
    assert calls == [["--transport", "sse", "--host", "127.0.0.1", "--port", "9300", "--no-dashboard"]]


def test_evolves_local_option_says_when_it_cannot_take_effect(monkeypatch):
    # Through CliRunner, not the evolve command, so nothing applied --local first.
    from altk_evolve.cli.cli import app

    monkeypatch.delenv(local.HOME_ENV, raising=False)
    result = CliRunner().invoke(app, ["--local", "prompts", "--help"])
    assert "take effect only through the `evolve` command" in result.output


def test_only_evolve_serve_prints_the_server_report(home, restore_environ, capsys):
    for key in [k for k in os.environ if k.startswith("EVOLVE_")]:
        del os.environ[key]
    write_settings(home, "EVOLVE_MODEL_NAME=litellm_proxy/m\n", mode=0o644)
    local.prepare_cli(["--home", str(home), "entities", "list"])
    listing = capsys.readouterr().err
    assert "can be read by other users" in listing and "Evolve home" not in listing
    local.prepare_cli(["--home", str(home), "serve"])
    assert f"Evolve home: {home}" in capsys.readouterr().err


# --- The startup LLM check ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, False),
        ({"EVOLVE_HOME": "/h"}, True),
        ({"EVOLVE_HOME": "/h", "EVOLVE_LLM_CHECK": "false"}, False),
        ({"EVOLVE_HOME": "/h", "EVOLVE_LLM_CHECK": " Off "}, False),
        ({"EVOLVE_HOME": "/h", "EVOLVE_LLM_CHECK": "0"}, False),
        ({"EVOLVE_HOME": "/h", "EVOLVE_LLM_CHECK": "n"}, False),
        ({"EVOLVE_HOME": "/h", "EVOLVE_LLM_CHECK": "F"}, False),
        ({"EVOLVE_LLM_CHECK": "true"}, True),
        ({"EVOLVE_LLM_CHECK": "1"}, True),
        ({"EVOLVE_HOME": "/h", "EVOLVE_LLM_CHECK": "  "}, True),
    ],
)
def test_the_llm_check_is_on_with_local_unless_evolve_llm_check_says_otherwise(environ, expected):
    assert local.llm_check_enabled(environ) is expected


@pytest.fixture
def requests_sent(monkeypatch) -> list[dict]:
    """Stand in for litellm.completion: record each request, and answer it."""
    import litellm

    sent: list[dict] = []

    def completion(**kwargs):
        sent.append(kwargs)
        return object()

    monkeypatch.setattr(litellm, "completion", completion)
    return sent


def test_the_check_sends_each_model_one_small_request(requests_sent):
    lines = local.check_models(["m/a", "m/a", "", "m/b"], custom_llm_provider="openai", environ={})
    assert [r["model"] for r in requests_sent] == ["m/a", "m/b"]
    assert all(r["custom_llm_provider"] == "openai" for r in requests_sent)
    assert all(r["timeout"] == local.LLM_CHECK_TIMEOUT and r["num_retries"] == 0 and r["max_tokens"] == 16 for r in requests_sent)
    assert [line.split(" in ")[0] for line in lines] == ["LLM check: m/a answered", "LLM check: m/b answered"]


def test_each_check_request_is_new_to_a_caching_gateway(requests_sent):
    local.check_models(["m/a"], environ={})
    local.check_models(["m/a"], environ={})
    first, second = (r["messages"][0]["content"] for r in requests_sent)
    assert first != second


def test_the_check_says_which_proxy_it_went_through(requests_sent):
    (line,) = local.check_models(["m/a"], environ={"HTTPS_PROXY": "http://127.0.0.1:47601"})
    assert line.startswith("LLM check: m/a answered through the proxy http://127.0.0.1:47601 in ")


def test_the_check_never_shows_a_proxys_credentials(monkeypatch):
    import litellm

    proxy = AUTH_PROXY

    def refuse(**kwargs):
        raise litellm.APIConnectionError(message=f"Cannot connect to proxy {proxy}", llm_provider="openai", model=kwargs["model"])

    monkeypatch.setattr(litellm, "completion", refuse)
    (line,) = local.check_models(["m/a"], environ={"HTTPS_PROXY": proxy})
    assert PROXY_PASSWORD not in line
    assert "through the proxy http://***@proxy.example:3128" in line and "connect to proxy http://***@proxy.example:3128" in line


def test_a_model_that_does_not_answer_is_a_warning_in_one_short_line(monkeypatch):
    import litellm

    def refuse(**kwargs):
        raise litellm.AuthenticationError(
            message="AuthenticationError: OpenAIException - Incorrect API key provided.\n  See the docs." + " x" * 400,
            llm_provider="openai",
            model=kwargs["model"],
        )

    monkeypatch.setattr(litellm, "completion", refuse)
    (line,) = local.check_models(["gpt-4o"], environ={})
    assert line.startswith("warning: LLM check: gpt-4o did not answer (")
    assert "s): AuthenticationError: OpenAIException - Incorrect API key provided. See the docs." in line
    assert "litellm." not in line and "\n" not in line
    assert len(line.split("): ", 1)[1]) == 300


def test_a_reported_error_never_shows_a_credential(monkeypatch):
    import litellm

    def refuse(**kwargs):
        raise litellm.InternalServerError(
            message="Bad key sk-secret-123456 for my-gateway-token-abcdef. Handle with `litellm.InternalServerError`.",
            llm_provider="litellm_proxy",
            model=kwargs["model"],
        )

    monkeypatch.setattr(litellm, "completion", refuse)
    environ = {
        "OPENAI_API_KEY": "sk-secret-123456",  # pragma: allowlist secret
        "MY_GATEWAY_TOKEN": "my-gateway-token-abcdef",  # pragma: allowlist secret
        "EVOLVE_MODEL_NAME": "m/a",
    }
    (line,) = local.check_models(["m/a"], environ=environ)
    assert "sk-secret-123456" not in line and "my-gateway-token-abcdef" not in line
    assert line.endswith("InternalServerError: Bad key <redacted> for <redacted>.")


def test_an_error_that_is_not_litellms_is_named(monkeypatch):
    import litellm

    def boom(**kwargs):
        raise TimeoutError()

    monkeypatch.setattr(litellm, "completion", boom)
    (line,) = local.check_models(["m/a"], environ={})
    assert line.endswith("): TimeoutError")


def test_the_server_check_runs_in_the_background_and_reports_on_stderr(monkeypatch, requests_sent, capsys):
    from altk_evolve.config.llm import llm_settings

    monkeypatch.setattr(llm_settings, "guidelines_model", "m/guidelines")
    monkeypatch.setattr(llm_settings, "conflict_resolution_model", "m/other")
    monkeypatch.setattr(llm_settings, "fact_extraction_model", "m/guidelines")
    monkeypatch.setattr(llm_settings, "custom_llm_provider", None)
    thread = local.start_llm_check({"EVOLVE_HOME": "/h"})
    assert thread is not None and thread.daemon
    thread.join(timeout=10)
    out, err = capsys.readouterr()
    assert out == ""
    assert [line.split(" in ")[0] for line in err.splitlines()] == ["LLM check: m/guidelines answered", "LLM check: m/other answered"]


def test_the_server_check_reports_when_it_cannot_run(monkeypatch, capsys):
    import litellm

    monkeypatch.setattr(local, "check_models", lambda *a, **k: (_ for _ in ()).throw(ImportError("no litellm")))
    monkeypatch.setattr(litellm, "completion", lambda **k: pytest.fail("no request expected"))
    local.start_llm_check({"EVOLVE_LLM_CHECK": "true"}).join(timeout=10)
    assert capsys.readouterr().err == "warning: LLM check could not run: ImportError: no litellm\n"


def test_the_server_check_does_nothing_when_off(requests_sent):
    assert local.start_llm_check({"EVOLVE_HOME": "/h", "EVOLVE_LLM_CHECK": "false"}) is None
    assert requests_sent == []


def test_a_reported_error_names_the_error_it_started_from(monkeypatch):
    import litellm

    class ConnectError(Exception):
        """Stands in for httpx's, whose message is the one worth reporting."""

    def refuse(**kwargs):
        try:
            try:
                raise ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
            except ConnectError as exc:
                raise ConnectionError("Connection error.") from exc
        except ConnectionError as exc:
            raise litellm.InternalServerError(
                message="InternalServerError: Litellm_proxyException - Connection error.",
                llm_provider="litellm_proxy",
                model=kwargs["model"],
            ) from exc

    monkeypatch.setattr(litellm, "completion", refuse)
    (line,) = local.check_models(["m/a"], environ={})
    assert line.endswith(
        "InternalServerError: Litellm_proxyException - Connection error. "
        "Caused by ConnectError: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"
    )


def test_a_cause_already_in_the_message_is_not_repeated(monkeypatch):
    import litellm

    def refuse(**kwargs):
        try:
            raise ValueError("Incorrect API key provided.")
        except ValueError as exc:
            raise RuntimeError("Upstream said: Incorrect API key provided.") from exc

    monkeypatch.setattr(litellm, "completion", refuse)
    (line,) = local.check_models(["m/a"], environ={})
    assert line.endswith("): RuntimeError: Upstream said: Incorrect API key provided.")
