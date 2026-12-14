"""Sandbox runner configuration and boot refusals.

`backend/sandbox_runner/config.py` is env parsing plus file checks; every
case sets the environment with monkeypatch and calls the real resolver.
"""

from __future__ import annotations

import pytest

from backend.constants import (
    DEFAULT_ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES,
    DEFAULT_SANDBOX_RUNNER_TOKEN,
    ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES_MAX,
    SANDBOX_RUNNER_INTERNAL_HOSTS,
)
from backend.process_role import resolve_process_roles
from backend.sandbox_runner.config import (
    BindAddress,
    SandboxRunnerConfigError,
    ServerTls,
    check_backend_runner_config,
    embedded_runner_wanted,
    resolve_docker_host,
    resolve_egress_settings,
    resolve_environment_runtime,
    resolve_exec_max_output_bytes,
    resolve_runner_bind,
    resolve_runner_ca,
    resolve_runner_server_tls,
    resolve_runner_settings,
    resolve_runner_token,
    resolve_runner_url,
    resolve_sandbox_network_pool,
)

_VARS = (
    "ENVIRONMENT",
    "SANDBOX_RUNNER_TOKEN",
    "SANDBOX_RUNNER_BIND",
    "SANDBOX_RUNNER_URL",
    "SANDBOX_RUNNER_TLS_CERT",
    "SANDBOX_RUNNER_TLS_KEY",
    "SANDBOX_RUNNER_TLS_CA",
    "ENVIRONMENTS_ENABLED",
    "ENVIRONMENT_RUNTIME",
    "ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES",
    "DOCKER_HOST",
    "EGRESS_PROXY_CONTAINER",
    "EGRESS_PROXY_BIND",
    "ENVIRONMENT_SANDBOX_NETWORK_POOL",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in _VARS:
        monkeypatch.delenv(var, raising=False)


ALL = resolve_process_roles("all", None)
WEB = resolve_process_roles("web", None)
WORKER = resolve_process_roles("worker", None)

# --- the token ---------------------------------------------------------------


def test_dev_token_falls_back_to_the_default_outside_production():
    assert resolve_runner_token() == DEFAULT_SANDBOX_RUNNER_TOKEN


def test_dev_token_blank_counts_as_unset(monkeypatch):
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "   ")
    assert resolve_runner_token() == DEFAULT_SANDBOX_RUNNER_TOKEN


@pytest.mark.parametrize("env", ["production", "prod", " Production "])
def test_production_refuses_a_missing_token(monkeypatch, env):
    monkeypatch.setenv("ENVIRONMENT", env)
    with pytest.raises(SandboxRunnerConfigError, match="SANDBOX_RUNNER_TOKEN is not set"):
        resolve_runner_token()


def test_production_refuses_an_empty_token(monkeypatch):
    """Compose's `${SANDBOX_RUNNER_TOKEN:-}` sends '' when .env leaves it out."""
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "")
    with pytest.raises(SandboxRunnerConfigError, match="is not set"):
        resolve_runner_token()


def test_production_refuses_the_dev_default(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", DEFAULT_SANDBOX_RUNNER_TOKEN)
    with pytest.raises(SandboxRunnerConfigError, match="insecure dev default"):
        resolve_runner_token()


def test_production_accepts_a_real_token(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", " s3cret-token ")
    assert resolve_runner_token() == "s3cret-token"


# --- the bind address --------------------------------------------------------


def test_bind_default():
    assert resolve_runner_bind() == BindAddress(host="0.0.0.0", port=8100)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("127.0.0.1:9000", BindAddress("127.0.0.1", 9000)),
        ("[::]:8100", BindAddress("::", 8100)),
        ("sandbox-runner:1", BindAddress("sandbox-runner", 1)),
    ],
)
def test_bind_parses(monkeypatch, raw, expected):
    monkeypatch.setenv("SANDBOX_RUNNER_BIND", raw)
    assert resolve_runner_bind() == expected


@pytest.mark.parametrize("raw", ["8100", ":8100", "host:", "host:http", "host:0", "host:65536"])
def test_bind_refuses_garbage_naming_the_variable(monkeypatch, raw):
    monkeypatch.setenv("SANDBOX_RUNNER_BIND", raw)
    with pytest.raises(SandboxRunnerConfigError, match="SANDBOX_RUNNER_BIND"):
        resolve_runner_bind()


