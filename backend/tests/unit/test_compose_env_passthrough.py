"""Every env-var passthrough of the form ``${VAR:-default}`` in
``docker-compose.prod.yml``'s backend (and worker, if one is ever added)
``environment:`` block must be read on the Python side by a helper that
treats an empty string exactly like an absent variable — with ONE
documented exception (see ``_EMPTY_IS_MEANINGFUL`` below) where empty is a
deliberate, load-bearing value instead.

Docker Compose's ``${VAR:-default}`` substitutes ``default`` when ``VAR``
is unset *or* the empty string — from the container's point of view, ``VAR``
left blank in ``.env`` and ``VAR`` never mentioned at all are
indistinguishable, both arrive as ``VAR=`` in the ``environment:`` block.
That is exactly the shape that crashed production boot:
``SETUP_TOKEN_TTL_HOURS: ${SETUP_TOKEN_TTL_HOURS:-}`` plus
``int(os.environ.get(..., 24))`` raised
``ValueError: invalid literal for int() with base 10: ''`` because the key
IS present (as ``''``), so the Python-side default was never substituted.

This test PARSES the real compose file (via PyYAML, not a hand-copied
literal) so it can never drift from what compose actually ships, discovers
every such passthrough with a FLAT default (no nested ``${...}`` — see
``_FLAT_PASSTHROUGH`` below for why those are excluded), and requires every
discovered var to be accounted for in exactly one of three registries:

  - ``_PROBES`` — a zero-arg callable invoking the REAL production reading
    code path for that var; asserts ``VAR=''`` behaves EXACTLY like ``VAR``
    unset. Reserved for vars whose reader is a genuinely separate,
    independently-testable function (not just a bare ``env_str``/``env_bool``
    call with no wrapping logic — see the note
    below for why that distinction matters).
  - ``_EMPTY_IS_MEANINGFUL`` — the OPPOSITE assertion: ``VAR=''`` must NOT
    equal the unset result. Exactly one var lives here today
    (``CORS_ALLOW_ORIGINS``).
  - ``_SHELL_ONLY_VARS`` — the var's only consumer is a shell script (not
    Python), with a comment naming that script's own empty-tolerant
    fallback.

A var found in the compose file that appears in none of the three fails
the discovery test below by name.

**Confirmed by mutation:** an earlier version of
this file put ``CORS_ALLOW_ORIGINS``, ``BOOTSTRAP_ADMIN_EMAIL``,
``LOG_LEVEL``, ``LOG_REQUEST_BODIES``, ``DEV_AUTH_BYPASS`` and
``ENVIRONMENT`` in ``_PROBES`` as bare lambdas re-implementing
``env_str(...)``/``env_bool(...)`` calls with the SAME shape as the real
call sites — which meant they tested ``env_str``/``env_bool`` a second
time (already covered directly by ``test_env_helpers.py``) and NOTHING
about the actual production module. Reverting ``backend/main.py``'s real
CORS read back to a bare ``os.environ.get(...)`` left every test in this
file green, because none of them executed that line. Two structural fixes,
both landed together:

1. Any var whose production reader is just a bare
   ``env_str``/``env_int``/``env_float``/``env_bool`` call with no
   wrapping logic worth re-testing is now covered GENERICALLY instead: by
   ``test_no_bare_env_reads.py`` (proves every real call site, everywhere
   in ``backend/``, actually goes through one of those four helpers or a
   justified, allowlisted exception) composed with ``test_env_helpers.py``
   (proves those helpers' own empty-handling directly). A per-var lambda
   here would only re-test that composition a second time — seeing
   ``_GENERIC_HELPER_HANDLED`` below.
2. ``CORS_ALLOW_ORIGINS`` moved to ``_EMPTY_IS_MEANINGFUL``, probing the
   REAL ``backend.main._resolve_cors_origins()`` (extracted specifically
   so this test can call it), not a re-implementation.

Hermetic — no database; every probe here is a pure function over
``os.environ``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from backend.constants import (
    DEFAULT_CHAT_QUEUE_STALL_SECONDS,
    DEFAULT_CHAT_RUNNER_CONCURRENCY,
    DEFAULT_CHAT_RUNNER_POLL_SECONDS,
    DEFAULT_ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES,
    DEFAULT_SETUP_TOKEN_TTL_HOURS,
    ENV_CHAT_QUEUE_STALL_SECONDS,
    ENV_CHAT_RUNNER_CONCURRENCY,
    ENV_CHAT_RUNNER_POLL_SECONDS,
    ENV_ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES,
    ENV_SETUP_TOKEN_TTL_HOURS,
    _parse_chat_queue_stall_seconds,
    _parse_chat_runner_concurrency,
    _parse_chat_runner_poll_seconds,
    resolve_web_allowed_origin,
)
from backend.db.seed import _oidc_fields_from_env
from backend.egress_proxy.config import resolve_egress_proxy_bind
from backend.main import _resolve_cors_origins
from backend.process_role import resolve_process_roles
from backend.sandbox_runner.config import (
    resolve_environment_runtime,
    resolve_exec_max_output_bytes,
    resolve_gpu_setting,
    resolve_runner_bind,
    resolve_runner_ca,
    resolve_runner_id,
    resolve_runner_server_tls,
    resolve_runner_token,
    resolve_runner_url,
    resolve_sandbox_network_pool,
)
from backend.services.auth_local import _setup_token_ttl

_REPO_ROOT = Path(__file__).resolve().parents[3]
_COMPOSE_PROD = _REPO_ROOT / "docker-compose.prod.yml"

# Only a FLAT default (no nested `${...}`) is in scope here — a compound
# default like `PUBLIC_URL: ${PUBLIC_URL:-https://${DOMAIN:?...}}` derives
# its fallback from ANOTHER var entirely and has its own dedicated coverage
# in test_env_example_boot_guards.py; this file's mechanism (set VAR='',
# compare against VAR-unset) doesn't apply to a default that isn't a plain
# string. `${VAR:?...}` (required, no default at all — PGCRYPTO_KEY etc.)
# never matches `:-` and is correctly never discovered here either.
_FLAT_PASSTHROUGH = re.compile(r"\$\{([A-Z][A-Z0-9_]*):-([^{}]*)\}")

# Vars whose companions must be forced absent alongside the var under test,
# so the probe's result is attributable to that one var (several probes
# read more than one env var at once — the three OIDC seed fields, and CORS's own
# admin-portal-origin/web-allowed-origin compat shims).
_COMPANIONS: dict[str, tuple[str, ...]] = {
    "OIDC_ISSUER": ("OIDC_CLIENT_ID", "OIDC_AUDIENCE"),
    "OIDC_CLIENT_ID": ("OIDC_ISSUER", "OIDC_AUDIENCE"),
    "OIDC_AUDIENCE": ("OIDC_ISSUER", "OIDC_CLIENT_ID"),
    "CORS_ALLOW_ORIGINS": ("ADMIN_PORTAL_ORIGIN", "WEB_ALLOWED_ORIGIN"),
    # The token resolver's production refusal reads ENVIRONMENT
    # too — forced absent so the probe compares the dev fallback both ways.
    "SANDBOX_RUNNER_TOKEN": ("ENVIRONMENT",),
    "SANDBOX_RUNNER_URL": ("ENVIRONMENTS_ENABLED",),
    "SANDBOX_RUNNER_TLS_CERT": ("SANDBOX_RUNNER_TLS_KEY",),
    "SANDBOX_RUNNER_TLS_KEY": ("SANDBOX_RUNNER_TLS_CERT",),
}

_PROBES = {
    # backend/constants.py::resolve_web_allowed_origin
    "WEB_ALLOWED_ORIGIN": resolve_web_allowed_origin,
    # backend/db/seed.py::_oidc_fields_from_env — first-boot OIDC seed.
    "OIDC_ISSUER": _oidc_fields_from_env,
    "OIDC_CLIENT_ID": _oidc_fields_from_env,
    "OIDC_AUDIENCE": _oidc_fields_from_env,
    # THE empty-string-crash site: backend/services/auth_local.py::_setup_token_ttl.
    "SETUP_TOKEN_TTL_HOURS": _setup_token_ttl,
    # The sandbox runner's own resolvers in
    # backend/sandbox_runner/config.py (each wraps its read in parsing or a
    # boot refusal, so they are probed directly rather than generically).
    "SANDBOX_RUNNER_TOKEN": resolve_runner_token,
    "SANDBOX_RUNNER_BIND": resolve_runner_bind,
    "SANDBOX_RUNNER_ID": resolve_runner_id,
    "SANDBOX_RUNNER_GPUS": resolve_gpu_setting,
    "SANDBOX_RUNNER_URL": lambda: resolve_runner_url(resolve_process_roles("web", None)),
    "SANDBOX_RUNNER_TLS_CA": resolve_runner_ca,
    "SANDBOX_RUNNER_TLS_CERT": resolve_runner_server_tls,
    "SANDBOX_RUNNER_TLS_KEY": resolve_runner_server_tls,
    "ENVIRONMENT_RUNTIME": resolve_environment_runtime,
    "ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES": resolve_exec_max_output_bytes,
    # Read by the egress proxy AND the sandbox runner
    # (the port its sandboxes' HTTP_PROXY points at), and the runner's pool.
    "EGRESS_PROXY_BIND": resolve_egress_proxy_bind,
    "ENVIRONMENT_SANDBOX_NETWORK_POOL": resolve_sandbox_network_pool,
    # The chat runner's own validated numeric settings
    # (resolved once at import in backend/constants.py; the parsers are the
    # production code, probed directly).
    "CHAT_RUNNER_CONCURRENCY": _parse_chat_runner_concurrency,
    "CHAT_RUNNER_POLL_SECONDS": _parse_chat_runner_poll_seconds,
    "CHAT_QUEUE_STALL_SECONDS": _parse_chat_queue_stall_seconds,
}

# CORS_ALLOW_ORIGINS is the ONE var in this compose file whose Python
# default is non-empty AND whose empty value is meaningful — every OTHER discovered var either has
# an empty Python default
# already (so "empty" and "unset" can't disagree) or is a validated
# closed-set enum (handled generically below). Probes here assert the
# OPPOSITE of _PROBES: `VAR=''` must NOT equal the unset result.
_EMPTY_IS_MEANINGFUL = {
    # backend/main.py::_resolve_cors_origins — extracted specifically so
    # this test exercises the REAL production function, not a
    # re-implementation of its parsing.
    "CORS_ALLOW_ORIGINS": _resolve_cors_origins,
}

# Vars whose production reader is a BARE env_str/env_int/env_float/env_bool
# call with no wrapping logic of its own worth re-testing here — correctness for these is proven by
# the COMPOSITION of
# test_no_bare_env_reads.py (every real call site for these names, across
# every file in backend/, is statically proven to go through one of the
# four helpers or a justified exception) and test_env_helpers.py (those
# four helpers' own absent/empty/whitespace-only -> default behaviour is
# tested directly). A lambda re-implementing the same one-line call here
# would test that composition a second time, not the production module —
# exactly the vacuous-probe shape.
_GENERIC_HELPER_HANDLED = {
    "BOOTSTRAP_ADMIN_EMAIL",
    "LOG_LEVEL",
    "LOG_REQUEST_BODIES",
    "DEV_AUTH_BYPASS",
    "ENVIRONMENT",
    # Also read by backend/services/oauth_consent.py's
    # consent_message_origins (the admin portal's origin), as a bare
    # env_str(ENV_ADMIN_DOMAIN, None) — empty means unset there too. The
    # entrypoint's own empty-tolerant check (below) is unchanged.
    "ADMIN_DOMAIN",
    # The bus's optional direct URL for its LISTEN
    # connection, read by backend/bus/postgres.py as env_str(ENV_BUS_DATABASE_URL,
    # None) - empty means unset, falling back to DATABASE_URL.
    "BUS_DATABASE_URL",
}

# FORWARDED_ALLOW_IPS's only consumer is backend/docker-entrypoint.sh, which
# has its own bash `${FORWARDED_ALLOW_IPS:-127.0.0.1}` substitution — bash's
# `:-` operator is ALSO empty-tolerant (substitutes on unset OR null/empty),
# so this var never reaches a Python `os.environ.get` call at all and needs
# no probe here.
#
# DOMAIN / ADMIN_DOMAIN: passed through with an EMPTY
# default only so backend/docker-entrypoint.sh can refuse to boot when the
# two hostnames are equal; the check is `[ -n "$domain" ] && [ -n
# "$admin_domain" ] && [ "$domain" = "$admin_domain" ]`, so empty means
# "not set, skip the check". No Python code reads DOMAIN; ADMIN_DOMAIN is
# also read by Python (see _GENERIC_HELPER_HANDLED above).
_SHELL_ONLY_VARS = {"FORWARDED_ALLOW_IPS", "DOMAIN"}


def _flat_passthroughs(service_name: str) -> dict[str, str]:
    """``{VAR: default}`` for every backend-service env var written as a
    flat ``${VAR:-default}`` form (self-referential key, no nested
    ``${...}`` in the default) in docker-compose.prod.yml."""
    compose = yaml.safe_load(_COMPOSE_PROD.read_text())
    service = compose["services"].get(service_name)
    if service is None:
        return {}
    env = service.get("environment") or {}
    if isinstance(env, list):
        # Compose also allows `environment: ["KEY=value", ...]` — not what
        # this file uses today, but tolerate it so a future rewrite to that
        # form doesn't silently stop being scanned.
        env = dict(item.split("=", 1) for item in env)
    found: dict[str, str] = {}
    for key, value in env.items():
        if not isinstance(value, str):
            continue
        m = _FLAT_PASSTHROUGH.fullmatch(value)
        if m and m.group(1) == key:
            found[key] = m.group(2)
    return found


def _all_flat_passthroughs() -> dict[str, str]:
    combined: dict[str, str] = {}
    # `sandbox-runner` and `egress-proxy`
    # are the opt-in, profiled services.
    # `chat-runner` is the opt-in `chat-runners` profile.
    for service_name in ("backend", "worker", "sandbox-runner", "egress-proxy", "chat-runner"):
        combined.update(_flat_passthroughs(service_name))
    return combined


def test_compose_file_exists():
    assert _COMPOSE_PROD.is_file(), f"{_COMPOSE_PROD} not found"


def test_discovery_finds_the_known_flat_passthroughs():
    """Pins the discovery mechanism itself against the known set, so a
    change to the compose file's shape (e.g. switching `environment:` to
    list form) that broke `_flat_passthroughs` into silently returning an
    empty dict would be caught here, not just look like "nothing to test"."""
    discovered = set(_all_flat_passthroughs())
    known = set(_PROBES) | set(_EMPTY_IS_MEANINGFUL) | _GENERIC_HELPER_HANDLED | _SHELL_ONLY_VARS
    assert discovered, (
        "discovered no flat '${VAR:-default}' passthroughs at all -- parser is broken"
    )
    missing_from_registry = discovered - known
    assert not missing_from_registry, (
        f"docker-compose.prod.yml passes {sorted(missing_from_registry)} through as a flat "
        f"'${{VAR:-default}}' with no registered handling in this test's _PROBES / "
        f"_EMPTY_IS_MEANINGFUL / _GENERIC_HELPER_HANDLED / _SHELL_ONLY_VARS registries -- "
        f"account for it (a real probe, the opposite-assertion bucket, the generic-helper "
        f"bucket if its reader is a bare env_str/env_bool call, or shell-only) before "
        f"landing this change, or the empty-string crash can reappear "
        f"silently for this new/changed variable."
    )
    extra_in_registry = known - discovered
    assert not extra_in_registry, (
        f"{sorted(extra_in_registry)} are registered here but are no longer a flat "
        f"'${{VAR:-default}}' passthrough in docker-compose.prod.yml -- remove the stale "
        f"registry entry (its probe module import may now be dead)."
    )


@pytest.mark.parametrize("var_name", sorted(_PROBES))
def test_passthrough_with_empty_value_behaves_exactly_as_unset(var_name, monkeypatch):
    probe = _PROBES[var_name]
    companions = _COMPANIONS.get(var_name, ())

    monkeypatch.delenv(var_name, raising=False)
    for companion in companions:
        monkeypatch.delenv(companion, raising=False)
    baseline = probe()

    monkeypatch.setenv(var_name, "")
    empty_result = probe()

    assert empty_result == baseline, (
        f"{var_name}='' (what compose's ${{{var_name}:-...}} passthrough hands the container "
        f"when the var is unset in .env) must behave EXACTLY like {var_name} being truly "
        f"absent -- got {empty_result!r}, expected {baseline!r}. This is the bug "
        f"shape: a present-but-empty value must never diverge from (let alone crash instead "
        f"of matching) the absent-value default."
    )


@pytest.mark.parametrize("var_name", sorted(_EMPTY_IS_MEANINGFUL))
def test_passthrough_with_empty_value_is_meaningful_not_unset(var_name, monkeypatch):
    """The OPPOSITE assertion of the test above.
    `CORS_ALLOW_ORIGINS=''` (what every Docker deployment's
    `${CORS_ALLOW_ORIGINS:-}` passthrough delivers when the operator hasn't
    overridden it) must resolve to an EMPTY allow-list, never widen to
    DEFAULT_CORS_ALLOW_ORIGINS's three localhost origins the way "unset"
    does — see backend/main.py::_resolve_cors_origins's own docstring and
    .env.example's CORS_ALLOW_ORIGINS paragraph ("this is an active
    choice ... fully replaces, not merges with," the default)."""
    probe = _EMPTY_IS_MEANINGFUL[var_name]
    companions = _COMPANIONS.get(var_name, ())

    monkeypatch.delenv(var_name, raising=False)
    for companion in companions:
        monkeypatch.delenv(companion, raising=False)
    unset_result = probe()
    assert unset_result, (
        f"sanity check failed: {var_name} unset should resolve to a NON-empty default "
        f"(got {unset_result!r}) -- otherwise this test can't tell 'meaningful empty' apart "
        f"from 'happens to equal the default'"
    )

    monkeypatch.setenv(var_name, "")
    empty_result = probe()

    assert empty_result in ([], "", None), (
        f"{var_name}='' must resolve to an explicitly EMPTY value, not {empty_result!r}"
    )
    assert empty_result != unset_result, (
        f"{var_name}='' resolved to {empty_result!r}, the SAME as {var_name} being unset "
        f"({unset_result!r}) -- empty is supposed to be a MEANINGFUL, deliberately different "
        f"value here (every Docker deployment sends '' via "
        f"docker-compose.prod.yml's ${{{var_name}:-}} passthrough, so treating that as unset "
        f"silently widens the CORS allowlist on every existing production install)."
    )


