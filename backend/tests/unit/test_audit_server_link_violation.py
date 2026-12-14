"""The audit writers retry without ``mcp_server_id`` only on that column's own FK
violation, recognised by constraint name -- never by message text."""

import uuid

import pytest
from sqlalchemy.exc import IntegrityError

from backend.db.constants import AuditStepStatus
from backend.services import audit


class _Orig(Exception):
    def __init__(self, msg: str, constraint_name: str | None) -> None:
        super().__init__(msg)
        self.constraint_name = constraint_name


def _err(msg: str, constraint: str | None) -> IntegrityError:
    return IntegrityError("INSERT ...", {}, _Orig(msg, constraint))


def test_recognises_both_server_link_fks():
    for name in (
        "fk_audit_tool_calls_mcp_server_id",
        "fk_audit_tool_call_steps_mcp_server_id",
    ):
        assert audit._is_server_link_violation(_err("fk", name))


def test_other_constraints_and_message_text_do_not_match():
    # A message that merely mentions the column is not a match...
    assert not audit._is_server_link_violation(_err("mcp_server_id looks odd", None))
    # ...nor is another constraint on the same row.
    assert not audit._is_server_link_violation(
        _err("duplicate key mcp_server_id", "audit_tool_call_steps_pkey")
    )


@pytest.mark.asyncio
async def test_step_writer_does_not_retry_a_non_fk_integrity_error(monkeypatch):
    attempts = []

    class _Session:
        def __init__(self):
            attempts.append(1)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def add(self, _row):
            pass

        async def commit(self):
            raise _err("duplicate key", "audit_tool_call_steps_pkey")

    monkeypatch.setattr(audit, "AsyncSessionLocal", _Session)
    await audit.insert_audit_tool_call_step(
        uuid.uuid4(),
        uuid.uuid4(),
        0,
        None,
        "g",
        "srv",
        "t",
        AuditStepStatus.SUCCESS,
        "ok",
        1,
        mcp_server_id=uuid.uuid4(),
    )
    assert len(attempts) == 1