# --- the URL: http only on the internal network --------------------------------


def test_no_url_and_no_embedded_runner_means_not_configured():
    assert resolve_runner_url(ALL) is None
    assert resolve_runner_url(WEB) is None


def test_explicit_url_wins_and_loses_its_trailing_slash(monkeypatch):
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://sandbox-runner:8100/")
    monkeypatch.setenv("ENVIRONMENTS_ENABLED", "true")
    assert resolve_runner_url(ALL) == "http://sandbox-runner:8100"


@pytest.mark.parametrize("host", SANDBOX_RUNNER_INTERNAL_HOSTS)
def test_plain_http_is_allowed_to_the_internal_hosts(monkeypatch, host):
    netloc = f"[{host}]" if ":" in host else host
    monkeypatch.setenv("SANDBOX_RUNNER_URL", f"http://{netloc}:8100")
    assert resolve_runner_url(WEB) == f"http://{netloc}:8100"


def test_the_internal_host_match_ignores_case(monkeypatch):
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://Sandbox-Runner:8100")
    assert resolve_runner_url(WEB) == "http://Sandbox-Runner:8100"


@pytest.mark.parametrize(
    "url",
    [
        "http://runner.example.com:8100",
        "http://10.0.0.5:8100",
        "http://sandbox-runner.evil.example:8100",
        "http://orchestrator:8100",
    ],
)
def test_plain_http_to_any_other_host_is_refused(monkeypatch, url):
    monkeypatch.setenv("SANDBOX_RUNNER_URL", url)
    with pytest.raises(SandboxRunnerConfigError, match="https://"):
        resolve_runner_url(WEB)


def test_https_to_a_remote_host_is_allowed(monkeypatch):
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "https://runner.example.com:8100")
    assert resolve_runner_url(WEB) == "https://runner.example.com:8100"


@pytest.mark.parametrize(
    "raw",
    [
        "sandbox-runner:8100",
        "ftp://sandbox-runner",
        "http://",
        "https://u:p@runner.example.com",
        "https://runner.example.com?x=1",
    ],
)
def test_url_refuses_anything_but_a_plain_http_base(monkeypatch, raw):
    monkeypatch.setenv("SANDBOX_RUNNER_URL", raw)
    with pytest.raises(SandboxRunnerConfigError, match="SANDBOX_RUNNER_URL"):
        resolve_runner_url(WEB)


# --- the in-process (dev) runner ------------------------------------------------


def test_all_mode_with_environments_enabled_reaches_the_embedded_one_on_loopback(monkeypatch):
    monkeypatch.setenv("ENVIRONMENTS_ENABLED", "true")
    monkeypatch.setenv("SANDBOX_RUNNER_BIND", "0.0.0.0:8123")
    assert embedded_runner_wanted(ALL) is True
    assert resolve_runner_url(ALL) == "http://127.0.0.1:8123"


@pytest.mark.parametrize("role", ["web", "worker", "sandbox-runner"])
def test_environments_enabled_is_ignored_outside_all_mode(monkeypatch, role):
    monkeypatch.setenv("ENVIRONMENTS_ENABLED", "true")
    roles = resolve_process_roles(role, None)
    assert embedded_runner_wanted(roles) is False
    assert resolve_runner_url(roles) is None


def test_the_embedded_runner_is_refused_in_production(monkeypatch):
    """In production the runner is its own service, the only Docker holder."""
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("ENVIRONMENTS_ENABLED", "true")
    with pytest.raises(SandboxRunnerConfigError, match="development only"):
        embedded_runner_wanted(ALL)


# --- TLS ---------------------------------------------------------------------


def test_no_tls_by_default():
    assert resolve_runner_server_tls() is None
    assert resolve_runner_ca() is None


def test_tls_needs_both_cert_and_key(monkeypatch, tmp_path):
    cert = tmp_path / "cert.pem"
    cert.write_text("x")
    monkeypatch.setenv("SANDBOX_RUNNER_TLS_CERT", str(cert))
    with pytest.raises(SandboxRunnerConfigError, match="both"):
        resolve_runner_server_tls()
    monkeypatch.delenv("SANDBOX_RUNNER_TLS_CERT")
    monkeypatch.setenv("SANDBOX_RUNNER_TLS_KEY", str(cert))
    with pytest.raises(SandboxRunnerConfigError, match="both"):
        resolve_runner_server_tls()