def test_compose_setup_token_ttl_default_matches_python_default():
    """SETUP_TOKEN_TTL_HOURS now carries its REAL
    default in docker-compose.prod.yml too (`${SETUP_TOKEN_TTL_HOURS:-24}`),
    kept in sync with backend.constants.DEFAULT_SETUP_TOKEN_TTL_HOURS by
    this test -- an exact match, so bumping the Python default without
    updating compose (or vice versa) goes red rather than silently
    drifting."""
    discovered = _all_flat_passthroughs()
    assert ENV_SETUP_TOKEN_TTL_HOURS in discovered, (
        f"{ENV_SETUP_TOKEN_TTL_HOURS} is no longer a flat '${{VAR:-default}}' passthrough in "
        "docker-compose.prod.yml -- did the compose expression change shape?"
    )
    assert discovered[ENV_SETUP_TOKEN_TTL_HOURS] == str(DEFAULT_SETUP_TOKEN_TTL_HOURS), (
        f"docker-compose.prod.yml's SETUP_TOKEN_TTL_HOURS default "
        f"({discovered[ENV_SETUP_TOKEN_TTL_HOURS]!r}) is out of sync with "
        f"backend.constants.DEFAULT_SETUP_TOKEN_TTL_HOURS ({DEFAULT_SETUP_TOKEN_TTL_HOURS!r}) "
        "-- update whichever one is stale so both agree."
    )


