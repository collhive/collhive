"""The built-in tool registry (decision 2026-10-20).

``REGISTRY`` maps every ``BuiltinTool`` member to its spec; a test pins that
the two never drift. ``builtin_manifest`` is the ``tools/list``-shaped
manifest of the one ``kind='builtin'`` server, synthesised from it — what
``backend.mcp_client.tool_resolver.resolve_server_manifest`` returns for that
server, hence what persona attachment, security profiles, the access check
and the mutating classification all see.

To add a tool: a ``BuiltinTool`` member (``backend/db/constants.py``), a spec
module here and one line below.
"""

from __future__ import annotations

from typing import Any

from backend.builtin_tools.ask_user import ASK_USER_SPEC
from backend.builtin_tools.base import BuiltinToolSpec
from backend.builtin_tools.download_file import DOWNLOAD_FILE_SPEC
from backend.builtin_tools.environment_helpers import DELETE_HELPER_SPEC, SAVE_HELPER_SPEC
from backend.builtin_tools.my_automations import (
    CREATE_MY_AUTOMATION_SPEC,
    DELETE_MY_AUTOMATION_SPEC,
    LIST_MY_AUTOMATIONS_SPEC,
    READ_MY_AUTOMATION_SPEC,
    UPDATE_MY_AUTOMATION_SPEC,
)
from backend.builtin_tools.my_skills import (
    CREATE_MY_SKILL_SPEC,
    DELETE_MY_SKILL_SPEC,
    LIST_MY_SKILLS_SPEC,
    READ_MY_SKILL_SPEC,
    UPDATE_MY_SKILL_SPEC,
)
from backend.builtin_tools.read_more import ALWAYS_ON_TOOLS  # noqa: F401 - re-exported
from backend.builtin_tools.suggest_next_prompt import SUGGEST_NEXT_PROMPT_SPEC
from backend.builtin_tools.suggest_save_as import SUGGEST_SAVE_AS_SPEC
from backend.db.constants import BuiltinTool

REGISTRY: dict[BuiltinTool, BuiltinToolSpec] = {
    BuiltinTool.DOWNLOAD_FILE: DOWNLOAD_FILE_SPEC,
    BuiltinTool.LIST_MY_SKILLS: LIST_MY_SKILLS_SPEC,
    BuiltinTool.READ_MY_SKILL: READ_MY_SKILL_SPEC,
    BuiltinTool.CREATE_MY_SKILL: CREATE_MY_SKILL_SPEC,
    BuiltinTool.UPDATE_MY_SKILL: UPDATE_MY_SKILL_SPEC,
    BuiltinTool.DELETE_MY_SKILL: DELETE_MY_SKILL_SPEC,
    BuiltinTool.SAVE_HELPER: SAVE_HELPER_SPEC,
    BuiltinTool.DELETE_HELPER: DELETE_HELPER_SPEC,
    BuiltinTool.SUGGEST_NEXT_PROMPT: SUGGEST_NEXT_PROMPT_SPEC,
    BuiltinTool.ASK_USER: ASK_USER_SPEC,
    BuiltinTool.LIST_MY_AUTOMATIONS: LIST_MY_AUTOMATIONS_SPEC,
    BuiltinTool.READ_MY_AUTOMATION: READ_MY_AUTOMATION_SPEC,
    BuiltinTool.CREATE_MY_AUTOMATION: CREATE_MY_AUTOMATION_SPEC,
    BuiltinTool.UPDATE_MY_AUTOMATION: UPDATE_MY_AUTOMATION_SPEC,
    BuiltinTool.DELETE_MY_AUTOMATION: DELETE_MY_AUTOMATION_SPEC,
    BuiltinTool.SUGGEST_SAVE_AS: SUGGEST_SAVE_AS_SPEC,
}


def get_spec(name: str) -> BuiltinToolSpec | None:
    """The spec of tool *name*, ``None`` when it is not a built-in tool."""
    try:
        return REGISTRY[BuiltinTool(name)]
    except (ValueError, KeyError):
        return None


def builtin_manifest() -> dict[str, Any]:
    """The built-in server's manifest, in ``BuiltinTool`` order. Every entry
    carries ``readOnlyHint`` and ``destructiveHint``: an unclassified tool is
    refused under a read-only automation ceiling."""
    return {
        "tools": [
            {
                "name": spec.name.value,
                "description": spec.description,
                "inputSchema": spec.input_schema,
                "annotations": {
                    "readOnlyHint": spec.read_only,
                    "destructiveHint": spec.destructive,
                },
            }
            for spec in (REGISTRY[t] for t in BuiltinTool)
        ]
    }
