"""Suite-wide fixtures for every backend test (unit, contracts, integration).

The runtime backstop for "no model call goes
unnamed in Detailed view". ``backend/tests/unit/test_model_step_purposes.py``
scans the source statically, which cannot see an agent reached through an
attribute (``self._agent.run``), a helper, a parameter or ``getattr``. This
autouse fixture wraps pydantic-ai's ``Agent.run`` / ``run_sync`` /
``run_stream`` / ``run_stream_events`` / ``iter`` and records every call made
while ``backend.agents.llm.model_call_unattributed()`` says it would go
unnamed — no model step open (the call bypassed the wrappers), or a step with
no ``audit_event_id``/``seq`` to write its ``llm_step_models`` row to. The
test fails at teardown, naming each such call (recorded, not raised: a
production ``except Exception`` — the fail-open guard — would swallow a raise).

The one documented runtime exception, the personal-skill save-time guard
screen (no turn, so no trace), marks itself with
``backend.agents.llm.unattributed_model_calls``. A test that drives a model
call outside any turn on purpose (an engine test with no trace, a direct
``agent.run`` of a test double) opts out with
``@pytest.mark.unattributed_model_calls("why")``.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# The suite never reads a developer's backend/.env.dev. backend.main,
# backend.cli and backend.worker call load_backend_env() at import time, so a
# local DEV_AUTH_BYPASS=true (the setup CLAUDE.md recommends) leaked into the
# process and made the production boot checks refuse on it first. Point the
# loader at a file that cannot exist, here before anything imports those
# modules; this file runs in every xdist worker too. A test of the loader
# itself monkeypatches the path to a tmp file.
from backend import env as _backend_env  # isort: skip

_NO_ENV_DIR = Path(os.devnull).parent / "collhive-tests-read-no-env-file"
_backend_env._ENV_FILE = _NO_ENV_DIR / _backend_env._DEV_ENV_FILENAME

# In a pytest-xdist worker, the database copy and the environment
# pointing at it must exist BEFORE any module below (or any test module) reads
# TEST_DATABASE_URL / DATABASE_URL or builds an engine, so this runs first.
# xdist sets PYTEST_XDIST_WORKER before it loads any conftest; a serial run
# and the controller process never have it, and nothing changes for them.
from backend.tests.fixtures import migration_templates, parallel_db  # isort: skip  # noqa: E402

if os.environ.get(parallel_db.ENV_XDIST_WORKER):
    parallel_db.prepare_worker_database(os.environ, os.environ[parallel_db.ENV_XDIST_WORKER])

import traceback  # noqa: E402

import pytest  # noqa: E402
from pydantic_ai import Agent  # noqa: E402

from backend.agents.llm import model_call_unattributed  # noqa: E402

# The scripted LLM provider on the wire — `wire` / `waits`,
# requested by name (see the module's docstring).
from backend.tests.fixtures import reaped_engine  # noqa: E402
from backend.tests.fixtures.llm_wire import one_retry_test_doubles, waits, wire  # noqa: E402, F401

_WRAPPED = ("run", "run_sync", "run_stream", "run_stream_events", "iter")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "unattributed_model_calls(reason): this test makes model calls outside any "
        "attributable model step on purpose (the runtime backstop is off for it)",
    )
    config.addinivalue_line(
        "markers",
        "serial(reason): too sensitive to run beside other tests in a parallel run "
        "; left out of the parallel pass and run alone, in one process, "
        "after it. A serial run (no -n) runs it in place.",
    )


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_auto_num_workers(config: pytest.Config) -> int:
    """How many workers ``-n auto`` starts — decided here, nowhere else.

    ``PYTEST_WORKERS`` when set (``0`` = serial), else ``min(4, cores)``. An
    explicit ``-n N`` never reaches this hook and overrides it.
    """
    try:
        return parallel_db.resolve_worker_count(parallel_db.available_cores())
    except ValueError as exc:
        raise pytest.UsageError(str(exc)) from exc


def _is_parallel_controller(config: pytest.Config) -> bool:
    return (
        not os.environ.get(parallel_db.ENV_XDIST_WORKER)
        and not os.environ.get(parallel_db.SERIAL_PASS_CHILD_ENV)
        and bool(getattr(config.option, "numprocesses", None))
    )


def pytest_sessionstart(session: pytest.Session) -> None:
    """Parallel only: stop at once, with one message, if the role cannot CREATE DATABASE."""
    if not _is_parallel_controller(session.config):
        return
    sync_url = parallel_db.base_urls(os.environ)[0]
    message = parallel_db.check_can_create_databases(sync_url) or parallel_db.check_base_is_unused(
        sync_url
    )
    if message is not None:
        pytest.exit(message, returncode=4)


def _is_parallel(config: pytest.Config) -> bool:
    return bool(os.environ.get(parallel_db.ENV_XDIST_WORKER)) or _is_parallel_controller(config)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Parallel only: take the ``serial`` tests out of this pass (see ``pytest_sessionfinish``)."""
    if not _is_parallel(config):
        return
    kept = [item for item in items if item.get_closest_marker("serial") is None]
    _serial_deselected.append(len(items) - len(kept))
    if len(kept) != len(items):
        config.hook.pytest_deselected(items=[i for i in items if i not in kept])
        items[:] = kept


