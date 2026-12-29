"""Sandbox runner configuration and boot refusals.

Pure env parsing plus file-existence checks, no network. Every function
raises `SandboxRunnerConfigError` with one actionable line; each entrypoint
turns that into its own refusal (`backend/sandbox_runner/__main__.py`: one
CRITICAL line and a hard exit; `backend/main.py`: a `RuntimeError` at
lifespan start, like the other production key guards).
"""

from __future__ import annotations

import os
import re
import ssl
from collections.abc import Mapping
from dataclasses import dataclass
from ipaddress import IPv4Network, ip_network
from pathlib import Path
from urllib.parse import urlsplit

from backend.constants import (
    DEFAULT_ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES,
    DEFAULT_ENVIRONMENT_RUNTIME,
    DEFAULT_ENVIRONMENT_SANDBOX_NETWORK_POOL,
    DEFAULT_ENVIRONMENTS_ENABLED,
    DEFAULT_SANDBOX_RUNNER_BIND,
    DEFAULT_SANDBOX_RUNNER_GPUS,
    DEFAULT_SANDBOX_RUNNER_ID,
    DEFAULT_SANDBOX_RUNNER_TOKEN,
    EGRESS_PROXY_ALIAS,
    EGRESS_REPORTS_FILE,
    EGRESS_RULES_FILE,
    ENV_DOCKER_HOST,
    ENV_EGRESS_PROXY_CONTAINER,
    ENV_ENVIRONMENT,
    ENV_ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES,
    ENV_ENVIRONMENT_RUNTIME,
    ENV_ENVIRONMENT_SANDBOX_NETWORK_POOL,
    ENV_ENVIRONMENTS_ENABLED,
    ENV_SANDBOX_RUNNER_BIND,
    ENV_SANDBOX_RUNNER_GPUS,
    ENV_SANDBOX_RUNNER_ID,
    ENV_SANDBOX_RUNNER_TLS_CA,
    ENV_SANDBOX_RUNNER_TLS_CERT,
    ENV_SANDBOX_RUNNER_TLS_KEY,
    ENV_SANDBOX_RUNNER_TOKEN,
    ENV_SANDBOX_RUNNER_URL,
    ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES_MAX,
    ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES_MIN,
    ENVIRONMENT_LABEL_RUNNER_ID,
    ENVIRONMENT_RUNTIMES,
    ENVIRONMENT_SANDBOX_NETWORK_PREFIX,
    SANDBOX_RUNNER_DEV_ENVIRONMENTS,
    SANDBOX_RUNNER_GPUS_MAX,
    SANDBOX_RUNNER_ID_PATTERN,
    SANDBOX_RUNNER_INTERNAL_HOSTS,
    SANDBOX_RUNNER_TLS_CA_MAX_BYTES,
    GpuVendor,
    env_bool,
    env_int,
    env_str,
)
from backend.egress_proxy.config import EgressProxyConfigError, resolve_egress_proxy_bind
from backend.process_role import ProcessRoles


class SandboxRunnerConfigError(RuntimeError):
    """A runner setting is missing or unsafe; the process must not start."""


@dataclass(frozen=True)
class BindAddress:
    host: str
    port: int


@dataclass(frozen=True)
class ServerTls:
    """The certificate chain and key the runner serves TLS with."""

    cert_file: str
    key_file: str


def _environment() -> str:
    return env_str(ENV_ENVIRONMENT, "").strip().lower()


def _is_development() -> bool:
    """Only an unset ENVIRONMENT or one of SANDBOX_RUNNER_DEV_ENVIRONMENTS is
    development. Fails closed: staging, a typo, anything else is not (the
    dev token is public in this repository)."""
    return _environment() in SANDBOX_RUNNER_DEV_ENVIRONMENTS


def _readable_file(var: str, path: str) -> str:
    if not os.path.isfile(path) or not os.access(path, os.R_OK):
        raise SandboxRunnerConfigError(f"{var}={path!r} is not a readable file.")
    return path


