"""The worker count, the database naming and the fail-fast check."""

from __future__ import annotations

import os
import re

import pytest

from backend.tests import conftest as suite_conftest
from backend.tests.fixtures import migration_templates, parallel_db

_real_drop_templates = migration_templates.drop_template_databases
_real_leave_run = migration_templates.leave_run


@pytest.fixture(autouse=True)
def _no_env_workers(monkeypatch):
    monkeypatch.delenv(parallel_db.ENV_PYTEST_WORKERS, raising=False)


@pytest.fixture(autouse=True)
def template_drops(monkeypatch):
    """The conftest hooks also drop the migration templates: record, never connect."""
    drops: list[str] = []
    monkeypatch.setattr(migration_templates, "leave_run", lambda: drops.append("left") or [])
    monkeypatch.setattr(suite_conftest, "_serial_deselected_from_workers", [])
    # These tests call the collection hook with made-up items; keep that out of the count this
    # worker reports to its controller (a stray 1 made a real run start the serial pass).
    monkeypatch.setattr(suite_conftest, "_serial_deselected", [])
    return drops


# --- the worker count ------------------------------------------------------


@pytest.mark.parametrize("cores,expected", [(1, 1), (2, 2), (4, 4), (8, 4), (64, 4)])
def test_unset_means_min_of_four_and_the_cores(cores, expected):
    assert parallel_db.resolve_worker_count(cores) == expected


@pytest.mark.parametrize("empty", ["", "   "])
def test_empty_means_unset(monkeypatch, empty):
    monkeypatch.setenv(parallel_db.ENV_PYTEST_WORKERS, empty)
    assert parallel_db.resolve_worker_count(8) == 4


@pytest.mark.parametrize("value,expected", [("2", 2), ("3", 3), (" 6 ", 6), ("1", 1)])
def test_the_env_var_wins_even_above_the_default_cap(monkeypatch, value, expected):
    monkeypatch.setenv(parallel_db.ENV_PYTEST_WORKERS, value)
    assert parallel_db.resolve_worker_count(2) == expected


def test_zero_means_serial(monkeypatch):
    monkeypatch.setenv(parallel_db.ENV_PYTEST_WORKERS, "0")
    assert parallel_db.resolve_worker_count(8) == 0


@pytest.mark.parametrize("junk", ["many", "2.5", "-1", "-0x"])
def test_junk_names_the_variable(monkeypatch, junk):
    monkeypatch.setenv(parallel_db.ENV_PYTEST_WORKERS, junk)
    with pytest.raises(ValueError, match="PYTEST_WORKERS"):
        parallel_db.resolve_worker_count(4)


def test_the_xdist_hook_answers_from_the_same_place(monkeypatch):
    monkeypatch.setenv(parallel_db.ENV_PYTEST_WORKERS, "3")
    assert suite_conftest.pytest_xdist_auto_num_workers(config=None) == 3
    monkeypatch.setenv(parallel_db.ENV_PYTEST_WORKERS, "0")
    assert suite_conftest.pytest_xdist_auto_num_workers(config=None) == 0
    monkeypatch.delenv(parallel_db.ENV_PYTEST_WORKERS)
    assert suite_conftest.pytest_xdist_auto_num_workers(
        config=None
    ) == parallel_db.resolve_worker_count(parallel_db.available_cores())


def test_the_xdist_hook_turns_junk_into_a_usage_error(monkeypatch):
    monkeypatch.setenv(parallel_db.ENV_PYTEST_WORKERS, "lots")
    with pytest.raises(pytest.UsageError, match="PYTEST_WORKERS"):
        suite_conftest.pytest_xdist_auto_num_workers(config=None)


# --- the database names -----------------------------------------------------


def test_a_worker_database_carries_the_base_name():
    assert parallel_db.worker_database_name("collhive_test_d", "gw0") == "collhive_test_d_gw0"
    assert parallel_db.worker_database_name("collhive_test_a", "gw3") == "collhive_test_a_gw3"


