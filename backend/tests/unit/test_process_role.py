"""`backend/process_role.py` — parsing/validation of PROCESS_ROLE/WORKER_ROLES.

Pure unit tests — `resolve_process_roles` does no I/O, so every case here
passes the raw strings directly rather than monkeypatching `os.environ`.
"""

from __future__ import annotations

import pytest

from backend.constants import DEFAULT_WORKER_ROLES
from backend.process_role import ProcessRoleConfigError, resolve_process_roles

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------


def test_default_is_all_mode_with_no_args():
    roles = resolve_process_roles(None, None)
    assert roles.process_role == "all"
    assert roles.runs_http is True
    assert roles.runs_housekeeping is True
    assert roles.runs_scheduler is True


def test_all_mode_runs_both_groups_regardless_of_worker_roles():
    """WORKER_ROLES is read ONLY in `worker` mode — `all` starts both loop
    groups even if WORKER_ROLES names only one of them (or garbage,
    provided it's still a valid comma-list of the two known roles)."""
    roles = resolve_process_roles("all", "housekeeping")
    assert roles.runs_housekeeping is True
    assert roles.runs_scheduler is True


# ---------------------------------------------------------------------------
# `web` mode
# ---------------------------------------------------------------------------


def test_web_mode_runs_no_loops():
    roles = resolve_process_roles("web", None)
    assert roles.process_role == "web"
    assert roles.runs_http is True
    assert roles.runs_housekeeping is False
    assert roles.runs_scheduler is False


def test_web_mode_ignores_worker_roles():
    roles = resolve_process_roles("web", "scheduler")
    assert roles.runs_housekeeping is False
    assert roles.runs_scheduler is False


# ---------------------------------------------------------------------------
# `worker` mode
# ---------------------------------------------------------------------------


def test_worker_mode_default_worker_roles_runs_both():
    roles = resolve_process_roles("worker", None)
    assert roles.process_role == "worker"
    assert roles.runs_http is False
    assert roles.runs_housekeeping is True
    assert roles.runs_scheduler is True


def test_worker_mode_housekeeping_only():
    roles = resolve_process_roles("worker", "housekeeping")
    assert roles.runs_housekeeping is True
    assert roles.runs_scheduler is False


def test_worker_mode_scheduler_only():
    roles = resolve_process_roles("worker", "scheduler")
    assert roles.runs_housekeeping is False
    assert roles.runs_scheduler is True


def test_worker_mode_worker_roles_whitespace_and_case_insensitive():
    roles = resolve_process_roles(" WORKER ", " Scheduler , HOUSEKEEPING ")
    assert roles.process_role == "worker"
    assert roles.runs_housekeeping is True
    assert roles.runs_scheduler is True


def test_worker_mode_empty_worker_roles_refuses_to_start():
    """An empty WORKER_ROLES with PROCESS_ROLE=worker is almost certainly a
    typo, not an intentional no-op worker — refuse loudly."""
    with pytest.raises(ProcessRoleConfigError, match="no roles"):
        resolve_process_roles("worker", "")


def test_worker_mode_only_commas_refuses_to_start():
    with pytest.raises(ProcessRoleConfigError, match="no roles"):
        resolve_process_roles("worker", " , , ")


# ---------------------------------------------------------------------------
# Invalid values — refuse to start with ONE clear message
# ---------------------------------------------------------------------------


def test_invalid_process_role_raises_clear_error():
    with pytest.raises(ProcessRoleConfigError) as exc_info:
        resolve_process_roles("bogus", None)
    message = str(exc_info.value)
    assert "PROCESS_ROLE" in message
    assert "bogus" in message
    assert "all" in message and "web" in message and "worker" in message


def test_invalid_worker_roles_entry_raises_clear_error():
    with pytest.raises(ProcessRoleConfigError) as exc_info:
        resolve_process_roles("worker", "housekeeping,typo_role")
    message = str(exc_info.value)
    assert "WORKER_ROLES" in message
    assert "typo_role" in message


def test_env_reads_default_process_role_env_var(monkeypatch):
    """With no explicit args, the real call site reads os.environ."""
    monkeypatch.delenv("PROCESS_ROLE", raising=False)
    monkeypatch.delenv("WORKER_ROLES", raising=False)
    roles = resolve_process_roles()
    assert roles.process_role == "all"


def test_env_reads_explicit_process_role_env_var(monkeypatch):
    monkeypatch.setenv("PROCESS_ROLE", "web")
    roles = resolve_process_roles()
    assert roles.process_role == "web"
    assert roles.runs_housekeeping is False


