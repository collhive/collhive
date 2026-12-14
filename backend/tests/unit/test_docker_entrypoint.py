"""`backend/docker-entrypoint.sh`'s branch logic
— the entrypoint branches on `PROCESS_ROLE`, not
on whether a command was given, so the documented split-deployment
`backend` service (`PROCESS_ROLE=web` + a custom `command:` to add
`--workers N`) — the ONE service DEPLOYMENT.md's own comments claim runs
migrations — still runs them.

Runs the REAL shell script as a subprocess, with a scratch `PATH` pointing
at stub `alembic`/`uvicorn`/`python` executables (each just records that
it ran and exits 0, or for the two `exec`-terminal commands, echoes its
own argv so the test can assert exactly what got exec'd) — this is a
black-box test of the script's actual control flow, not a reimplementation
of it.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

_ENTRYPOINT = Path(__file__).resolve().parents[3] / "backend" / "docker-entrypoint.sh"
_MIGRATIONS_MARKER = "MIGRATIONS_RAN"


def _write_stub(path: Path, body: str) -> None:
    path.write_text(f"#!/usr/bin/env bash\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


@pytest.fixture
def stub_bin(tmp_path: Path):
    """A scratch bin/ directory with stub alembic/uvicorn/python, and the
    marker file path `alembic` writes to when invoked — prepended to PATH
    for the entrypoint subprocess, per-test via tmp_path (the "don't write into the
    #source tree, use tmp_path" lesson, applied here too even though this specific test never
    touched
    backend/automations/ in the first place).

    Also creates `blobs/` under the same `tmp_path` — the entrypoint's own
    attachment-blob-directory check now runs before
    anything else, unconditionally, and the real default (`/data/blobs`)
    is a production container path this test harness has no business
    creating; `_run_entrypoint` points `BLOB_DIR` at this instead (see its
    own default there) so every existing test in this file keeps testing
    ONLY the migration/PROCESS_ROLE branching it was written for.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / _MIGRATIONS_MARKER

    _write_stub(bin_dir / "alembic", f'echo ran >> "{marker}"\necho "[stub alembic] $*"\nexit 0')
    _write_stub(bin_dir / "uvicorn", 'echo "EXECED: uvicorn $*"\nexit 0')
    # A stub `python` that only intercepts `-m backend.worker`; anything
    # else (there isn't any real caller of plain `python` in this script
    # otherwise) falls through harmlessly.
    _write_stub(
        bin_dir / "python",
        'if [ "$1" = "-m" ] && [ "$2" = "backend.worker" ]; then\n'
        '    echo "EXECED: python -m backend.worker"\n'
        "    exit 0\n"
        "fi\n"
        'if [ "$1" = "-m" ] && [ "$2" = "backend.sandbox_runner" ]; then\n'
        '    echo "EXECED: python -m backend.sandbox_runner"\n'
        "    exit 0\n"
        "fi\n"
        'echo "EXECED: python $*"\n'
        "exit 0",
    )
    return bin_dir, marker


