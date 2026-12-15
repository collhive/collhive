"""Shared helpers for the Admin Assistant's tool tests: run a tool
through the real confirm gate, and record the card the admin would have been shown."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

from pydantic_core import to_jsonable_python

import backend.admin_agent.tools as admin_tools  # noqa: F401  (registers every tool)
from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.services.confirm_details import approved_confirm_details


class Asked:
    """A confirm callback that records the tool and args asked about and the card the admin
    would have been shown."""

    def __init__(self, answer: bool = True) -> None:
        self.answer = answer
        self.cards: list = []
        self.tools: list[str] = []
        self.args: list[dict] = []

    async def __call__(self, tool, args) -> bool:
        self.tools.append(tool.name)
        self.args.append(args)
        self.cards.append(approved_confirm_details.get())
        return self.answer


async def run_tool(name: str, args: dict[str, Any], actor, **kwargs) -> SimpleNamespace:
    """Run a tool through the confirm gate: the result's status, payload and error, the
    view-plane actions the turn would send (``actions``) and the audit context."""
    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())
    result = await run_admin_tool(get_admin_tool(name), args, actor=actor, audit_ctx=ctx, **kwargs)
    return SimpleNamespace(
        status=result.status,
        payload=result.payload,
        # The payload as the model reads it (JSON), whatever type the handler returned.
        data=to_jsonable_python(result.payload),
        error=result.error,
        actions=ctx.actions,
        ctx=ctx,
    )


class AdminActions:
    """Records the ``audit_admin_actions`` rows the service layer would write (no DB row, so a
    test needs no real admin user)."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, **kwargs) -> None:
        self.calls.append(kwargs)

    def of(self, action_type) -> list[dict]:
        return [c["confirmed_payload"] for c in self.calls if c["action_type"] == action_type]

    def everything(self) -> str:
        """All recorded rows as one string, to assert a value appears in none of them."""
        import json

        return json.dumps(self.calls, default=str)


#: Every service module of the Services / definitions / sources domain that writes an admin action.
AUDITING_MODULES = (
    "tool_services",
    "service_secrets",
    "service_try",
    "service_sessions",
    "service_daemon_status",
    "service_tool_reader",
    "service_revisions",
    "service_tool_settings",
    "environment_builds",
    "definitions",
    "definition_sources",
    "definition_record_updates",
    "execution_environments",
    "sandbox_runners",
)


def capture_admin_actions():
    """A context manager patching ``write_admin_action`` in every auditing module of the domain
    with one ``AdminActions`` recorder (yielded)."""
    from contextlib import ExitStack, contextmanager
    from unittest.mock import patch

    @contextmanager
    def _cm():
        recorder = AdminActions()
        with ExitStack() as stack:
            for name in AUDITING_MODULES:
                stack.enter_context(patch(f"backend.services.{name}.write_admin_action", recorder))
            yield recorder

    return _cm()
