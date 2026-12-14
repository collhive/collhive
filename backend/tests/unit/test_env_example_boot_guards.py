"""`.env.example` must name every env var backend/main.py's startup boot
guards can require, and `docker-compose.prod.yml` must keep deriving the
defaults introduced for `DATABASE_URL`/`PUBLIC_URL` (the chat-origin var
is corrected back to a plain empty default — see below). The chat-origin var is
`WEB_ALLOWED_ORIGIN`.

`.env.example` is the production Docker Compose deployment's environment
template — the operator-facing contract for what to fill in before
`docker compose -f docker-compose.prod.yml up`. Four of backend/main.py's
own startup guards (`_check_web_session_key`, `_check_message_encryption_key`,
`_check_pgcrypto_key`, `_check_dev_bypass_safety`) raise `RuntimeError`
directly on a bad value; a fifth (`backend.services.tenant_config.
check_public_url_safety`, called from `backend/main.py`'s lifespan) raises
if `tenant_config.public_url` — seeded from the `PUBLIC_URL` env var on
first boot — is missing or non-https in production. This test does not
care whether a variable is *required* (an uncommented, must-fill value) or
merely a *documented override* (`DATABASE_URL`/`PUBLIC_URL` moved
to the latter, commented out, since docker-compose.prod.yml now derives
sensible defaults for them from POSTGRES_USER/PASSWORD/DB and DOMAIN
respectively) — either way, the variable name must appear in the file, or
an operator who needs to override it has nothing to uncomment and no clue
the knob exists.

`WEB_ALLOWED_ORIGIN`
is commented out in `.env.example` too, but is DELIBERATELY NOT derived: it stays a plain empty
default
in docker-compose.prod.yml (`${WEB_ALLOWED_ORIGIN:-}`), not
`https://${DOMAIN}`, because `get_frontend_url()`'s own fallback chain
already reaches `PUBLIC_URL`, and deriving it independently would (a) be
redundant and (b) seed `tenant_config.frontend_url` on first boot even for
an operator who never touched it, which is stickier than intended and
would also silently defeat the plain-HTTP "Internal / no public DNS"
recipe (DEPLOYMENT.md), which needs `PUBLIC_URL` overridden to `http://`
without a second, independently-derived `https://` value fighting it.

Deliberately narrow: the presence/commented-override checks here only
assert *presence* of the variable name (active assignment or commented-out
`# VAR=...` override), not its value, its comment, or its position in the
file — those are covered by review, not by this test. The compose-defaults
check below is intentionally an exact substring match, not a semantic
parse: it exists to turn deleting or hand-editing the derived-default
expression into a red test, not to validate compose interpolation.
"""

from __future__ import annotations

import re
from pathlib import Path