def test_tls_files_must_be_readable(monkeypatch, tmp_path):
    cert = tmp_path / "cert.pem"
    cert.write_text("x")
    monkeypatch.setenv("SANDBOX_RUNNER_TLS_CERT", str(cert))
    monkeypatch.setenv("SANDBOX_RUNNER_TLS_KEY", str(tmp_path / "missing.pem"))
    with pytest.raises(SandboxRunnerConfigError, match="SANDBOX_RUNNER_TLS_KEY"):
        resolve_runner_server_tls()


def test_tls_pair(monkeypatch, tmp_path):
    for name in ("cert.pem", "key.pem"):
        (tmp_path / name).write_text("x")
    monkeypatch.setenv("SANDBOX_RUNNER_TLS_CERT", str(tmp_path / "cert.pem"))
    monkeypatch.setenv("SANDBOX_RUNNER_TLS_KEY", str(tmp_path / "key.pem"))
    assert resolve_runner_server_tls() == ServerTls(
        str(tmp_path / "cert.pem"), str(tmp_path / "key.pem")
    )


def test_ca_bundle_must_be_readable(monkeypatch, tmp_path):
    monkeypatch.setenv("SANDBOX_RUNNER_TLS_CA", str(tmp_path / "nope.pem"))
    with pytest.raises(SandboxRunnerConfigError, match="SANDBOX_RUNNER_TLS_CA"):
        resolve_runner_ca()


# --- a caller's boot check (backend or worker) -----------------------------------


def test_caller_without_a_runner_checks_nothing_even_in_production(monkeypatch):
    """An install that never enables environments is untouched."""
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("SANDBOX_RUNNER_TLS_CA", "/nonexistent")
    assert check_backend_runner_config(WEB) is None


@pytest.mark.parametrize("roles", [WEB, WORKER], ids=["backend", "worker"])
def test_caller_with_a_url_refuses_a_missing_token_in_production(monkeypatch, roles):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://sandbox-runner:8100")
    with pytest.raises(SandboxRunnerConfigError, match="not set"):
        check_backend_runner_config(roles)


def test_caller_with_a_url_refuses_the_dev_token_in_production(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://sandbox-runner:8100")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", DEFAULT_SANDBOX_RUNNER_TOKEN)
    with pytest.raises(SandboxRunnerConfigError, match="insecure dev default"):
        check_backend_runner_config(WEB)


def test_caller_with_a_url_refuses_an_unreadable_ca(monkeypatch):
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "https://runner.example.com")
    monkeypatch.setenv("SANDBOX_RUNNER_TLS_CA", "/nonexistent/ca.pem")
    with pytest.raises(SandboxRunnerConfigError, match="SANDBOX_RUNNER_TLS_CA"):
        check_backend_runner_config(WEB)