def test_two_bases_never_share_a_worker_name():
    names = {
        parallel_db.worker_database_name(base, f"gw{i}")
        for base in ("collhive_test_a", "collhive_test_b")
        for i in range(4)
    }
    assert len(names) == 8


@pytest.mark.parametrize("bad", ['x"; DROP DATABASE y; --', "with space", "a-b"])
def test_a_name_that_is_not_a_plain_identifier_is_refused(bad):
    with pytest.raises(ValueError):
        parallel_db.worker_database_name(bad, "gw0")


def test_a_name_over_the_postgres_limit_is_refused():
    with pytest.raises(ValueError):
        parallel_db.worker_database_name("b" * 62, "gw0")


def test_the_url_swaps_only_the_database():
    url = "postgresql+asyncpg:///collhive_test_d?host=/var/run/postgresql"
    assert parallel_db.database_url(url, "collhive_test_d_gw1") == (
        "postgresql+asyncpg:///collhive_test_d_gw1?host=/var/run/postgresql"
    )
    assert parallel_db.database_url("postgresql://u:p@h:5432/base", "base_gw0") == (
        "postgresql://u:p@h:5432/base_gw0"
    )


def test_a_worker_gets_its_own_environment(monkeypatch):
    calls = []
    monkeypatch.setattr(parallel_db, "create_worker_database", lambda *a: calls.append(a))
    env = {
        "TEST_DATABASE_URL": "postgresql:///collhive_test_b?host=/var/run/postgresql",
        "TEST_DATABASE_URL_ASYNC": "postgresql+asyncpg:///collhive_test_b?host=/var/run/postgresql",
    }
    name = parallel_db.prepare_worker_database(env, "gw2")
    assert name == "collhive_test_b_gw2"
    assert calls == [
        ("postgresql:///collhive_test_b?host=/var/run/postgresql", "collhive_test_b", name)
    ]
    assert env["TEST_DATABASE_URL"] == "postgresql:///collhive_test_b_gw2?host=/var/run/postgresql"
    assert env["TEST_DATABASE_URL_ASYNC"].startswith("postgresql+asyncpg:///collhive_test_b_gw2?")
    assert env["DATABASE_URL"] == env["TEST_DATABASE_URL_ASYNC"]
    assert (env["DB_POOL_SIZE"], env["DB_MAX_OVERFLOW"]) == ("5", "5")


def test_an_explicit_pool_size_is_kept(monkeypatch):
    monkeypatch.setattr(parallel_db, "create_worker_database", lambda *a: None)
    env = {"TEST_DATABASE_URL": "postgresql:///b", "DB_POOL_SIZE": "2"}
    parallel_db.prepare_worker_database(env, "gw0")
    assert env["DB_POOL_SIZE"] == "2"


# --- the CREATEDB fail-fast check --------------------------------------------


class _FakeEngine:
    def __init__(self, row):
        self._row = row

    def connect(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *_a, **_k):
        return self

    def one(self):
        return self._row

    def dispose(self):
        pass


@pytest.mark.parametrize("can_create,is_super", [(True, False), (False, True), (True, True)])
def test_a_role_that_can_create_databases_passes(monkeypatch, can_create, is_super):
    monkeypatch.setattr(
        parallel_db, "_admin_engine", lambda url: _FakeEngine(("tester", can_create, is_super))
    )
    assert parallel_db.check_can_create_databases("postgresql:///x") is None


def test_a_role_that_cannot_create_databases_gets_the_one_clear_message(monkeypatch):
    monkeypatch.setattr(
        parallel_db, "_admin_engine", lambda url: _FakeEngine(("tester", False, False))
    )
    assert parallel_db.check_can_create_databases("postgresql:///x") == (
        "Parallel tests need to create a database per worker, and the Postgres role 'tester' "
        "cannot create databases. Run `ALTER ROLE tester CREATEDB;` once as a superuser, "
        "or run serially with PYTEST_WORKERS=0."
    )