def resolve_runner_token() -> str:
    """The shared bearer token, refusing an unsafe one outside development.

    In development (`_is_development`) an unset token falls back to the dev
    default. Anywhere else — production, staging, any other ENVIRONMENT —
    an unset token and the dev default are both refused, with distinct
    messages (stricter than `backend.main._check_web_session_key`, which
    refuses only `production`/`prod`).
    """
    token = env_str(ENV_SANDBOX_RUNNER_TOKEN, None)
    if not _is_development():
        where = f"outside development ({ENV_ENVIRONMENT}={_environment()!r})"
        if token is None:
            raise SandboxRunnerConfigError(
                f"{ENV_SANDBOX_RUNNER_TOKEN} is not set. The sandbox runner and every backend "
                f"or worker that calls it need the same shared secret {where}: set 32+ "
                "random bytes (e.g. `openssl rand -hex 32`) on each."
            )
        if token.strip() == DEFAULT_SANDBOX_RUNNER_TOKEN:
            raise SandboxRunnerConfigError(
                f"{ENV_SANDBOX_RUNNER_TOKEN} is using the insecure dev default {where}. "
                "Set 32+ random bytes (e.g. `openssl rand -hex 32`) on the sandbox runner and "
                "on every backend or worker that calls it."
            )
    if token is None:
        return DEFAULT_SANDBOX_RUNNER_TOKEN
    return token.strip()


def resolve_runner_bind() -> BindAddress:
    """Parse `SANDBOX_RUNNER_BIND` (`host:port`, IPv6 as `[::]:8100`)."""
    raw = env_str(ENV_SANDBOX_RUNNER_BIND, DEFAULT_SANDBOX_RUNNER_BIND).strip()
    host, sep, port_raw = raw.rpartition(":")
    if not sep or not host:
        raise SandboxRunnerConfigError(
            f"{ENV_SANDBOX_RUNNER_BIND}={raw!r} is not host:port "
            f"(e.g. {DEFAULT_SANDBOX_RUNNER_BIND!r}, or '[::]:8100' for IPv6)."
        )
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        port = int(port_raw)
    except ValueError:
        port = -1
    if not 1 <= port <= 65535:
        raise SandboxRunnerConfigError(
            f"{ENV_SANDBOX_RUNNER_BIND}={raw!r} has no valid port (1-65535)."
        )
    return BindAddress(host=host, port=port)


def resolve_runner_server_tls() -> ServerTls | None:
    """The runner's own TLS (`SANDBOX_RUNNER_TLS_CERT` + `_KEY`), or None for
    plain HTTP on the internal network. One without the other is refused."""
    cert = env_str(ENV_SANDBOX_RUNNER_TLS_CERT, None)
    key = env_str(ENV_SANDBOX_RUNNER_TLS_KEY, None)
    if cert is None and key is None:
        return None
    if cert is None or key is None:
        raise SandboxRunnerConfigError(
            f"Set both {ENV_SANDBOX_RUNNER_TLS_CERT} and {ENV_SANDBOX_RUNNER_TLS_KEY} to serve "
            "TLS, or neither for plain HTTP on the internal network."
        )
    return ServerTls(
        cert_file=_readable_file(ENV_SANDBOX_RUNNER_TLS_CERT, cert.strip()),
        key_file=_readable_file(ENV_SANDBOX_RUNNER_TLS_KEY, key.strip()),
    )


def resolve_runner_ca() -> str | None:
    """`SANDBOX_RUNNER_TLS_CA`: a CA bundle the caller verifies the runner
    against, or None for the system trust store."""
    ca = env_str(ENV_SANDBOX_RUNNER_TLS_CA, None)
    if ca is None:
        return None
    return _readable_file(ENV_SANDBOX_RUNNER_TLS_CA, ca.strip())


def environments_enabled() -> bool:
    """`ENVIRONMENTS_ENABLED`: whether `all` mode may run the runner in-process."""
    return env_bool(ENV_ENVIRONMENTS_ENABLED, DEFAULT_ENVIRONMENTS_ENABLED)