def test_caller_with_a_url_and_a_real_token_boots(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://sandbox-runner:8100")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "a-real-secret")
    assert check_backend_runner_config(WEB) == "http://sandbox-runner:8100"


# --- the runtime, the output cap, the Docker host ----------------------------


def test_the_embedded_runner_validates_its_runtime_at_the_callers_boot(monkeypatch):
    monkeypatch.setenv("ENVIRONMENTS_ENABLED", "true")
    monkeypatch.setenv("ENVIRONMENT_RUNTIME", "kata")
    with pytest.raises(SandboxRunnerConfigError, match="ENVIRONMENT_RUNTIME"):
        check_backend_runner_config(ALL)


def test_a_caller_of_a_remote_runner_does_not_read_its_runtime(monkeypatch):
    """The runtime is the runner's setting, not its callers'."""
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://sandbox-runner:8100")
    monkeypatch.setenv("ENVIRONMENT_RUNTIME", "kata")
    assert check_backend_runner_config(WEB) == "http://sandbox-runner:8100"


def test_runtime_defaults_to_runc():
    assert resolve_environment_runtime() == "runc"


@pytest.mark.parametrize(
    ("raw", "expected"), [("runsc", "runsc"), (" RUNC ", "runc"), ("", "runc")]
)
def test_runtime_accepts_the_closed_set(monkeypatch, raw, expected):
    monkeypatch.setenv("ENVIRONMENT_RUNTIME", raw)
    assert resolve_environment_runtime() == expected


@pytest.mark.parametrize("raw", ["kata", "io.containerd.runc.v2", "runc,runsc"])
def test_runtime_refuses_anything_else_naming_the_valid_values(monkeypatch, raw):
    monkeypatch.setenv("ENVIRONMENT_RUNTIME", raw)
    with pytest.raises(SandboxRunnerConfigError) as exc_info:
        resolve_environment_runtime()
    assert "ENVIRONMENT_RUNTIME" in str(exc_info.value)
    assert "runc" in str(exc_info.value) and "runsc" in str(exc_info.value)


def test_output_cap_default():
    assert resolve_exec_max_output_bytes() == DEFAULT_ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES


@pytest.mark.parametrize("raw", ["0", "-1", "lots", str(ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES_MAX + 1)])
def test_output_cap_refuses_out_of_range(monkeypatch, raw):
    monkeypatch.setenv("ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES", raw)
    with pytest.raises(SandboxRunnerConfigError, match="ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES"):
        resolve_exec_max_output_bytes()


def test_docker_host_unset_means_discovery(monkeypatch):
    assert resolve_docker_host() is None
    monkeypatch.setenv("DOCKER_HOST", "  ")
    assert resolve_docker_host() is None
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    assert resolve_docker_host() == "unix:///var/run/docker.sock"


def test_settings_resolve_everything(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT_RUNTIME", "runsc")
    settings = resolve_runner_settings(embedded=False)
    assert settings.runtime == "runsc"
    assert settings.bind == BindAddress("0.0.0.0", 8100)
    assert settings.token == DEFAULT_SANDBOX_RUNNER_TOKEN
    assert settings.tls is None


def test_the_in_process_runner_never_serves_tls(monkeypatch, tmp_path):
    monkeypatch.setenv("SANDBOX_RUNNER_TLS_CERT", str(tmp_path / "missing.pem"))
    assert resolve_runner_settings(embedded=True).tls is None


@pytest.mark.parametrize("bind", ["0.0.0.0:8123", "[::]:8123", "10.0.0.5:8123"])
def test_the_in_process_runner_always_binds_loopback(monkeypatch, bind):
    """Its token is the public dev default — never off the machine."""
    monkeypatch.setenv("SANDBOX_RUNNER_BIND", bind)
    assert resolve_runner_settings(embedded=True).bind == BindAddress("127.0.0.1", 8123)
    assert resolve_runner_settings(embedded=False).bind.port == 8123


@pytest.mark.parametrize("env", ["", "development", "dev", "test", " Development "])
def test_the_dev_token_is_accepted_only_in_development(monkeypatch, env):
    monkeypatch.setenv("ENVIRONMENT", env)
    assert resolve_runner_token() == DEFAULT_SANDBOX_RUNNER_TOKEN


@pytest.mark.parametrize("env", ["staging", "qa", "preprod", "prod", "production", "devel"])
def test_any_non_dev_environment_refuses_a_missing_or_dev_token(monkeypatch, env):
    """Fail closed — not only `production` refuses the public token."""
    monkeypatch.setenv("ENVIRONMENT", env)
    with pytest.raises(SandboxRunnerConfigError, match="is not set"):
        resolve_runner_token()
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", DEFAULT_SANDBOX_RUNNER_TOKEN)
    with pytest.raises(SandboxRunnerConfigError, match="insecure dev default"):
        resolve_runner_token()
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "a-real-secret")
    assert resolve_runner_token() == "a-real-secret"


@pytest.mark.parametrize("env", ["staging", "production"])
def test_the_embedded_runner_is_refused_outside_development(monkeypatch, env):
    monkeypatch.setenv("ENVIRONMENT", env)
    monkeypatch.setenv("ENVIRONMENTS_ENABLED", "true")
    with pytest.raises(SandboxRunnerConfigError, match="development only"):
        embedded_runner_wanted(ALL)


@pytest.mark.asyncio
async def test_an_unreachable_docker_is_reported_not_raised(tmp_path):
    from backend.sandbox_runner.docker_backend import DockerHandle

    handle = DockerHandle(f"unix://{tmp_path / 'no-such-docker.sock'}")
    assert await handle.reachable() is False
    await handle.aclose()


# --- egress (egress) ------------------------------------


def test_egress_defaults_to_no_proxy_and_the_default_pool():
    from ipaddress import IPv4Network

    settings = resolve_egress_settings()
    assert settings.proxy_container is None  # no proxy: internet starts are refused
    assert settings.proxy_url == "http://egress-proxy:3128"
    assert settings.pool == IPv4Network("10.213.0.0/16")
    assert resolve_runner_settings(embedded=True).egress == settings


def test_egress_reads_the_proxy_container_and_the_proxys_port(monkeypatch):
    monkeypatch.setenv("EGRESS_PROXY_CONTAINER", " collhive-egress-proxy ")
    monkeypatch.setenv("EGRESS_PROXY_BIND", "0.0.0.0:3129")
    settings = resolve_egress_settings()
    assert settings.proxy_container == "collhive-egress-proxy"
    assert settings.proxy_url == "http://egress-proxy:3129"


@pytest.mark.parametrize("value", ["", "   "])
def test_an_empty_proxy_container_means_no_proxy(monkeypatch, value):
    monkeypatch.setenv("EGRESS_PROXY_CONTAINER", value)
    assert resolve_egress_settings().proxy_container is None


def test_a_bad_proxy_bind_refuses_the_runner(monkeypatch):
    monkeypatch.setenv("EGRESS_PROXY_BIND", "nonsense")
    with pytest.raises(SandboxRunnerConfigError, match="EGRESS_PROXY_BIND"):
        resolve_runner_settings(embedded=False)


@pytest.mark.parametrize(
    "value", ["10.213.0.0/16", "172.30.0.0/24", "192.168.77.0/29", " 10.0.0.0/8 "]
)
def test_a_private_pool_is_accepted(monkeypatch, value):
    monkeypatch.setenv("ENVIRONMENT_SANDBOX_NETWORK_POOL", value)
    assert str(resolve_sandbox_network_pool()) == value.strip()


@pytest.mark.parametrize(
    ("value", "match"),
    [
        ("nonsense", "is not an IPv4 network"),
        ("10.213.0.1/16", "is not an IPv4 network"),  # host bits set
        ("fd00::/64", "must be an IPv4 network"),
        ("10.213.0.0/30", "smaller than one sandbox network"),
        ("8.8.8.0/24", "must be private address space"),
        ("100.64.0.0/16", "must be private address space"),
    ],
)
def test_a_bad_pool_refuses_the_runner(monkeypatch, value, match):
    monkeypatch.setenv("ENVIRONMENT_SANDBOX_NETWORK_POOL", value)
    with pytest.raises(SandboxRunnerConfigError, match=match):
        resolve_runner_settings(embedded=False)


def test_gpus_with_gvisor_refuse_boot_naming_both_settings(monkeypatch):
    """GVisor's GPU support is experimental; a runner must not boot offering GPUs it
    would refuse every start of."""
    from backend.sandbox_runner.config import SandboxRunnerConfigError, resolve_runner_settings

    monkeypatch.setenv("ENVIRONMENT_RUNTIME", "runsc")
    monkeypatch.setenv("SANDBOX_RUNNER_GPUS", "all")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "t" * 40)
    with pytest.raises(SandboxRunnerConfigError) as raised:
        resolve_runner_settings(embedded=False)
    assert "SANDBOX_RUNNER_GPUS" in str(raised.value) and "ENVIRONMENT_RUNTIME=runsc" in str(
        raised.value
    )
    # gVisor alone, and GPUs under runc, still boot.
    monkeypatch.setenv("SANDBOX_RUNNER_GPUS", "none")
    assert resolve_runner_settings(embedded=False).runtime == "runsc"
    monkeypatch.setenv("ENVIRONMENT_RUNTIME", "runc")
    monkeypatch.setenv("SANDBOX_RUNNER_GPUS", "all")
    assert resolve_runner_settings(embedded=False).gpus.discover_all