def test_the_check_is_skipped_when_serial(monkeypatch):
    def boom(url):
        raise AssertionError("a serial run must not look at roles")

    monkeypatch.setattr(parallel_db, "_admin_engine", boom)

    class _Config:
        class option:
            numprocesses = None

    class _Session:
        config = _Config

    monkeypatch.delenv(parallel_db.ENV_XDIST_WORKER, raising=False)
    suite_conftest.pytest_sessionstart(_Session)  # no exit, no connection
    _Config.option.numprocesses = 0
    suite_conftest.pytest_sessionstart(_Session)


def test_the_check_stops_a_parallel_run_with_that_message(monkeypatch):
    monkeypatch.setattr(parallel_db, "check_can_create_databases", lambda url: "no CREATEDB here")
    monkeypatch.delenv(parallel_db.ENV_XDIST_WORKER, raising=False)

    class _Config:
        class option:
            numprocesses = 4

    class _Session:
        config = _Config

    with pytest.raises(pytest.exit.Exception, match="no CREATEDB here"):
        suite_conftest.pytest_sessionstart(_Session)


# --- the serial marker -----------------------------------------------------


class _Item:
    def __init__(self, serial: bool):
        self._serial = serial

    def get_closest_marker(self, name):
        return object() if (self._serial and name == "serial") else None


class _HookConfig:
    class option:
        numprocesses = 4

    class hook:
        deselected: list = []

        @classmethod
        def pytest_deselected(cls, items):
            cls.deselected = list(items)


def test_a_parallel_pass_leaves_the_serial_tests_for_the_final_pass(monkeypatch):
    monkeypatch.delenv(parallel_db.ENV_XDIST_WORKER, raising=False)
    plain, marked = _Item(False), _Item(True)
    items = [plain, marked]
    suite_conftest.pytest_collection_modifyitems(_HookConfig, items)
    assert items == [plain]
    assert _HookConfig.hook.deselected == [marked]


def test_a_worker_leaves_them_out_too(monkeypatch):
    monkeypatch.setenv(parallel_db.ENV_XDIST_WORKER, "gw1")
    items = [_Item(True), _Item(False)]

    class _NoNumprocesses(_HookConfig):
        class option:
            numprocesses = None

    suite_conftest.pytest_collection_modifyitems(_NoNumprocesses, items)
    assert len(items) == 1


def test_a_serial_run_runs_them_in_place(monkeypatch):
    monkeypatch.delenv(parallel_db.ENV_XDIST_WORKER, raising=False)

    class _Serial(_HookConfig):
        class option:
            numprocesses = None

    items = [_Item(True), _Item(False)]
    suite_conftest.pytest_collection_modifyitems(_Serial, items)
    assert len(items) == 2


# --- the serial pass's arguments, retry and exit status -------------------------------


@pytest.mark.parametrize(
    "given,expected",
    [
        (
            ["-n", "auto", "--dist", "loadfile", "backend/tests/"],
            ["backend/tests/", "-m", "serial"],
        ),
        (["-nauto", "--dist=loadfile", "backend/tests/"], ["backend/tests/", "-m", "serial"]),
        (["-n4", "backend/tests/unit"], ["backend/tests/unit", "-m", "serial"]),
        (
            ["-n", "2", "-m", "not slow", "backend/tests/"],
            ["backend/tests/", "-m", "serial and (not slow)"],
        ),
        (["-mnot slow", "backend/tests/"], ["backend/tests/", "-m", "serial and (not slow)"]),
        (
            ["--markexpr=a or b", "-n", "3"],
            ["-m", "serial and (a or b)"],
        ),
        (
            ["-n", "auto", "-k", "pause", "--deselect", "x.py::t", "-x", "-o", "a=b", "-p", "plug",
             "--lf", "backend/tests/"],
            ["-k", "pause", "--deselect", "x.py::t", "-x", "-o", "a=b", "-p", "plug", "--lf",
             "backend/tests/", "-m", "serial"],
        ),
        (["--maxprocesses=2", "--tx", "popen", "-n", "3", "t.py"], ["t.py", "-m", "serial"]),
    ],
)  # fmt: skip
def test_the_serial_pass_keeps_the_users_selection_and_drops_the_distribution(given, expected):
    assert parallel_db.serial_pass_args(given) == expected