def test_compose_exec_output_cap_default_matches_python_default():
    """The sandbox-runner service carries the cap's REAL
    default, kept in sync with backend.constants by this test."""
    discovered = _all_flat_passthroughs()
    assert discovered[ENV_ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES] == str(
        DEFAULT_ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES
    )


def test_only_the_sandbox_runner_mounts_the_docker_socket():
    """Topology decision 2026-10-12: the runner is the ONLY holder."""
    compose = yaml.safe_load(_COMPOSE_PROD.read_text())
    holders = [
        name
        for name, service in compose["services"].items()
        if any("docker.sock" in str(volume) for volume in service.get("volumes") or [])
    ]
    assert holders == ["sandbox-runner"]
    runner = compose["services"]["sandbox-runner"]
    assert runner["profiles"] == ["environments"], "opt-in: existing installs are unchanged"
    assert runner["networks"] == ["sandbox"], "only on the internal sandbox network"
    assert "ports" not in runner
    assert compose["networks"]["sandbox"]["internal"] is True
    assert "DATABASE_URL" not in (runner.get("environment") or {}), "the runner has no DB"


def test_the_sandbox_network_subnet_is_compose_only_and_small():
    """SANDBOX_NETWORK_SUBNET is read by
    Compose alone (no ENV_/DEFAULT_ pair in backend/constants.py, nothing in
    any `environment:` block), and its default is a concrete small subnet —
    an auto-assigned /16 from Docker's pool can shadow a remote network."""
    import ipaddress

    import backend.constants as constants

    compose = yaml.safe_load(_COMPOSE_PROD.read_text())
    (entry,) = compose["networks"]["sandbox"]["ipam"]["config"]
    m = _FLAT_PASSTHROUGH.fullmatch(entry["subnet"])
    assert m and m.group(1) == "SANDBOX_NETWORK_SUBNET", entry["subnet"]
    network = ipaddress.ip_network(m.group(2))
    assert network.prefixlen >= 24 and network.is_private
    assert "SANDBOX_NETWORK_SUBNET" not in vars(constants).values()
    assert "SANDBOX_NETWORK_SUBNET" not in _all_flat_passthroughs()