_expected_stranded_from_workers: dict[str, int] = {}
# How many ``serial`` tests this process took out of the parallel pass. A worker
# reports its count to the controller (which collects nothing itself); the controller runs the
# serial pass only if some worker deselected a test for it.
_serial_deselected: list[int] = []
_serial_deselected_from_workers: list[int] = []


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Parallel only: run the ``serial`` tests alone, after every worker has finished."""
    config = session.config
    if hasattr(
        config, "workeroutput"
    ):  # a worker: hand its excused-strand counts to the controller
        config.workeroutput["expected_stranded"] = reaped_engine.expected_stranded_counts()
        config.workeroutput["serial_deselected"] = max(_serial_deselected, default=0)
    if not _is_parallel_controller(config) or config.getoption("collectonly", False):
        return
    if (
        exitstatus
        in (
            pytest.ExitCode.INTERRUPTED,
            pytest.ExitCode.INTERNAL_ERROR,
            pytest.ExitCode.USAGE_ERROR,
        )
        or session.shouldstop
        or session.shouldfail
    ):
        _serial_pass_line.append(
            f"== serial pass skipped: the run ended early (exit status {int(exitstatus)}) =="
        )
        return
    if _serial_deselected_from_workers and max(_serial_deselected_from_workers) == 0:
        _serial_pass_line.append("== serial pass skipped: no test is marked serial ==")
        return
    code, closing = parallel_db.run_serial_pass(config.invocation_params.args)
    _serial_pass_line.append(closing)
    if code not in (0, 5):  # 5 = none selected (a subset run)
        session.exitstatus = code


_serial_pass_line: list[str] = []


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: object, error: object) -> None:
    output = getattr(node, "workeroutput", None) or {}
    if "serial_deselected" in output:
        _serial_deselected_from_workers.append(output["serial_deselected"])
    for root, count in (
        (getattr(node, "workeroutput", None) or {}).get("expected_stranded", {}).items()
    ):
        _expected_stranded_from_workers[root] = _expected_stranded_from_workers.get(root, 0) + count


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Say what the integration cleanup excused - sessions the app's own
    background loops left in a transaction when they were cancelled at shutdown."""
    counts = dict(_expected_stranded_from_workers)
    for root, count in reaped_engine.expected_stranded_counts().items():
        counts[root] = counts.get(root, 0) + count
    if counts:
        terminalreporter.write_line(
            "EXPECTED_STRANDED (sessions in a transaction cleaned up at shutdown):"
        )
        for root, count in sorted(counts.items()):
            terminalreporter.write_line(f"EXPECTED_STRANDED {root}: {count}")


def pytest_unconfigure(config: pytest.Config) -> None:
    """Parallel only: drop every worker's database copy once all workers are gone, and
    end the output with the serial pass's result (after pytest's own summary line)."""
    try:  # the migration templates: the last live run out drops them
        migration_templates.leave_run()
    except Exception as exc:  # noqa: BLE001 - never turn a finished run into a failure
        print(f"could not drop the migration templates: {exc}", file=sys.stderr)
    try:
        if _is_parallel_controller(config):
            sync_url = parallel_db.base_urls(os.environ)[0]
            parallel_db.drop_worker_databases(sync_url)
            parallel_db.remove_lock_file(sync_url)
    except Exception as exc:  # noqa: BLE001 - never turn a finished run into a failure
        print(f"could not drop the worker databases: {exc}", file=sys.stderr)
    finally:
        while _serial_pass_line:
            print(_serial_pass_line.pop(0), flush=True)


def _caller() -> str:
    """The innermost frame of this repo's own code — where the call came from."""
    for frame in reversed(traceback.extract_stack()[:-2]):
        if "site-packages" not in frame.filename and "/asyncio/" not in frame.filename:
            return f"{frame.filename}:{frame.lineno}"
    return "?"


@pytest.fixture(autouse=True)
def _every_model_call_is_attributed(request: pytest.FixtureRequest, monkeypatch):
    if request.node.get_closest_marker("unattributed_model_calls") is not None:
        yield
        return
    unnamed: list[str] = []

    def _wrap(name: str):
        original = getattr(Agent, name)

        def wrapper(self, *args, **kwargs):
            why = model_call_unattributed()
            if why is not None:
                unnamed.append(f"Agent.{name} at {_caller()} — {why}")
            return original(self, *args, **kwargs)

        return wrapper

    for name in _WRAPPED:
        monkeypatch.setattr(Agent, name, _wrap(name))
    yield
    if unnamed:
        pytest.fail(
            "Model call(s) that Detailed view could not name:\n  "
            + "\n  ".join(dict.fromkeys(unnamed))
            + "\nRoute the call through backend.agents.llm's wrappers with the turn's "
            "audit_event_id and seq; or, for a test that calls a model outside a turn "
            "on purpose, mark it @pytest.mark.unattributed_model_calls('why').",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _block_real_mcp_traffic(monkeypatch):
    """No test reaches a real MCP server.

    Every MCP operation (``backend.mcp_client.transport``) builds its ``httpx``
    client on ``_base_transport()``. This replaces it with one that fails
    like an unreachable host (``httpx.ConnectError``), naming the URL; a test
    that wants an MCP server installs one from
    ``backend/tests/fixtures/fake_mcp_server.py``, which replaces this.
    """
    import httpx

    import backend.mcp_client.transport as transport_module

    def _refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            f"real MCP request to {request.url} blocked in tests — install a fake from "
            "backend/tests/fixtures/fake_mcp_server.py",
            request=request,
        )

    monkeypatch.setattr(transport_module, "_base_transport", lambda: httpx.MockTransport(_refuse))