class _Run:
    """A stand-in for the streaming runner that returns scripted (code, output) pairs."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def __call__(self, command, env, write):
        self.calls.append((command, env))
        code, out = self.results.pop(0)
        for line in out.splitlines():
            write(line)
        return code, out


LIFESPAN = "FAILED backend/tests/integration/test_lifespan_shutdown_drain.py::test_x - assert"
OTHER = "FAILED backend/tests/integration/test_other.py::test_y - boom"


def _serial(*results, args=("-n", "auto", "backend/tests/"), env=None):
    run, lines = _Run(*results), []
    code, closing = parallel_db.run_serial_pass(
        args, stream=run, write=lines.append, env={} if env is None else env
    )
    return code, run, "\n".join(lines), closing


def test_a_green_serial_pass_says_so_in_its_closing_line():
    code, run, _text, closing = _serial((0, "2 passed, 18 skipped in 1.0s"))
    assert code == 0 and len(run.calls) == 1
    assert closing == "== serial pass: 2 passed, 18 skipped in 1.0s =="
    command, env = run.calls[0]
    assert command[-5:] == ["-m", "serial", "-rf", "-n", "0"] and "auto" not in command
    assert env["PYTEST_WORKERS"] == "0" and env["COLLHIVE_SERIAL_PASS_CHILD"] == "1"


def test_the_child_never_distributes_even_when_pytest_addopts_says_n(monkeypatch):
    """PYTEST_ADDOPTS="-n 2" made every serial child a controller with a serial pass of
    its own, without end (recheck): -n 0 comes last, -n/--dist are
    stripped from the inherited addopts, and the child is told it is one."""
    _code, run, _text, _closing = _serial(
        (0, "1 passed"), env={"PYTEST_ADDOPTS": "-n 2 --dist=loadfile -q -p no:randomly -nauto"}
    )
    command, env = run.calls[0]
    assert env["PYTEST_ADDOPTS"] == "-q -p no:randomly"
    assert command[-2:] == ["-n", "0"]


def test_a_serial_pass_child_never_starts_a_serial_pass(monkeypatch):
    monkeypatch.delenv(parallel_db.ENV_XDIST_WORKER, raising=False)
    assert suite_conftest._is_parallel_controller(_Cfg) is True
    monkeypatch.setenv(parallel_db.SERIAL_PASS_CHILD_ENV, "1")
    assert suite_conftest._is_parallel_controller(_Cfg) is False


def test_addopts_without_distribution_options_is_left_alone():
    assert parallel_db._without_distribution("-q --maxfail=2") == "-q --maxfail=2"
    assert parallel_db._without_distribution("--numprocesses 3 -x") == "-x"


def test_no_serial_tests_selected_is_not_a_failure():
    code, _run, _text, closing = _serial((5, "no tests ran in 0.1s"))
    assert code == 5 and closing.startswith("== serial pass: no tests ran")


def test_a_serial_failure_is_not_retried():
    code, run, _text, closing = _serial((1, f"{OTHER}\n1 failed"))
    assert code == 1 and len(run.calls) == 1
    assert closing.startswith("== serial pass FAILED:") and "test_other" in closing
    code, run, _text, _closing = _serial((1, f"{OTHER}\n{LIFESPAN}\n2 failed"))
    assert code == 1 and len(run.calls) == 1


class _Cfg:
    class option:
        numprocesses = 4

    invocation_params = type("P", (), {"args": ("-n", "auto", "backend/tests/")})()

    @staticmethod
    def getoption(name, default=None):
        return False


class _Sess:
    config = _Cfg
    shouldstop = False
    shouldfail = False
    exitstatus = 0


def _finish(monkeypatch, *, exitstatus=pytest.ExitCode.OK, returns=0, **flags):
    monkeypatch.delenv(parallel_db.ENV_XDIST_WORKER, raising=False)
    seen = []
    monkeypatch.setattr(
        parallel_db,
        "run_serial_pass",
        lambda args: (seen.append(tuple(args)), (returns, "== serial pass: x =="))[1],
    )
    session = type("S", (_Sess,), flags)()
    suite_conftest.pytest_sessionfinish(session, exitstatus)
    return seen, session


def test_the_session_end_runs_the_serial_pass_with_the_invocation_args(monkeypatch):
    seen, session = _finish(monkeypatch)
    assert seen == [("-n", "auto", "backend/tests/")] and session.exitstatus == 0


def test_a_failing_serial_pass_sets_the_exit_status(monkeypatch):
    _seen, session = _finish(monkeypatch, returns=1)
    assert session.exitstatus == 1


def test_no_serial_tests_selected_leaves_the_exit_status(monkeypatch):
    _seen, session = _finish(monkeypatch, returns=5)
    assert session.exitstatus == 0


@pytest.mark.parametrize(
    "status",
    [pytest.ExitCode.INTERRUPTED, pytest.ExitCode.INTERNAL_ERROR, pytest.ExitCode.USAGE_ERROR],
)
def test_an_aborted_run_skips_the_serial_pass(monkeypatch, status):
    seen, _session = _finish(monkeypatch, exitstatus=status)
    assert seen == [] and "serial pass skipped" in suite_conftest._serial_pass_line.pop()


@pytest.mark.parametrize("flag", ["shouldstop", "shouldfail"])
def test_a_stopped_session_skips_the_serial_pass(monkeypatch, flag):
    seen, _session = _finish(monkeypatch, **{flag: "stop"})
    assert seen == []


def test_no_serial_tests_deselected_skips_the_serial_pass(monkeypatch):
    """Every worker reports it left no serial test out, so the pass has nothing."""
    monkeypatch.setattr(suite_conftest, "_serial_deselected_from_workers", [0, 0, 0, 0])
    seen, session = _finish(monkeypatch)
    assert seen == [] and session.exitstatus == 0
    assert "serial pass skipped" in suite_conftest._serial_pass_line.pop()


def test_a_deselected_serial_test_still_runs_the_serial_pass(monkeypatch):
    monkeypatch.setattr(suite_conftest, "_serial_deselected_from_workers", [1, 1, 1, 1])
    seen, _session = _finish(monkeypatch)
    assert seen == [("-n", "auto", "backend/tests/")]


def test_a_run_with_no_worker_report_runs_the_serial_pass(monkeypatch):
    """No report (a worker died before it could send one) is not proof of an empty pass."""
    seen, _session = _finish(monkeypatch)
    assert len(seen) == 1


def test_a_worker_reports_how_many_serial_tests_it_left_out(monkeypatch):
    monkeypatch.setenv(parallel_db.ENV_XDIST_WORKER, "gw0")

    class _NoNumprocesses(_HookConfig):
        class option:
            numprocesses = None

    suite_conftest.pytest_collection_modifyitems(_NoNumprocesses, [_Item(True), _Item(False)])

    class _Worker(_Cfg):
        workeroutput: dict = {}

    session = type("S", (_Sess,), {"config": _Worker})()
    suite_conftest.pytest_sessionfinish(session, 0)
    assert _Worker.workeroutput["serial_deselected"] == 1


def test_the_controller_collects_the_workers_reports():
    class _Node:
        workeroutput = {"serial_deselected": 3}

    suite_conftest.pytest_testnodedown(_Node, None)
    assert suite_conftest._serial_deselected_from_workers == [3]


def test_a_serial_run_never_runs_the_serial_pass(monkeypatch):
    monkeypatch.delenv(parallel_db.ENV_XDIST_WORKER, raising=False)
    monkeypatch.setattr(
        parallel_db, "run_serial_pass", lambda args: pytest.fail("a serial run has no second pass")
    )

    class _SerialCfg(_Cfg):
        class option:
            numprocesses = None

    session = type("S", (_Sess,), {"config": _SerialCfg})()
    suite_conftest.pytest_sessionfinish(session, 0)


# --- the controller's clean-up ---------------------------------------------------------


def test_the_controller_drops_the_copies_and_the_lock_file_at_the_end(monkeypatch):
    monkeypatch.delenv(parallel_db.ENV_XDIST_WORKER, raising=False)
    dropped, removed = [], []
    monkeypatch.setattr(parallel_db, "drop_worker_databases", lambda url: dropped.append(url))
    monkeypatch.setattr(parallel_db, "remove_lock_file", lambda url: removed.append(url))
    suite_conftest.pytest_unconfigure(_Cfg)
    assert len(dropped) == 1 and removed == dropped


def test_a_serial_run_or_a_worker_drops_nothing(monkeypatch):
    monkeypatch.setattr(
        parallel_db, "drop_worker_databases", lambda url: pytest.fail("nothing to drop")
    )

    class _SerialCfg(_Cfg):
        class option:
            numprocesses = None

    monkeypatch.delenv(parallel_db.ENV_XDIST_WORKER, raising=False)
    suite_conftest.pytest_unconfigure(_SerialCfg)
    monkeypatch.setenv(parallel_db.ENV_XDIST_WORKER, "gw0")
    suite_conftest.pytest_unconfigure(_Cfg)


def test_every_process_leaves_the_template_run_at_its_end(template_drops):
    """The last live run out drops the templates; a process that never used one
    makes no database call (the real ``leave_run`` is a no-op then)."""
    suite_conftest.pytest_unconfigure(_Cfg)
    assert template_drops == ["left"]


def test_a_session_start_never_touches_the_templates(monkeypatch, template_drops):
    monkeypatch.setenv(parallel_db.ENV_XDIST_WORKER, "gw0")
    suite_conftest.pytest_sessionstart(type("S", (), {"config": _Cfg})())
    assert template_drops == []


def test_a_failed_drop_never_fails_the_run(monkeypatch, capsys):
    monkeypatch.delenv(parallel_db.ENV_XDIST_WORKER, raising=False)

    def boom(url):
        raise RuntimeError("no server")

    monkeypatch.setattr(parallel_db, "drop_worker_databases", boom)
    suite_conftest.pytest_unconfigure(_Cfg)
    assert "could not drop the worker databases: no server" in capsys.readouterr().err


# --- the base database must be unused ----------------------------------------------------


class _Rows(_FakeEngine):
    def __init__(self, rows):
        super().__init__(None)
        self._rows = rows

    def fetchall(self):
        return self._rows


def test_a_connected_base_is_named_before_any_worker_starts(monkeypatch):
    monkeypatch.setattr(
        parallel_db,
        "_admin_engine",
        lambda url: _Rows([(41, "pytest-a", "idle"), (42, "", "idle in transaction")]),
    )
    message = parallel_db.check_base_is_unused("postgresql:///collhive_test_x")
    assert "'collhive_test_x'" in message
    assert "pid 41 application_name='pytest-a' state=idle" in message
    assert "pid 42 application_name='' state=idle in transaction" in message
    assert "pg_terminate_backend" in message and "PYTEST_WORKERS=0" in message


def test_an_unused_base_passes(monkeypatch):
    monkeypatch.setattr(parallel_db, "_admin_engine", lambda url: _Rows([]))
    assert parallel_db.check_base_is_unused("postgresql:///collhive_test_x") is None


def test_the_start_check_stops_a_run_on_a_busy_base(monkeypatch):
    monkeypatch.delenv(parallel_db.ENV_XDIST_WORKER, raising=False)
    monkeypatch.setattr(parallel_db, "check_can_create_databases", lambda url: None)
    monkeypatch.setattr(parallel_db, "check_base_is_unused", lambda url: "busy: pid 7")
    with pytest.raises(pytest.exit.Exception, match="busy: pid 7"):
        suite_conftest.pytest_sessionstart(type("S", (), {"config": _Cfg})())


def test_the_lock_file_is_removed_and_a_missing_one_is_fine(tmp_path, monkeypatch):
    monkeypatch.setattr(parallel_db.tempfile, "gettempdir", lambda: str(tmp_path))
    path = parallel_db.lock_path("collhive_test_q")
    open(path, "w").close()
    parallel_db.remove_lock_file("postgresql:///collhive_test_q")
    assert not os.path.exists(path)
    parallel_db.remove_lock_file("postgresql:///collhive_test_q")


def test_the_closing_line_is_the_last_thing_printed(monkeypatch, capsys):
    monkeypatch.delenv(parallel_db.ENV_XDIST_WORKER, raising=False)
    monkeypatch.setattr(parallel_db, "drop_worker_databases", lambda url: None)
    monkeypatch.setattr(parallel_db, "remove_lock_file", lambda url: None)
    suite_conftest._serial_pass_line[:] = ["== serial pass: 2 passed =="]
    suite_conftest.pytest_unconfigure(_Cfg)
    assert capsys.readouterr().out == "== serial pass: 2 passed ==\n"
    assert suite_conftest._serial_pass_line == []


# --- the migration templates ---------------------------------------------


def test_a_process_that_never_asked_for_a_database_leaves_nothing(monkeypatch):
    monkeypatch.setattr(migration_templates, "_run", None)
    monkeypatch.setattr(
        migration_templates, "drop_template_databases", lambda url: pytest.fail("no database")
    )
    assert _real_leave_run() == []


def tempfile_dir() -> str:
    import tempfile

    return tempfile.gettempdir()


@pytest.fixture
def run_locks(monkeypatch, tmp_path):
    """Two or more live runs on one base, with the database drop recorded, not run."""
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    dropped: list[str] = []
    monkeypatch.setattr(
        migration_templates,
        "drop_template_databases",
        lambda url: dropped.append(url) or [f"{url}-dropped"],
    )
    return dropped


URL = "postgresql:///collhive_test_locks"


def test_a_second_run_does_not_drop_the_first_ones_databases(run_locks):
    """Any pytest run used to FORCE-drop a live run's templates."""
    first = migration_templates.RunHandle(URL).join()
    assert run_locks == [URL]  # alone: the leftovers of a crash are dropped once
    second = migration_templates.RunHandle(URL).join()
    assert run_locks == [URL]  # not alone: left alone
    assert second.leave() == []  # the first is still live
    assert run_locks == [URL]
    assert first.leave() == [f"{URL}-dropped"]  # the last one out cleans
    assert len(run_locks) == 2