from backend.constants import (
    ENV_DEV_AUTH_BYPASS,
    ENV_MESSAGE_ENCRYPTION_KEY,
    ENV_PGCRYPTO_KEY,
    ENV_PUBLIC_URL,
    ENV_WEB_SESSION_SIGNING_KEY,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_ENV_EXAMPLE = _REPO_ROOT / ".env.example"
_COMPOSE_PROD = _REPO_ROOT / "docker-compose.prod.yml"

# One env var per backend/main.py boot guard (see module docstring). Pulled
# from backend.constants directly, not hardcoded, so this test can't drift
# from the actual env var names the backend reads.
_BOOT_GUARD_VARS = {
    ENV_WEB_SESSION_SIGNING_KEY,
    ENV_MESSAGE_ENCRYPTION_KEY,
    ENV_PGCRYPTO_KEY,
    ENV_DEV_AUTH_BYPASS,
    ENV_PUBLIC_URL,
    # Refused at boot (backend, worker, runner) when a runner is
    # configured and ENVIRONMENT is not development.
    "SANDBOX_RUNNER_TOKEN",
}

# Matches an active assignment (`VAR=...`) or a commented-out override
# (`# VAR=...`) at the start of a line — not an incidental mention of the
# name inside prose (e.g. "...backend/main.py's PUBLIC_URL check...").
_VAR_LINE = re.compile(r"^#?\s*([A-Z][A-Z0-9_]*)=")


def _declared_vars(text: str) -> set[str]:
    names: set[str] = set()
    for line in text.splitlines():
        m = _VAR_LINE.match(line)
        if m:
            names.add(m.group(1))
    return names


def test_env_example_exists():
    assert _ENV_EXAMPLE.is_file(), f"{_ENV_EXAMPLE} not found"


def test_every_boot_guard_var_is_declared_in_env_example():
    declared = _declared_vars(_ENV_EXAMPLE.read_text())
    missing = _BOOT_GUARD_VARS - declared
    assert not missing, (
        f".env.example is missing {sorted(missing)} — every var a backend/main.py "
        "boot guard can require must appear in the template, either as an active "
        "assignment or a commented-out override with a derived default."
    )


def test_database_url_and_public_url_are_commented_overrides_in_env_example():
    """DATABASE_URL/PUBLIC_URL have derived defaults in
    docker-compose.prod.yml (from POSTGRES_USER/PASSWORD/DB and DOMAIN
    respectively), so .env.example presents them as commented-out
    overrides, not values the operator must fill in. Guard against a
    future edit silently uncommenting one back to a hardcoded placeholder,
    which would defeat the derived default for every fresh deployment that
    just copies the template."""
    lines = _ENV_EXAMPLE.read_text().splitlines()
    active_assignment = re.compile(r"^([A-Z][A-Z0-9_]*)=")
    commented_override = re.compile(r"^#\s*([A-Z][A-Z0-9_]*)=")

    for var in ("DATABASE_URL", "PUBLIC_URL"):
        active = [ln for ln in lines if (m := active_assignment.match(ln)) and m.group(1) == var]
        commented = [
            ln for ln in lines if (m := commented_override.match(ln)) and m.group(1) == var
        ]
        assert not active, (
            f"{var} must be a commented-out override, not an active assignment: {active}"
        )
        assert commented, f"{var} must appear as a commented-out override (# {var}=...)"


def test_web_allowed_origin_is_a_commented_override_with_no_derived_default():
    """Unlike DATABASE_URL/PUBLIC_URL
    above, WEB_ALLOWED_ORIGIN must NOT derive from DOMAIN in
    docker-compose.prod.yml — it feeds tenant_config.frontend_url, which
    outranks public_url for post-login/post-logout redirects, and a DOMAIN-
    derived default would silently break the plain-HTTP "Internal / no
    public DNS" recipe. It stays a commented-out override, empty by
    default, in both the compose file and this template — only set it when
    the chat origin differs from PUBLIC_URL."""
    lines = _ENV_EXAMPLE.read_text().splitlines()
    active_assignment = re.compile(r"^([A-Z][A-Z0-9_]*)=")
    commented_override = re.compile(r"^#\s*([A-Z][A-Z0-9_]*)=")

    for var in ("WEB_ALLOWED_ORIGIN",):
        active = [ln for ln in lines if (m := active_assignment.match(ln)) and m.group(1) == var]
        commented = [
            ln for ln in lines if (m := commented_override.match(ln)) and m.group(1) == var
        ]
        assert not active, (
            f"{var} must be a commented-out override, not an active assignment: {active}"
        )
        assert commented, f"{var} must appear as a commented-out override (# {var}=...)"


def test_compose_carries_derived_defaults_for_database_url_and_public_url():
    """Docker-compose.prod.yml must keep deriving
    DATABASE_URL from POSTGRES_USER/PASSWORD/DB, and PUBLIC_URL from DOMAIN
    with DOMAIN itself still guarded (an unset/blank DOMAIN must abort the
    boot rather than silently produce a bare "https://") — exact substring
    match, so deleting or hand-editing either expression back to a
    `:?`-required var (or dropping the nested DOMAIN guard) goes red."""
    text = _COMPOSE_PROD.read_text()

    assert (
        "DATABASE_URL: ${DATABASE_URL:-postgresql+asyncpg://"
        "${POSTGRES_USER:-collhive}:${POSTGRES_PASSWORD}@postgres:5432/${POSTGRES_DB:-collhive}}"
        in text
    ), "docker-compose.prod.yml must derive DATABASE_URL from POSTGRES_USER/PASSWORD/DB"

    assert "PUBLIC_URL: ${PUBLIC_URL:-https://${DOMAIN:?Set DOMAIN in .env}}" in text, (
        "docker-compose.prod.yml must derive PUBLIC_URL from DOMAIN, with DOMAIN itself "
        "guarded so an unset/blank DOMAIN cannot boot a bare https:// PUBLIC_URL"
    )


def test_web_allowed_origin_compose_default_is_not_derived_from_domain():
    """The chat-origin var must not derive from DOMAIN — get_frontend_url()'s own
    fallback already reaches PUBLIC_URL, and a DOMAIN-derived default here
    would seed tenant_config.frontend_url stickily on every fresh boot and
    break the plain-HTTP "Internal / no public DNS" recipe in
    DEPLOYMENT.md.

    docker-compose.prod.yml passes the env var through to the container
    UNRESOLVED (``${WEB_ALLOWED_ORIGIN:-}``), a plain empty default."""
    text = _COMPOSE_PROD.read_text()
    assert "WEB_ALLOWED_ORIGIN: ${WEB_ALLOWED_ORIGIN:-}" in text
    assert "WEB_ALLOWED_ORIGIN: ${WEB_ALLOWED_ORIGIN:-https://" not in text


def test_every_sandbox_runner_variable_is_documented_in_both_templates():
    """Each new variable appears (commented,
    with its default) in .env.example; the ones `make dev` uses in
    backend/.env.dev.example too."""
    compose_side = {
        "SANDBOX_RUNNER_URL",
        "SANDBOX_RUNNER_TOKEN",
        "SANDBOX_RUNNER_BIND",
        "SANDBOX_RUNNER_TLS_CERT",
        "SANDBOX_RUNNER_TLS_KEY",
        "SANDBOX_RUNNER_TLS_CA",
        "ENVIRONMENT_RUNTIME",
        "ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES",
        "DOCKER_GID",
        "SANDBOX_NETWORK_SUBNET",
    }
    dev_side = {
        "ENVIRONMENTS_ENABLED",
        "SANDBOX_RUNNER_BIND",
        "SANDBOX_RUNNER_TOKEN",
        "SANDBOX_RUNNER_URL",
        "SANDBOX_RUNNER_TLS_CA",
        "ENVIRONMENT_RUNTIME",
        "ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES",
    }
    dev_example = _REPO_ROOT / "backend" / ".env.dev.example"
    assert compose_side <= _declared_vars(_ENV_EXAMPLE.read_text())
    assert dev_side <= _declared_vars(dev_example.read_text())