def _run_entrypoint(bin_dir: Path, extra_env: dict, *argv: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    # BLOB_DIR: the entrypoint's own attachment-blob
    # writability check now runs unconditionally before anything else.
    # Default it to a writable dir under the SAME tmp_path `stub_bin` used
    # (`bin_dir.parent`) so every test in this file — none of which is
    # actually about blob storage — passes that check trivially; a test
    # that wants to exercise the check itself overrides BLOB_DIR via
    # `extra_env` instead (see test_blob_dir_check_* below).
    env.setdefault("BLOB_DIR", str(bin_dir.parent / "blobs"))
    env.update(extra_env)
    return subprocess.run(
        [str(_ENTRYPOINT), *argv],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )


def test_default_all_mode_migrates_then_execs_default_uvicorn(stub_bin):
    bin_dir, marker = stub_bin
    result = _run_entrypoint(bin_dir, {})
    assert result.returncode == 0, result.stderr
    assert marker.exists(), "alembic upgrade head must run in the default (all) mode"
    assert "EXECED: uvicorn backend.main:app" in result.stdout


def test_web_mode_with_custom_command_still_migrates(stub_bin):
    """The exact repro: PROCESS_ROLE=web with a custom command (the
    documented split block's own `backend` service shape) must still run
    migrations — the bug this test guards against had it silently skip
    them."""
    bin_dir, marker = stub_bin
    result = _run_entrypoint(
        bin_dir,
        {"PROCESS_ROLE": "web"},
        "uvicorn",
        "backend.main:app",
        "--workers",
        "4",
    )
    assert result.returncode == 0, result.stderr
    assert marker.exists(), "migrations must still run for a web-mode custom command"
    assert "EXECED: uvicorn backend.main:app --workers 4" in result.stdout


def test_worker_mode_never_migrates_default_command(stub_bin):
    bin_dir, marker = stub_bin
    result = _run_entrypoint(bin_dir, {"PROCESS_ROLE": "worker"})
    assert result.returncode == 0, result.stderr
    assert not marker.exists(), "a worker process must never run migrations"
    assert "EXECED: python -m backend.worker" in result.stdout


def test_worker_mode_never_migrates_custom_command(stub_bin):
    bin_dir, marker = stub_bin
    result = _run_entrypoint(bin_dir, {"PROCESS_ROLE": "worker"}, "python", "-m", "backend.worker")
    assert result.returncode == 0, result.stderr
    assert not marker.exists(), "a worker process must never run migrations, even with a command"
    assert "EXECED: python -m backend.worker" in result.stdout


def test_migration_failure_aborts_before_any_exec(stub_bin):
    bin_dir, marker = stub_bin
    _write_stub(bin_dir / "alembic", f'echo ran >> "{marker}"\nexit 1')
    result = _run_entrypoint(bin_dir, {})
    assert result.returncode == 1
    assert marker.exists()
    assert "EXECED" not in result.stdout
    assert "FATAL" in result.stderr


# --- DOMAIN == ADMIN_DOMAIN refused --------


def test_equal_domain_and_admin_domain_dies_before_migrations(stub_bin):
    bin_dir, marker = stub_bin
    result = _run_entrypoint(
        bin_dir, {"DOMAIN": "chat.example.com", "ADMIN_DOMAIN": "chat.example.com"}
    )
    assert result.returncode == 1
    assert not marker.exists(), (
        "must die before migrations ever run -- this is a config error, not a migration one"
    )
    assert "FATAL" in result.stderr
    assert "DOMAIN and ADMIN_DOMAIN must be two different hostnames" in result.stderr


def test_equal_domain_and_admin_domain_dies_case_insensitively(stub_bin):
    bin_dir, marker = stub_bin
    result = _run_entrypoint(
        bin_dir, {"DOMAIN": "Chat.Example.com", "ADMIN_DOMAIN": "chat.example.com"}
    )
    assert result.returncode == 1
    assert not marker.exists()
    assert "DOMAIN and ADMIN_DOMAIN must be two different hostnames" in result.stderr


def test_equal_domain_and_admin_domain_dies_with_trailing_root_dot(stub_bin):
    bin_dir, marker = stub_bin
    result = _run_entrypoint(
        bin_dir, {"DOMAIN": "chat.example.com.", "ADMIN_DOMAIN": "chat.example.com"}
    )
    assert result.returncode == 1
    assert not marker.exists()
    assert "DOMAIN and ADMIN_DOMAIN must be two different hostnames" in result.stderr


def test_equal_domains_dies_even_in_worker_mode(stub_bin):
    """The check runs before the PROCESS_ROLE branch -- every mode catches
    it the same way, not just the default (all)/web path."""
    bin_dir, marker = stub_bin
    result = _run_entrypoint(
        bin_dir,
        {
            "PROCESS_ROLE": "worker",
            "DOMAIN": "chat.example.com",
            "ADMIN_DOMAIN": "chat.example.com",
        },
    )
    assert result.returncode == 1
    assert not marker.exists()
    assert "EXECED" not in result.stdout
    assert "DOMAIN and ADMIN_DOMAIN must be two different hostnames" in result.stderr


def test_different_domains_boot_normally(stub_bin):
    bin_dir, marker = stub_bin
    result = _run_entrypoint(
        bin_dir, {"DOMAIN": "chat.example.com", "ADMIN_DOMAIN": "admin.example.com"}
    )
    assert result.returncode == 0, result.stderr
    assert marker.exists()
    assert "EXECED: uvicorn backend.main:app" in result.stdout


def test_unset_admin_domain_does_not_block_boot(stub_bin):
    """A caddy-less 'Replacing Caddy with an existing ingress' topology
    (DEPLOYMENT.md) may never set ADMIN_DOMAIN at all -- this container has
    no way to know whether Caddy is even part of the deployment, so it
    must never REQUIRE a value it doesn't otherwise need; only an actual
    equal-and-both-set collision is refused."""
    bin_dir, marker = stub_bin
    result = _run_entrypoint(bin_dir, {"DOMAIN": "chat.example.com", "ADMIN_DOMAIN": ""})
    assert result.returncode == 0, result.stderr
    assert marker.exists()
    assert "EXECED: uvicorn backend.main:app" in result.stdout


def test_both_unset_does_not_block_boot(stub_bin):
    bin_dir, marker = stub_bin
    result = _run_entrypoint(bin_dir, {"DOMAIN": "", "ADMIN_DOMAIN": ""})
    assert result.returncode == 0, result.stderr
    assert marker.exists()


# ===========================================================================
# Attachment blob directory check — runs BEFORE
# migrations, unconditionally (both the default/web path and PROCESS_ROLE=worker).
# ===========================================================================


def test_blob_dir_missing_and_uncreatable_fails_before_migrations(stub_bin, tmp_path):
    """A BLOB_DIR whose PARENT is read-only can't be `mkdir -p`'d — the
    script must fail loudly, with a `chown` hint, and never reach
    migrations at all."""
    bin_dir, marker = stub_bin
    locked_parent = tmp_path / "locked"
    locked_parent.mkdir(mode=0o500)
    try:
        result = _run_entrypoint(bin_dir, {"BLOB_DIR": str(locked_parent / "blobs")})
        assert result.returncode == 1
        assert not marker.exists(), "must fail before migrations ever run"
        assert "FATAL" in result.stderr
        assert "chown" in result.stderr
        assert "EXECED" not in result.stdout
    finally:
        os.chmod(locked_parent, 0o700)


def test_blob_dir_exists_but_not_writable_fails_before_migrations(stub_bin, tmp_path):
    bin_dir, marker = stub_bin
    blob_dir = tmp_path / "blobs"
    blob_dir.mkdir(mode=0o500)
    try:
        result = _run_entrypoint(bin_dir, {"BLOB_DIR": str(blob_dir)})
        assert result.returncode == 1
        assert not marker.exists(), "must fail before migrations ever run"
        assert "FATAL" in result.stderr
        assert "chown" in result.stderr
    finally:
        os.chmod(blob_dir, 0o700)


def test_blob_dir_writable_check_passes_and_migrations_still_run(stub_bin, tmp_path):
    """The positive case — a writable BLOB_DIR (this file's own default via
    `_run_entrypoint`, asserted explicitly here) lets the script proceed
    to migrations normally."""
    bin_dir, marker = stub_bin
    blob_dir = tmp_path / "blobs"
    result = _run_entrypoint(bin_dir, {"BLOB_DIR": str(blob_dir)})
    assert result.returncode == 0, result.stderr
    assert blob_dir.is_dir(), "the script itself must create BLOB_DIR if missing"
    assert marker.exists()
    assert "Attachment blob directory OK" in result.stdout


def test_blob_dir_check_runs_for_worker_role_too(stub_bin, tmp_path):
    """PROCESS_ROLE=worker skips migrations but must NOT skip the blob-dir
    check — a worker also needs write access (the reaper/delete wiring and
    the daily orphan sweep both run there)."""
    bin_dir, marker = stub_bin
    locked_parent = tmp_path / "locked"
    locked_parent.mkdir(mode=0o500)
    try:
        result = _run_entrypoint(
            bin_dir,
            {"PROCESS_ROLE": "worker", "BLOB_DIR": str(locked_parent / "blobs")},
        )
        assert result.returncode == 1
        assert "FATAL" in result.stderr
        assert "EXECED" not in result.stdout
    finally:
        os.chmod(locked_parent, 0o700)


# ---------------------------------------------------------------------------
# PROCESS_ROLE=sandbox-runner
# ---------------------------------------------------------------------------


def test_sandbox_runner_mode_never_migrates_and_execs_the_runner(stub_bin):
    bin_dir, marker = stub_bin
    result = _run_entrypoint(bin_dir, {"PROCESS_ROLE": "sandbox-runner"})
    assert result.returncode == 0, result.stderr
    assert not marker.exists(), "an sandbox runner process must never run migrations"
    assert "EXECED: python -m backend.sandbox_runner" in result.stdout


def test_sandbox_runner_mode_custom_command_never_migrates(stub_bin):
    """docker-compose.prod.yml's `sandbox runner` service passes its command."""
    bin_dir, marker = stub_bin
    result = _run_entrypoint(
        bin_dir, {"PROCESS_ROLE": "sandbox-runner"}, "python", "-m", "backend.sandbox_runner"
    )
    assert result.returncode == 0, result.stderr
    assert not marker.exists()
    assert "EXECED: python -m backend.sandbox_runner" in result.stdout


def test_sandbox_runner_mode_skips_the_blob_dir_check(stub_bin, tmp_path):
    """The sandbox runner never touches attachment blobs, and its compose
    service mounts none: an unwritable BLOB_DIR must not stop it."""
    bin_dir, marker = stub_bin
    locked_parent = tmp_path / "locked"
    locked_parent.mkdir(mode=0o500)
    try:
        result = _run_entrypoint(
            bin_dir,
            {"PROCESS_ROLE": "sandbox-runner", "BLOB_DIR": str(locked_parent / "blobs")},
        )
        assert result.returncode == 0, result.stderr
        assert "EXECED: python -m backend.sandbox_runner" in result.stdout
        assert "Attachment blob directory" not in result.stdout
    finally:
        os.chmod(locked_parent, 0o700)


def test_equal_domains_dies_even_in_runner_mode(stub_bin):
    bin_dir, marker = stub_bin
    result = _run_entrypoint(
        bin_dir,
        {
            "PROCESS_ROLE": "sandbox-runner",
            "DOMAIN": "a.example.com",
            "ADMIN_DOMAIN": "a.example.com",
        },
    )
    assert result.returncode == 1
    assert "EXECED" not in result.stdout


# ---------------------------------------------------------------------------
# PROCESS_ROLE=egress-proxy (egress)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", [(), ("python", "-m", "backend.egress_proxy")])
def test_egress_proxy_mode_never_migrates_and_execs_the_proxy(stub_bin, command):
    bin_dir, marker = stub_bin
    result = _run_entrypoint(bin_dir, {"PROCESS_ROLE": "egress-proxy"}, *command)
    assert result.returncode == 0, result.stderr
    assert not marker.exists(), "the egress proxy must never run migrations"
    assert "EXECED: python -m backend.egress_proxy" in result.stdout


def test_egress_proxy_mode_skips_the_blob_dir_check(stub_bin, tmp_path):
    """The proxy's compose service is read-only and mounts no blobs."""
    bin_dir, marker = stub_bin
    locked_parent = tmp_path / "locked"
    locked_parent.mkdir(mode=0o500)
    try:
        result = _run_entrypoint(
            bin_dir,
            {"PROCESS_ROLE": "egress-proxy", "BLOB_DIR": str(locked_parent / "blobs")},
        )
        assert result.returncode == 0, result.stderr
        assert "EXECED: python -m backend.egress_proxy" in result.stdout
        assert "Attachment blob directory" not in result.stdout
    finally:
        os.chmod(locked_parent, 0o700)