def embedded_runner_wanted(roles: ProcessRoles) -> bool:
    """Whether this process should try to start the in-process (dev) runner.

    Only `all` mode, only with `ENVIRONMENTS_ENABLED=true`, and only in
    development (`_is_development`): anywhere else the runner is its own
    service, the only one holding the Docker socket. Whether it then actually starts also depends on
    Docker being reachable (`backend/sandbox_runner/embedded.py`).
    """
    if roles.process_role != "all" or not environments_enabled():
        return False
    if not _is_development():
        raise SandboxRunnerConfigError(
            f"{ENV_ENVIRONMENTS_ENABLED}=true runs the sandbox runner inside the backend, which "
            f"is for development only and refused with {ENV_ENVIRONMENT}={_environment()!r}. "
            "Run the `sandbox-runner` service and set SANDBOX_RUNNER_URL instead."
        )
    return True


def check_runner_base_url(raw: str, *, source: str = ENV_SANDBOX_RUNNER_URL) -> str:
    """*raw* as a runner's base URL (trailing slash dropped), or `SandboxRunnerConfigError`.

    It must be `https://`, or `http://` to a host in `SANDBOX_RUNNER_INTERNAL_HOSTS` (the
    runner's compose service on the dedicated internal network, or loopback): plain HTTP to
    anything else would carry the token and every command across a network we do not control.
    No userinfo, query or fragment (the token is sent as a bearer header). *source* names where
    the value came from, for the message (the env var, or a field of the admin form). The rule
    of a seeded `SANDBOX_RUNNER_URL` and of an admin-entered runner address."""
    url = raw.strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SandboxRunnerConfigError(
            f"{source}={raw!r} is not an http(s) URL (e.g. 'http://sandbox-runner:8100')."
        )
    if parts.query or parts.fragment or parts.username or parts.password:
        raise SandboxRunnerConfigError(
            f"{source} must be a plain base URL with no credentials, query or fragment "
            "(the token is set separately)."
        )
    if parts.scheme == "http" and parts.hostname.lower() not in SANDBOX_RUNNER_INTERNAL_HOSTS:
        raise SandboxRunnerConfigError(
            f"{source}={raw!r} uses plain http to a host outside the internal "
            f"network ({', '.join(SANDBOX_RUNNER_INTERNAL_HOSTS)}). A remote sandbox runner "
            f"needs https:// (it serves {ENV_SANDBOX_RUNNER_TLS_CERT}/"
            f"{ENV_SANDBOX_RUNNER_TLS_KEY}; give the caller its private CA, if it has one)."
        )
    return url


def resolve_runner_url(roles: ProcessRoles) -> str | None:
    """The runner URL the Default runner is seeded from, or None when none is configured.

    An explicit `SANDBOX_RUNNER_URL` wins (`check_runner_base_url`). Otherwise, when this
    process runs the in-process runner, it is reached on loopback at `SANDBOX_RUNNER_BIND`'s
    port. The URL is **seed-only** on the backend and the workers: it creates
    the Default row of `sandbox_runners` on first boot, and the database is authoritative after.
    """
    raw = env_str(ENV_SANDBOX_RUNNER_URL, None)
    if raw is not None:
        return check_runner_base_url(raw)
    if embedded_runner_wanted(roles):
        return f"http://127.0.0.1:{resolve_runner_bind().port}"
    return None


def seed_runner_url() -> str | None:
    """The explicit `SANDBOX_RUNNER_URL` (validated), or None. Unlike `resolve_runner_url` it
    ignores the in-process dev runner: that one is the implicit default, never a row."""
    raw = env_str(ENV_SANDBOX_RUNNER_URL, None)
    return check_runner_base_url(raw) if raw is not None else None


