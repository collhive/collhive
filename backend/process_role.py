"""Process-role parsing and validation.

One image, four modes, four loop-groups (`housekeeping`, `scheduler`,
`orchestrator` and `chat` -
a chat runner that claims queued chat turns; "roles" in `WORKER_ROLES`'s own
vocabulary — see the module-level docstring on `backend/constants.py`'s
`ENV_PROCESS_ROLE`/`ENV_WORKER_ROLES` for the full design):

- `all` (default) — HTTP + every background loop, today's behaviour.
- `web` — HTTP only, zero background loops, and no chat turns (it only
  enqueues a prompt and relays frames).
- `worker` — background loops only (per `WORKER_ROLES`), no HTTP server.
- `sandbox-runner` — the sandbox runner's API only (`python -m backend.sandbox_runner`): the only
holder of the Docker socket,
  no database, no public HTTP, no background loops of the web backend.
- `egress-proxy` — the egress proxy of internet-enabled sandboxes only
  (egress; `python -m backend.egress_proxy`): no
  database, no Docker, no HTTP API, no loops.

This module does no I/O and imports no `sqlalchemy`/`backend.db.*` — it is a
pure env-var parser, deliberately kept dependency-free so both
`backend/main.py` (the FastAPI app / `all`+`web` entrypoint) and
`backend/worker.py` (the dedicated worker entrypoint) can import it with no
risk of pulling in the other's concerns. `resolve_process_roles()` is the
single parse/validate chokepoint — call it once at process startup and
refuse to start (one clear message, no traceback) on anything it rejects,
mirroring `backend/db/startup_probe.py`'s own "one clear line, hard exit"
posture for a misconfigured process.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from backend.constants import (
    DEFAULT_PROCESS_ROLE,
    DEFAULT_WORKER_ROLES,
    ENV_PROCESS_ROLE,
    ENV_WORKER_ROLES,
)

VALID_PROCESS_ROLES: frozenset[str] = frozenset(
    {"all", "web", "worker", "sandbox-runner", "egress-proxy"}
)
# The roles that are a single dedicated service with its own entrypoint and
# none of the loop groups.
_SERVICE_ROLES: frozenset[str] = frozenset({"sandbox-runner", "egress-proxy"})
VALID_WORKER_ROLES: frozenset[str] = frozenset(
    {"housekeeping", "scheduler", "orchestrator", "chat"}
)


class ProcessRoleConfigError(RuntimeError):
    """Raised when `PROCESS_ROLE`/`WORKER_ROLES` is not a recognized value.

    The caller (`backend/main.py`'s lifespan, `backend/worker.py`'s entry
    point) catches this and refuses to start with one clear line — see each
    entrypoint's own startup sequence.
    """


@dataclass(frozen=True)
class ProcessRoles:
    """The resolved, validated process configuration for this run.

    `worker_roles` is always the FULL parsed set from `WORKER_ROLES` — even
    in `all`/`web` mode, where it is simply unused by the three `runs_*`
    properties below (per the module docstring: `WORKER_ROLES` is read only
    in `worker` mode). Kept on the dataclass anyway rather than discarded,
    so a caller that genuinely wants to know what was configured (tests,
    logging) doesn't need to re-read the env var itself.
    """

    process_role: str
    worker_roles: frozenset[str]

    @property
    def runs_http(self) -> bool:
        """True if this process should bind a port and serve the PUBLIC API
        (`uvicorn backend.main:app`). The sandbox runner binds its own
        port, which this does not cover — see `runs_sandbox_runner`."""
        return self.process_role in ("all", "web")

    @property
    def runs_housekeeping(self) -> bool:
        """True if this process should run the housekeeping loop group.

        (manifest refresher + oauth-consent reaper + conversation reaper +
        native-auth-codes reaper + automation-run reaper — see
        `backend/main.py`'s `_run_housekeeping_group`.) Leader-locked
        regardless of role — see `backend/services/housekeeping_leader.py`.
        """
        if self.process_role == "web" or self.process_role in _SERVICE_ROLES:
            return False
        if self.process_role == "all":
            return True
        return "housekeeping" in self.worker_roles

    @property
    def runs_scheduler(self) -> bool:
        """True if this process should run the automation scheduler loop."""
        if self.process_role == "web" or self.process_role in _SERVICE_ROLES:
            return False
        if self.process_role == "all":
            return True
        return "scheduler" in self.worker_roles

    @property
    def runs_orchestrator(self) -> bool:
        """True if this process should run the orchestrator loop: environment image builds and test
        runs, claimed from
        Postgres (`FOR UPDATE SKIP LOCKED`, so safe on N instances) and driven
        through the sandbox runner (`backend/orchestrator.py`). `all` runs
        it in-process; a `worker` only when `WORKER_ROLES` names it — it is
        not in the default, so an install without environments runs none."""
        if self.process_role == "web" or self.process_role in _SERVICE_ROLES:
            return False
        if self.process_role == "all":
            return True
        return "orchestrator" in self.worker_roles

    @property
    def runs_chat_runner(self) -> bool:
        """True if this process should run a chat runner:
        the loop that claims queued chat turns from Postgres and runs them.
        `all` runs one in-process, through the same code path as a dedicated
        worker; `web` never does (it only enqueues and relays frames); a
        `worker` only when `WORKER_ROLES` names `chat` - not in the default,
        so a split deployment with no chat worker leaves every prompt waiting
        (health and the dashboard say so)."""
        if self.process_role == "web" or self.process_role in _SERVICE_ROLES:
            return False
        if self.process_role == "all":
            return True
        return "chat" in self.worker_roles

    @property
    def runs_sandbox_runner(self) -> bool:
        """True for the dedicated sandbox runner process.

        `all` mode can ALSO run the runner in-process for development, but
        only when `ENVIRONMENTS_ENABLED=true` (never in production) — a
        runtime decision, not a role, made in `backend/sandbox_runner/`.
        """
        return self.process_role == "sandbox-runner"

    @property
    def runs_egress_proxy(self) -> bool:
        """True for the dedicated egress proxy process: `python -m backend.egress_proxy`, nothing
        else."""
        return self.process_role == "egress-proxy"

    @property
    def dedicated_entrypoint(self) -> str | None:
        """The entrypoint of a single-service role, or None for the
        web/worker roles (each process names it when started the wrong way)."""
        return {
            "sandbox-runner": "python -m backend.sandbox_runner",
            "egress-proxy": "python -m backend.egress_proxy",
        }.get(self.process_role)


def resolve_process_roles(
    process_role_raw: str | None = None,
    worker_roles_raw: str | None = None,
) -> ProcessRoles:
    """Parse and validate `PROCESS_ROLE`/`WORKER_ROLES` from the environment.

    Reads `os.environ` directly when either argument is left `None` (the
    real call site's shape); the two parameters exist so tests and callers
    that have already read the env (or want to check a hypothetical value)
    don't need to monkeypatch `os.environ`.

    Raises `ProcessRoleConfigError` with one clear, actionable message
    (never a bare `ValueError`/`KeyError`) for:
      - an unrecognized `PROCESS_ROLE` value;
      - a `WORKER_ROLES` entry outside `{"housekeeping", "scheduler",
        "orchestrator", "chat"}`;
      - `PROCESS_ROLE=worker` with `WORKER_ROLES` resolving to no roles at
        all (a worker process configured to do nothing is almost certainly
        a typo, not an intentional no-op process — fail loudly rather than
        silently running as an idle process that serves no HTTP and no
        loops).
    """
    # Deliberately NOT routed through env_str — unlike a
    # plain default fallback, PROCESS_ROLE is a validated closed-set enum,
    # and an explicit empty string is validated (and rejected, below) as an
    # invalid value with a clear, actionable message naming every valid
    # option, not silently swapped for DEFAULT_PROCESS_ROLE. That is already
    # exactly the "one clear message, no traceback" behaviour env_str exists
    # to produce for the OTHER env vars in this file — there is no crash
    # here to fix, and treating "" as unset would silently mask a typo'd
    # empty value that should be pointed back at the operator instead.
    # Allowlisted in backend/tests/unit/test_no_bare_env_reads.py.
    if process_role_raw is None:
        process_role_raw = os.environ.get(ENV_PROCESS_ROLE, DEFAULT_PROCESS_ROLE)
    process_role = process_role_raw.strip().lower()
    if process_role not in VALID_PROCESS_ROLES:
        raise ProcessRoleConfigError(
            f"{ENV_PROCESS_ROLE}={process_role_raw!r} is not valid — must be one of "
            f"{sorted(VALID_PROCESS_ROLES)} (unset defaults to {DEFAULT_PROCESS_ROLE!r})."
        )

    # Same deliberate exception as PROCESS_ROLE above — an explicit empty
    # WORKER_ROLES already resolves to an empty role set here (never a
    # crash: `"".split(",")` filtered by `if entry.strip()` is `frozenset()`)
    # and is caught by the "worker with no roles" check below when it
    # matters (PROCESS_ROLE=worker), with a clear, actionable message —
    # not silently swapped for DEFAULT_WORKER_ROLES.
    # Allowlisted in backend/tests/unit/test_no_bare_env_reads.py.
    if worker_roles_raw is None:
        worker_roles_raw = os.environ.get(ENV_WORKER_ROLES, DEFAULT_WORKER_ROLES)
    worker_roles = frozenset(
        entry.strip().lower() for entry in worker_roles_raw.split(",") if entry.strip()
    )
    unknown = worker_roles - VALID_WORKER_ROLES
    if unknown:
        raise ProcessRoleConfigError(
            f"{ENV_WORKER_ROLES}={worker_roles_raw!r} names unknown role(s) "
            f"{sorted(unknown)} — must be a comma-separated list drawn from "
            f"{sorted(VALID_WORKER_ROLES)}."
        )
    if process_role == "worker" and not worker_roles:
        raise ProcessRoleConfigError(
            f"{ENV_WORKER_ROLES}={worker_roles_raw!r} resolves to no roles, but "
            f"{ENV_PROCESS_ROLE}=worker — a worker process must run at least one of "
            f"{sorted(VALID_WORKER_ROLES)}. Unset {ENV_WORKER_ROLES} to run both "
            f"(the default), or set it explicitly."
        )

    return ProcessRoles(process_role=process_role, worker_roles=worker_roles)