def test_the_last_of_several_runs_out_drops_and_an_early_leaver_does_not(run_locks):
    a = migration_templates.RunHandle(URL).join()
    b = migration_templates.RunHandle(URL).join()
    c = migration_templates.RunHandle(URL).join()
    assert a.leave() == [] and c.leave() == []
    assert len(run_locks) == 1
    assert b.leave() != []
    assert len(run_locks) == 2


def test_a_run_that_died_leaves_no_lock_behind(run_locks):
    """The kernel releases a killed process's flock: the next run finds nobody live."""
    import subprocess
    import sys

    code = (
        "import fcntl, os, sys, time\n"
        "from backend.tests.fixtures import migration_templates as m\n"
        "import tempfile\n"
        f"tempfile.tempdir = {tempfile_dir()!r}\n"
        f"h = open(m._run_lock_path('collhive_test_locks'), 'a')\n"
        "fcntl.flock(h, fcntl.LOCK_SH)\n"
        "print('held', flush=True); time.sleep(60)\n"
    )
    child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "held"
        live = migration_templates.RunHandle(URL).join()
        assert run_locks == []  # the child is live: nothing dropped
        live.leave()
        child.kill()
        child.wait()
        again = migration_templates.RunHandle(URL).join()
        assert run_locks == [URL]  # the child is gone: its leftovers are dropped
        again.leave()
    finally:
        child.kill()