# ---------------------------------------------------------------------------
# `sandbox runner` mode
# ---------------------------------------------------------------------------


def test_sandbox_runner_mode_runs_only_the_runner():
    roles = resolve_process_roles("sandbox-runner", None)
    assert roles.process_role == "sandbox-runner"
    assert roles.runs_sandbox_runner is True
    assert roles.runs_http is False
    assert roles.runs_housekeeping is False
    assert roles.runs_scheduler is False


def test_sandbox_runner_mode_ignores_worker_roles():
    roles = resolve_process_roles(" Sandbox-Runner ", "housekeeping,scheduler")
    assert roles.runs_sandbox_runner is True
    assert roles.runs_housekeeping is False
    assert roles.runs_scheduler is False


@pytest.mark.parametrize("role", ["all", "web", "worker"])
def test_no_other_role_is_the_sandbox_runner(role):
    """`all` may run an in-process sandbox runner, but that is a runtime
    decision (ENVIRONMENTS_ENABLED + Docker), never the role itself."""
    assert resolve_process_roles(role, None).runs_sandbox_runner is False


def test_invalid_process_role_message_names_sandbox_runner():
    with pytest.raises(ProcessRoleConfigError, match="sandbox-runner"):
        resolve_process_roles("sandbox-runer", None)


# --- the orchestrator loop group -----------------------


def test_orchestrator_runs_in_all_mode():
    roles = resolve_process_roles("all", "housekeeping")
    assert roles.runs_orchestrator is True


@pytest.mark.parametrize("role", ["web", "sandbox-runner"])
def test_orchestrator_never_runs_in_web_or_runner_mode(role):
    assert resolve_process_roles(role, "orchestrator").runs_orchestrator is False


def test_worker_runs_the_orchestrator_only_when_named():
    assert resolve_process_roles("worker", "orchestrator").runs_orchestrator is True
    assert resolve_process_roles("worker", " Orchestrator , scheduler").runs_orchestrator is True
    # Not in the default: an install without environments runs no orchestrator.
    assert resolve_process_roles("worker", DEFAULT_WORKER_ROLES).runs_orchestrator is False
    assert resolve_process_roles("worker", "housekeeping,scheduler").runs_orchestrator is False


def test_worker_with_only_the_orchestrator_runs_no_other_group():
    roles = resolve_process_roles("worker", "orchestrator")
    assert (roles.runs_housekeeping, roles.runs_scheduler) == (False, False)


# --- the egress proxy (egress) -----------------------------


def test_egress_proxy_mode_runs_only_the_proxy():
    roles = resolve_process_roles(" Egress-Proxy ", "housekeeping,scheduler,orchestrator")
    assert roles.process_role == "egress-proxy"
    assert roles.runs_egress_proxy is True
    assert roles.dedicated_entrypoint == "python -m backend.egress_proxy"
    assert (
        roles.runs_http,
        roles.runs_housekeeping,
        roles.runs_scheduler,
        roles.runs_orchestrator,
        roles.runs_sandbox_runner,
    ) == (False, False, False, False, False)


@pytest.mark.parametrize("role", ["all", "web", "worker", "sandbox-runner"])
def test_no_other_role_is_the_egress_proxy(role):
    assert resolve_process_roles(role, None).runs_egress_proxy is False


@pytest.mark.parametrize("role", ["all", "web", "worker"])
def test_only_the_service_roles_have_a_dedicated_entrypoint(role):
    assert resolve_process_roles(role, None).dedicated_entrypoint is None


def test_invalid_process_role_message_names_the_egress_proxy():
    with pytest.raises(ProcessRoleConfigError, match="egress-proxy"):
        resolve_process_roles("egress", None)


# --- the chat runner ---------------------------------------


def test_chat_is_a_valid_worker_role_but_not_in_the_default():
    assert resolve_process_roles("worker", "chat").worker_roles == frozenset({"chat"})
    # An install that sets nothing keeps today's loops and starts no chat worker.
    assert "chat" not in DEFAULT_WORKER_ROLES.split(",")
    assert resolve_process_roles("worker", DEFAULT_WORKER_ROLES).runs_chat_runner is False


def test_all_mode_runs_an_in_process_chat_runner():
    # Whatever WORKER_ROLES says: the single-container install keeps working.
    assert resolve_process_roles("all", "housekeeping").runs_chat_runner is True
    assert resolve_process_roles(None, None).runs_chat_runner is True