class CaPemError(ValueError):
    """A certificate-authority PEM that cannot be used: ``code`` is the refusal code the admin API
    returns, ``message`` one sentence."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


_PEM_LABEL = re.compile(r"-----BEGIN ([A-Z0-9 ]+)-----")
_CERTIFICATE_LABELS = ("CERTIFICATE", "TRUSTED CERTIFICATE")


def check_ca_pem(raw: str | None) -> str | None:
    """*raw* as the PEM text of a certificate authority, stripped; None for a blank value (the
    system trust store applies). `CaPemError` for text that is not PEM, a PEM holding anything but
    certificates (a private key pasted by mistake must never be stored), a bundle OpenSSL cannot
    load, or one over `SANDBOX_RUNNER_TLS_CA_MAX_BYTES`. The rule of an admin-entered CA and of a
    seeded `SANDBOX_RUNNER_TLS_CA` alike."""
    pem = (raw or "").strip()
    if not pem:
        return None
    if len(pem.encode()) > SANDBOX_RUNNER_TLS_CA_MAX_BYTES:
        raise CaPemError(
            "tls_ca_too_large",
            f"A certificate authority bundle is at most {SANDBOX_RUNNER_TLS_CA_MAX_BYTES} bytes.",
        )
    labels = _PEM_LABEL.findall(pem)
    if not labels:
        raise CaPemError(
            "tls_ca_invalid",
            "The certificate authority is not PEM text (it starts with "
            "-----BEGIN CERTIFICATE-----).",
        )
    if any(label not in _CERTIFICATE_LABELS for label in labels):
        raise CaPemError(
            "tls_ca_not_certificates",
            "The certificate authority must hold certificates only (no private key or other "
            "PEM block).",
        )
    try:
        stats = ssl.create_default_context(cadata=pem).cert_store_stats()
    except (ssl.SSLError, ValueError) as exc:
        raise CaPemError(
            "tls_ca_invalid", "The certificate authority could not be read as PEM."
        ) from exc
    if not (stats.get("x509") or stats.get("x509_ca")):
        raise CaPemError("tls_ca_invalid", "The certificate authority holds no certificate.")
    return pem


def seed_runner_ca_pem() -> str | None:
    """The PEM text of `SANDBOX_RUNNER_TLS_CA` (the file is read once, at the seed), or None.
    Validated as certificates: a file that also holds a private key refuses (a
    `SandboxRunnerConfigError` naming the variable) rather than storing the key."""
    path = resolve_runner_ca()
    if path is None:
        return None
    try:
        return check_ca_pem(Path(path).read_text(encoding="utf-8"))
    except (CaPemError, UnicodeDecodeError) as exc:
        message = exc.message if isinstance(exc, CaPemError) else "it is not text"
        raise SandboxRunnerConfigError(f"{ENV_SANDBOX_RUNNER_TLS_CA}={path!r}: {message}") from exc


def embedded_runner_endpoint() -> tuple[str, str]:
    """`(base URL, token)` of the in-process dev runner, the implicit default."""
    return f"http://127.0.0.1:{resolve_runner_bind().port}", resolve_runner_token()


def ignored_seed_variables() -> list[str]:
    """The seed-only runner variables that are set (the URL and the CA; the token is also the
    runner process's own, so it is not worth a warning): once the Default runner has been seeded
    they are ignored, and the boot says so."""
    return [
        name
        for name in (ENV_SANDBOX_RUNNER_URL, ENV_SANDBOX_RUNNER_TLS_CA)
        if env_str(name, None) is not None
    ]


def check_embedded_runner_config(roles: ProcessRoles) -> None:
    """The boot check once the seed has run: the runner variables are ignored, but the in-process
    dev runner (`ENVIRONMENTS_ENABLED`) is still this process's own setting and is validated."""
    if embedded_runner_wanted(roles):
        resolve_runner_settings(embedded=True)


def check_backend_runner_config(roles: ProcessRoles) -> str | None:
    """A caller's boot check (backend or worker): the runner URL it will
    call, if any, with a safe token and a readable CA bundle.

    Returns None (and checks nothing) when no runner is configured, so an
    install that never enables environments is untouched.
    """
    url = resolve_runner_url(roles)
    if url is None:
        return None
    resolve_runner_token()
    resolve_runner_ca()
    seed_runner_ca_pem()  # a CA file that holds a private key refuses the boot, naming the variable
    if embedded_runner_wanted(roles):
        # This process serves the runner too: validate its settings now.
        resolve_runner_settings(embedded=True)
    return url


def resolve_environment_runtime() -> str:
    """`ENVIRONMENT_RUNTIME`: the OCI runtime of every sandbox.

    A closed set (`runc` | `runsc`); unset or blank means `runc`, anything
    else refuses to boot the runner, naming the valid values.
    """
    raw = env_str(ENV_ENVIRONMENT_RUNTIME, DEFAULT_ENVIRONMENT_RUNTIME)
    runtime = raw.strip().lower()
    if runtime not in ENVIRONMENT_RUNTIMES:
        raise SandboxRunnerConfigError(
            f"{ENV_ENVIRONMENT_RUNTIME}={raw!r} is not valid — must be one of "
            f"{list(ENVIRONMENT_RUNTIMES)} (unset means {DEFAULT_ENVIRONMENT_RUNTIME!r}; "
            "`runsc` needs gVisor installed and registered with Docker)."
        )
    return runtime


def resolve_exec_max_output_bytes() -> int:
    """`ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES`: the per-command output cap, validated."""
    try:
        value = env_int(
            ENV_ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES, DEFAULT_ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES
        )
    except ValueError as exc:
        raise SandboxRunnerConfigError(str(exc)) from exc
    if not ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES_MIN <= value <= ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES_MAX:
        raise SandboxRunnerConfigError(
            f"{ENV_ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES}={value} must be between "
            f"{ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES_MIN} and "
            f"{ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES_MAX} bytes."
        )
    return value


def resolve_docker_host() -> str | None:
    """`DOCKER_HOST`, or None for aiodocker's own discovery."""
    raw = env_str(ENV_DOCKER_HOST, None)
    return raw.strip() if raw is not None else None


_RUNNER_ID = re.compile(SANDBOX_RUNNER_ID_PATTERN)


def check_runner_id(value: str) -> str:
    """*value* if it is a valid runner id (a short slug), else
    `SandboxRunnerConfigError` naming the variable."""
    if not _RUNNER_ID.fullmatch(value):
        raise SandboxRunnerConfigError(
            f"{ENV_SANDBOX_RUNNER_ID}={value!r} must be a short slug: lowercase letters, "
            "digits and '-', starting with a letter or digit, at most 63 characters."
        )
    return value


def resolve_runner_id() -> str:
    """`SANDBOX_RUNNER_ID` (empty = unset = "default"), validated."""
    return check_runner_id(env_str(ENV_SANDBOX_RUNNER_ID, DEFAULT_SANDBOX_RUNNER_ID).strip())


@dataclass(frozen=True)
class GpuEntry:
    """One GPU named in `SANDBOX_RUNNER_GPUS`: *ref* is an NVIDIA index or UUID, or an AMD or
    Intel render node name (`renderD129`)."""

    vendor: GpuVendor
    ref: str

    @property
    def token(self) -> str:
        return f"{self.vendor.value}:{self.ref}"


@dataclass(frozen=True)
class GpuSetting:
    """`SANDBOX_RUNNER_GPUS`: `none` (no entries, not `all`), `all`, or a list."""

    discover_all: bool = False
    entries: tuple[GpuEntry, ...] = ()

    @property
    def enabled(self) -> bool:
        return self.discover_all or bool(self.entries)


_NVIDIA_REF = re.compile(
    r"0|[1-9][0-9]{0,2}|GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
)
_RENDER_NODE_REF = re.compile(r"renderD[0-9]{3}")
GPU_SETTING_FORMS = (
    "`none`, `all` (NVIDIA and AMD only), or a comma list of `nvidia:<index or GPU-uuid>`, "
    "`amd:renderD<N>` and `intel:renderD<N>` (for example `nvidia:0,intel:renderD129`)"
)


def parse_gpu_setting(raw: str | None) -> GpuSetting:
    """Parse `SANDBOX_RUNNER_GPUS` (unset or empty is `none`), or raise
    `SandboxRunnerConfigError` naming the bad entry. `none` and `all` stand alone."""
    text = (raw if raw is not None else DEFAULT_SANDBOX_RUNNER_GPUS).strip()
    if not text or text.lower() == "none":
        return GpuSetting()
    if text.lower() == "all":
        return GpuSetting(discover_all=True)
    entries: list[GpuEntry] = []
    for part in text.split(","):
        token = part.strip()
        vendor_name, _, ref = token.partition(":")
        try:
            vendor = GpuVendor(vendor_name.strip().lower())
        except ValueError:
            raise SandboxRunnerConfigError(
                f"{ENV_SANDBOX_RUNNER_GPUS} entry {token!r} is not understood: the vendor must "
                f"be nvidia, amd or intel. Use {GPU_SETTING_FORMS}."
            ) from None
        ref = ref.strip()
        pattern = _NVIDIA_REF if vendor is GpuVendor.NVIDIA else _RENDER_NODE_REF
        if not pattern.fullmatch(ref):
            raise SandboxRunnerConfigError(
                f"{ENV_SANDBOX_RUNNER_GPUS} entry {token!r} is not a valid "
                f"{vendor.value.upper()} GPU: expected "
                + (
                    "an index or a GPU-<uuid>."
                    if vendor is GpuVendor.NVIDIA
                    else "a render node such as renderD129."
                )
                + f" Use {GPU_SETTING_FORMS}."
            )
        entry = GpuEntry(vendor, ref)
        if entry in entries:
            raise SandboxRunnerConfigError(f"{ENV_SANDBOX_RUNNER_GPUS} lists {entry.token} twice.")
        entries.append(entry)
    if len(entries) > SANDBOX_RUNNER_GPUS_MAX:
        raise SandboxRunnerConfigError(
            f"{ENV_SANDBOX_RUNNER_GPUS} lists {len(entries)} GPUs; at most "
            f"{SANDBOX_RUNNER_GPUS_MAX} are supported."
        )
    return GpuSetting(entries=tuple(entries))


def resolve_gpu_setting() -> GpuSetting:
    """`SANDBOX_RUNNER_GPUS`, parsed (read only by the sandbox runner)."""
    return parse_gpu_setting(env_str(ENV_SANDBOX_RUNNER_GPUS, DEFAULT_SANDBOX_RUNNER_GPUS))


def runner_owns(labels: Mapping[str, str] | None, runner_id: str) -> bool:
    """Whether a sandbox or sandbox network with these labels is this runner's.
    No label counts as the "default" runner's (made before runners had ids)."""
    owner = (labels or {}).get(ENVIRONMENT_LABEL_RUNNER_ID) or DEFAULT_SANDBOX_RUNNER_ID
    return owner == runner_id


@dataclass(frozen=True)
class EgressSettings:
    """How the runner gives an internet-enabled sandbox its network:
    the egress proxy's container (None: no proxy,
    so such a start is refused), the URL sandboxes reach it at, and the
    pool per-sandbox networks are carved from."""

    proxy_container: str | None
    proxy_url: str
    pool: IPv4Network
    # Where the shared egress rules file is written: the
    # fixed path both containers mount; tests point it at a temp directory.
    rules_file: Path = Path(EGRESS_RULES_FILE)
    # The refusal report the proxy writes (read-only here; served at `GET /egress/refusals`).
    reports_file: Path = Path(EGRESS_REPORTS_FILE)


def resolve_sandbox_network_pool() -> IPv4Network:
    """`ENVIRONMENT_SANDBOX_NETWORK_POOL`: a non-global IPv4 range (host bits
    zero) holding at least one /ENVIRONMENT_SANDBOX_NETWORK_PREFIX."""
    raw = env_str(ENV_ENVIRONMENT_SANDBOX_NETWORK_POOL, DEFAULT_ENVIRONMENT_SANDBOX_NETWORK_POOL)
    try:
        pool = ip_network(raw.strip(), strict=True)
    except ValueError as exc:
        raise SandboxRunnerConfigError(
            f"{ENV_ENVIRONMENT_SANDBOX_NETWORK_POOL}={raw!r} is not an IPv4 network "
            f"(e.g. {DEFAULT_ENVIRONMENT_SANDBOX_NETWORK_POOL!r}): {exc}"
        ) from exc
    if not isinstance(pool, IPv4Network):
        raise SandboxRunnerConfigError(
            f"{ENV_ENVIRONMENT_SANDBOX_NETWORK_POOL}={raw!r} must be an IPv4 network."
        )
    if pool.prefixlen > ENVIRONMENT_SANDBOX_NETWORK_PREFIX:
        raise SandboxRunnerConfigError(
            f"{ENV_ENVIRONMENT_SANDBOX_NETWORK_POOL}={raw!r} is smaller than one sandbox "
            f"network (/{ENVIRONMENT_SANDBOX_NETWORK_PREFIX})."
        )
    if pool.is_global or not pool.is_private:
        # The proxy joins every sandbox network, so a sandbox subnet in public
        # space would shadow those public addresses for the proxy.
        raise SandboxRunnerConfigError(
            f"{ENV_ENVIRONMENT_SANDBOX_NETWORK_POOL}={raw!r} must be private address space "
            "(e.g. inside 10.0.0.0/8)."
        )
    return pool


def resolve_egress_settings() -> EgressSettings:
    """`EGRESS_PROXY_CONTAINER` (unset: no proxy), the proxy's port
    (`EGRESS_PROXY_BIND`, shared with the proxy) and the network pool."""
    container = env_str(ENV_EGRESS_PROXY_CONTAINER, None)
    try:
        port = resolve_egress_proxy_bind().port
    except EgressProxyConfigError as exc:
        raise SandboxRunnerConfigError(str(exc)) from exc
    return EgressSettings(
        proxy_container=container.strip() if container is not None else None,
        proxy_url=f"http://{EGRESS_PROXY_ALIAS}:{port}",
        pool=resolve_sandbox_network_pool(),
    )


@dataclass(frozen=True)
class RunnerSettings:
    """Everything the runner process resolves at boot, validated."""

    token: str
    bind: BindAddress
    tls: ServerTls | None
    runtime: str
    exec_max_output_bytes: int
    docker_host: str | None
    egress: EgressSettings
    runner_id: str = DEFAULT_SANDBOX_RUNNER_ID
    gpus: GpuSetting = GpuSetting()


def resolve_runner_settings(*, embedded: bool) -> RunnerSettings:
    """Resolve and validate every runner setting, or raise
    `SandboxRunnerConfigError` naming the first bad one. The in-process dev
    runner (`embedded=True`) is reached on loopback HTTP only: it never
    serves TLS and always binds 127.0.0.1 (SANDBOX_RUNNER_BIND's host is
    ignored, its port kept) — a dev token on 0.0.0.0 would be a public door."""
    bind = resolve_runner_bind()
    if embedded:
        bind = BindAddress(host="127.0.0.1", port=bind.port)
    runtime = resolve_environment_runtime()
    gpus = resolve_gpu_setting()
    if gpus.enabled and runtime == "runsc":
        # GVisor's GPU support is experimental, so a runner could only report GPUs
        # and then refuse every GPU start. Refuse to boot instead.
        raise SandboxRunnerConfigError(
            f"{ENV_SANDBOX_RUNNER_GPUS} offers GPUs but {ENV_ENVIRONMENT_RUNTIME}=runsc: a GPU "
            "sandbox runs under runc only. Set "
            f"{ENV_ENVIRONMENT_RUNTIME}=runc, or {ENV_SANDBOX_RUNNER_GPUS}=none."
        )
    return RunnerSettings(
        token=resolve_runner_token(),
        bind=bind,
        tls=None if embedded else resolve_runner_server_tls(),
        runtime=runtime,
        exec_max_output_bytes=resolve_exec_max_output_bytes(),
        docker_host=resolve_docker_host(),
        runner_id=resolve_runner_id(),
        egress=resolve_egress_settings(),
        gpus=gpus,
    )