def test_compose_chat_runner_defaults_match_python_defaults():
    """The numeric chat-runner settings carry their REAL
    defaults in compose (backend and chat-runner services), in sync with
    backend.constants."""
    for service in ("backend", "chat-runner"):
        found = _flat_passthroughs(service)
        assert found[ENV_CHAT_RUNNER_CONCURRENCY] == str(DEFAULT_CHAT_RUNNER_CONCURRENCY)
        assert float(found[ENV_CHAT_RUNNER_POLL_SECONDS]) == DEFAULT_CHAT_RUNNER_POLL_SECONDS
    assert float(_flat_passthroughs("backend")[ENV_CHAT_QUEUE_STALL_SECONDS]) == (
        DEFAULT_CHAT_QUEUE_STALL_SECONDS
    )


def test_the_chat_runner_service_is_opt_in_scalable_and_needs_the_same_secrets():
    """`docker compose up -d` never starts a chat runner
    service (the backend's in-process one is there), `--scale` works (no fixed
    container name, no published port), and it carries what a turn needs."""
    compose = yaml.safe_load(_COMPOSE_PROD.read_text())
    runner = compose["services"]["chat-runner"]
    env = runner["environment"]
    assert runner["profiles"] == ["chat-runners"]
    assert "container_name" not in runner and "ports" not in runner and "expose" not in runner
    assert env["PROCESS_ROLE"] == "worker" and env["WORKER_ROLES"] == "chat"
    assert runner["command"] == ["python", "-m", "backend.worker"]
    # The same keys as the backend (it decrypts the users' messages and credentials), required.
    for key in ("PGCRYPTO_KEY", "MESSAGE_ENCRYPTION_KEY"):
        assert env[key] == compose["services"]["backend"]["environment"][key]
    assert "BUS_DATABASE_URL" in env and "DATABASE_URL" in env
    # The attachment blob mount, at the backend's container path; and the sandbox network.
    assert any(str(v).endswith(":/data/blobs") for v in runner["volumes"])
    assert "sandbox" in runner["networks"]
    # The shipped default stays unchanged: the backend service is `all` (no PROCESS_ROLE).
    assert "PROCESS_ROLE" not in compose["services"]["backend"]["environment"]
    assert "chat-runner" not in (compose["services"]["backend"].get("depends_on") or {})