@pytest.mark.parametrize("role", ["web", "sandbox-runner", "egress-proxy"])
def test_web_and_the_service_roles_run_no_turns(role):
    # `web` only enqueues prompts and relays frames, even with `chat` named.
    assert resolve_process_roles(role, "chat").runs_chat_runner is False


def test_worker_runs_the_chat_runner_only_when_named():
    assert resolve_process_roles("worker", " Chat , scheduler").runs_chat_runner is True
    assert resolve_process_roles("worker", "housekeeping,scheduler").runs_chat_runner is False


def test_worker_with_only_chat_runs_no_other_group():
    roles = resolve_process_roles("worker", "chat")
    assert (roles.runs_housekeeping, roles.runs_scheduler, roles.runs_orchestrator) == (
        False,
        False,
        False,
    )
    assert roles.runs_chat_runner is True


def test_the_unknown_role_message_lists_chat():
    with pytest.raises(ProcessRoleConfigError, match="chat"):
        resolve_process_roles("worker", "chatt")


# --- the chat worker's DB pool -----------------------------------------


def _pool_size(monkeypatch, role, worker_roles, **env):
    from backend.db import session as db_session

    monkeypatch.setenv("PROCESS_ROLE", role)
    monkeypatch.setenv("WORKER_ROLES", worker_roles)
    monkeypatch.delenv("DB_POOL_SIZE", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return db_session._resolve_pool_size()


def test_a_chat_worker_pool_follows_the_slot_cap_at_one_connection_per_four_slots(monkeypatch):
    from backend.constants import CHAT_RUNNER_CONCURRENCY, POOL_HEADROOM

    expected = POOL_HEADROOM + -(-CHAT_RUNNER_CONCURRENCY // 2)
    assert _pool_size(monkeypatch, "worker", "chat") == expected
    # Small: 32 slots do not need 32 connections (a turn holds no connection while it waits).
    assert expected < CHAT_RUNNER_CONCURRENCY


def test_the_chat_pool_adds_to_the_other_loop_groups_and_db_pool_size_still_wins(monkeypatch):
    chat_only = _pool_size(monkeypatch, "worker", "chat")
    with_scheduler = _pool_size(monkeypatch, "worker", "chat,scheduler")
    assert with_scheduler > chat_only
    assert _pool_size(monkeypatch, "worker", "chat", DB_POOL_SIZE="3") == 3


def test_the_default_install_pool_is_unchanged(monkeypatch):
    from backend.constants import POOL_HEADROOM, RUN_CONCURRENCY_LIMIT

    # `all` and `web` keep today's pool; only a chat worker is sized from the cap.
    assert _pool_size(monkeypatch, "all", "chat") == RUN_CONCURRENCY_LIMIT + POOL_HEADROOM
    assert _pool_size(monkeypatch, "web", "chat") == RUN_CONCURRENCY_LIMIT + POOL_HEADROOM


# --- the new settings are validated (an ENV_/DEFAULT_ pair each) ------------------------


@pytest.mark.parametrize(
    ("name", "parse"),
    [
        ("CHAT_RUNNER_POLL_SECONDS", "_parse_chat_runner_poll_seconds"),
        ("CHAT_QUEUE_STALL_SECONDS", "_parse_chat_queue_stall_seconds"),
    ],
)
@pytest.mark.parametrize("raw", ["0", "-1", "abc"])
def test_a_bad_poll_or_stall_value_refuses_naming_the_variable(monkeypatch, name, parse, raw):
    import backend.constants as constants

    monkeypatch.setenv(name, raw)
    with pytest.raises(ValueError, match=name):
        getattr(constants, parse)()


@pytest.mark.parametrize(
    ("name", "parse"),
    [
        ("CHAT_RUNNER_POLL_SECONDS", "_parse_chat_runner_poll_seconds"),
        ("CHAT_QUEUE_STALL_SECONDS", "_parse_chat_queue_stall_seconds"),
    ],
)
def test_an_empty_poll_or_stall_value_means_unset(monkeypatch, name, parse):
    import backend.constants as constants

    monkeypatch.setenv(name, "")
    assert getattr(constants, parse)() > 0


def test_the_poll_and_stall_defaults():
    from backend.constants import CHAT_QUEUE_STALL_SECONDS, CHAT_RUNNER_POLL_SECONDS

    assert (CHAT_RUNNER_POLL_SECONDS, CHAT_QUEUE_STALL_SECONDS) == (3.0, 60.0)