@pytest.mark.parametrize(
    "url,base",
    [
        ("postgresql:///collhive_test_e", "collhive_test_e"),
        ("postgresql:///collhive_test_e_gw3", "collhive_test_e"),
        ("postgresql+asyncpg:///collhive_test_a_gw12?host=/var/run/postgresql", "collhive_test_a"),
    ],
)
def test_templates_hang_off_the_base_not_a_workers_copy(url, base):
    assert migration_templates.base_database(url) == base
    assert migration_templates.template_name(base, "0181", "abcd1234") == f"{base}_at_0181_abcd1234"


def test_a_template_cleanup_matches_by_the_base_prefix_only(monkeypatch):
    seen: list[tuple[str, dict]] = []

    class _Conn(_FakeEngine):
        def execute(self, statement, params=None):
            seen.append((str(statement), dict(params or {})))
            return [("collhive_test_x_at_0181",), ("collhive_test_x_at_0182_c9_1",)]

    monkeypatch.setattr(parallel_db, "_admin_engine", lambda url: _Conn(None))
    monkeypatch.setattr(migration_templates, "drop_template_databases", _real_drop_templates)
    names = migration_templates.drop_template_databases("postgresql:///collhive_test_x_gw1")
    assert names == ["collhive_test_x_at_0181", "collhive_test_x_at_0182_c9_1"]
    assert seen[0][1] == {"prefix": "collhive\\_test\\_x\\_at\\_%"}
    assert [s for s, _ in seen[1:]] == [
        f'DROP DATABASE IF EXISTS "{n}" WITH (FORCE)' for n in names
    ]