def test_the_chat_runner_service_resolves_to_a_worker_with_the_chat_role():
    roles = resolve_process_roles("worker", "chat")
    assert roles.runs_chat_runner and not roles.runs_http


def test_the_chat_runner_replica_count_is_persisted_in_env_not_a_scale_flag():
    """`--scale` is forgotten by the next `up -d`; the replica
    count lives in .env (CHAT_RUNNER_REPLICAS), compose-only like the subnets."""
    import backend.constants as constants

    compose = yaml.safe_load(_COMPOSE_PROD.read_text())
    m = _FLAT_PASSTHROUGH.fullmatch(compose["services"]["chat-runner"]["deploy"]["replicas"])
    assert m and m.group(1) == "CHAT_RUNNER_REPLICAS" and m.group(2) == "1"
    assert "CHAT_RUNNER_REPLICAS" not in vars(constants).values()


def test_every_container_and_the_upgrade_gate_use_the_liveness_probe_not_the_runner_check():
    """The container healthcheck and collhive.sh update judge the
    process (database + bus); the chat_runner check is informational."""
    probe = "api/health?probe=liveness"
    compose = yaml.safe_load(_COMPOSE_PROD.read_text())
    assert probe in " ".join(compose["services"]["backend"]["healthcheck"]["test"])
    assert probe in (_REPO_ROOT / "backend/Dockerfile").read_text()
    assert probe in (_REPO_ROOT / "collhive.sh").read_text()
    assert probe in (_REPO_ROOT / ".github/workflows/ci.yml").read_text()
