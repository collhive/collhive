"""The ``confirm_details`` hook's failure handling.

Any exception from the hook becomes an error result (audited, no card, no
crash); invalid arguments skip the hook (the existing invalid-args path); a
tool that declares a hook refuses to run with no approved details unless it was
called with ``confirmed=True``; and a nested ``approved_confirm_details`` value
never leaks into a ``confirmed=True`` call."""

import uuid

import pytest
from pydantic import BaseModel

from backend.admin_agent.tools import wrapper
from backend.admin_agent.tools.registry import AdminTool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.services.actor import Actor
from backend.services.confirm_details import ConfirmDetails, approved_confirm_details


class _In(BaseModel):
    n: int


ACTOR = Actor(id=uuid.uuid4(), email="a@t.local", display_name="A", role="admin")


@pytest.fixture
def audits(monkeypatch):
    rows: list[tuple[object, dict]] = []
    monkeypatch.setattr(
        wrapper, "_audit", lambda ctx, event, payload: rows.append((event, payload))
    )
    return rows


def _tool(hook, ran: list):
    async def handler(args, *, actor):
        ran.append(approved_confirm_details.get())
        return {"ok": True}

    return AdminTool(
        name="t",
        mutating=True,
        handler=handler,
        input_model=_In,
        confirm_details=hook,
    )


async def _run(tool, args, **kw):
    return await run_admin_tool(
        tool, args, actor=ACTOR, audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()), **kw
    )


def _cb(calls: list, answer=True):
    async def cb(tool, args):
        calls.append(tool.name)
        return answer

    return cb


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [RuntimeError("boom"), KeyError("k"), ValueError("v")])
async def test_any_hook_exception_is_an_error_result_with_no_card(audits, exc):
    async def hook(args, *, actor):
        raise exc

    ran, asked = [], []
    res = await _run(_tool(hook, ran), {"n": 1}, confirm_cb=_cb(asked))
    assert res.status == "error"
    assert asked == [] and ran == []
    assert any(p.get("status") == "error" for _, p in audits)


@pytest.mark.asyncio
async def test_a_pydantic_validation_error_raised_inside_the_hook_is_an_error_result(audits):
    async def hook(args, *, actor):
        _In.model_validate({"n": "not a number"})  # raises inside the hook

    ran, asked = [], []
    res = await _run(_tool(hook, ran), {"n": 1}, confirm_cb=_cb(asked))
    assert res.status == "error"
    assert asked == [] and ran == []
    assert "Invalid arguments" not in (res.error or "")


@pytest.mark.asyncio
async def test_invalid_arguments_skip_the_hook(audits):
    hooked: list = []

    async def hook(args, *, actor):
        hooked.append(1)
        return ConfirmDetails(columns=[], rows=[])

    res = await _run(_tool(hook, []), {"n": "x"}, confirm_cb=_cb([]))
    assert hooked == []
    assert res.status == "error"
    assert "Invalid arguments" in res.error


@pytest.mark.asyncio
async def test_a_hook_tool_refuses_to_run_without_approved_details(audits):
    async def hook(args, *, actor):
        return None  # no table to show

    ran, asked = [], []
    res = await _run(_tool(hook, ran), {"n": 1}, confirm_cb=_cb(asked))
    assert res.status == "error"
    assert ran == []


@pytest.mark.asyncio
async def test_a_hook_tool_runs_when_called_with_confirmed_true(audits):
    async def hook(args, *, actor):
        raise AssertionError("a confirmed call shows no card")

    ran: list = []
    res = await _run(_tool(hook, ran), {"n": 1}, confirmed=True)
    assert res.status == "success"
    assert ran == [None]


@pytest.mark.asyncio
async def test_an_outer_approved_value_does_not_leak_into_a_confirmed_call(audits):
    ran: list = []
    outer = ConfirmDetails(columns=["x"], rows=[["leaked"]], payload="OUTER")
    token = approved_confirm_details.set(outer)
    try:
        res = await _run(_tool(None, ran), {"n": 1}, confirmed=True)
    finally:
        approved_confirm_details.reset(token)
    assert res.status == "success"
    assert ran == [None]