def _script_dir(tmp_path):
    from alembic.script import ScriptDirectory

    (tmp_path / "versions").mkdir(exist_ok=True)
    if not (tmp_path / "env.py").exists():
        (tmp_path / "env.py").write_text("# env")
    (tmp_path / "script.py.mako").touch()
    prev = "None"
    for rev in ("0001", "0002", "0003"):
        path = tmp_path / "versions" / f"{rev}.py"
        path.exists() or path.write_text(
            f'revision = "{rev}"\ndown_revision = {prev}\n# body of {rev}\n'
        )
        prev = f'"{rev}"'
    return ScriptDirectory(str(tmp_path), version_locations=[str(tmp_path / "versions")])


def test_a_template_is_keyed_by_the_scripts_below_it(tmp_path):
    """The same revision built from different migration code is a
    different template, and editing a high migration keeps the lower ones."""
    before = migration_templates.path_hashes(_script_dir(tmp_path), "0003")
    assert set(before) == {"0001", "0002", "0003"} and len(set(before.values())) == 3
    (tmp_path / "versions" / "0003.py").write_text(
        (tmp_path / "versions" / "0003.py").read_text() + "# edited\n"
    )
    after = migration_templates.path_hashes(_script_dir(tmp_path), "0003")
    assert (after["0001"], after["0002"]) == (before["0001"], before["0002"])
    assert after["0003"] != before["0003"]
    base = "collhive_test_x"
    assert migration_templates.template_name(base, "0003", before["0003"]) != (
        migration_templates.template_name(base, "0003", after["0003"])
    )
    (tmp_path / "versions" / "0001.py").write_text("revision = '0001'\ndown_revision = None\n")
    changed = migration_templates.path_hashes(_script_dir(tmp_path), "0003")
    assert all(changed[r] != after[r] for r in after)  # a low edit invalidates everything above
    (tmp_path / "env.py").write_text("# other env")
    assert migration_templates.path_hashes(_script_dir(tmp_path), "0003")["0001"] != changed["0001"]


def test_template_and_copy_names_fit_in_postgres(monkeypatch):
    longest = migration_templates.template_name("collhive_test_h", "0190", "0" * 8)
    for suffix in ("_building", "_c4194304_99999"):
        assert len(longest + suffix) <= 63
    assert not re.search(r"_at_[A-Za-z0-9]+_[0-9a-f]{8}$", longest + "_c1_2")
