"""The shapes the registry is made of."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import BaseModel

from backend.db.constants import BuiltinTool
from backend.environments.context import OutputCollector


@dataclass(frozen=True)
class BuiltinToolContext:
    """What a handler may use: the calling user, the tool's validated
    settings (``None`` for a tool with no settings model) and the turn's (or
    automation step's) file collector — ``None`` outside both."""

    user_id: UUID
    settings: BaseModel | None
    collector: OutputCollector | None
    #: The persona whose run makes the call (chat: the answering persona;
    #: automation: the step's persona). ``None`` only for a caller outside a
    #: persona run, e.g. a test of a tool that does not need one.
    persona_id: UUID | None = None
    #: True while the call is made inside an automation run (an unattended
    #: step), False in chat. A tool that only makes sense with the employee
    #: present (creating, changing or deleting an automation) refuses
    #: when it is True.
    in_automation: bool = False


BuiltinHandler = Callable[[BuiltinToolContext, dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class BuiltinToolSpec:
    """One built-in tool: its model-facing description and input schema, its
    MCP annotation (``read_only`` — what the autonomy ceiling classifies it
    by), the admin settings model (or ``None``) and the handler."""

    name: BuiltinTool
    description: str
    input_schema: dict[str, Any]
    read_only: bool
    handler: BuiltinHandler
    settings_model: type[BaseModel] | None = None
    #: The arguments as every record may hold them (trace, audit rows, the
    #: ``SubagentToolCall`` the regeneration/synthesis prompts read): a tool
    #: whose arguments carry bulk or sensitive content returns a dict without
    #: it. The raw arguments go to the handler only. ``None`` = record as is.
    audit_arguments: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    #: The same for the tool's RESULT, in the trace stream and the audit step
    #: summary (the model and the turn's later prompts still read the whole
    #: result). ``None`` = record as is.
    audit_result: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    #: The handler calls committed service functions that open their own
    #: session: the dispatch commits the turn's open transaction first (the
    #: execution-environment precedent).
    commits_turn_first: bool = False
    #: MCP ``destructiveHint`` of the manifest entry.
    destructive: bool = False
    #: Per-call "forced ask": given the call's arguments,
    #: ``True`` means THIS call always shows the ask card - whatever the tool's own
    #: setting, the workspace default and the employee's "don't ask again" grant say -
    #: and the card never offers "don't ask again". For a call that lets tools run
    #: unattended, which the employee must see every time. ``None`` = never forced.
    forces_ask: Callable[[dict[str, Any]], bool] | None = None
