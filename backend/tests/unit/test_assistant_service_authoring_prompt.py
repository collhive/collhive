"""The Admin Assistant knows the service ``context`` API and the stdio launch-spec format well
enough to write a correct first draft.

What it is told is checked against the runtime's own README (``backend/service_runtime/
README.md``), so a member added to the ``context`` API, or a placeholder to the launch spec, that
the Assistant is not told about turns this red."""

from __future__ import annotations

import re
from pathlib import Path

import backend.admin_agent.tools as admin_tools  # noqa: F401  (registers every tool)
from backend.admin_agent.agent import _TOOLS_SYSTEM_PROMPT
from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.services_write import _CODE_RULES, _STDIO_RULES

README = (Path(__file__).resolve().parents[2] / "service_runtime" / "README.md").read_text()


def _context_members() -> set[str]:
    """The Python ``context.*`` members of the README's API table."""
    table = README.split("## `context` API reference (v2)", 1)[1].split("### Files", 1)[0]
    return {
        m.group(1)
        for line in table.splitlines()
        if line.startswith("| `context.")
        for m in [re.match(r"\| `context\.(\w+)", line)]
        if m
    }


def test_the_code_rules_name_every_member_of_the_context_api():
    members = _context_members()
    assert {
        "user",
        "credential",
        "oauth_token",
        "secrets",
        "log",
        "read_file",
        "send_file",
    } <= members
    missing = sorted(m for m in members if f"context.{m}" not in _CODE_RULES)
    assert not missing, f"the Assistant is not told about context.{missing}"
    for word in ("Attachment", "attachment(", "CredentialRejected", "ToolError", "<attachment:"):
        assert word in _CODE_RULES, word


def test_the_stdio_rules_name_every_placeholder_and_the_spec_keys():
    section = README.split("**Placeholders**", 1)[1].split("- The server is started", 1)[0]
    placeholders = set(re.findall(r"\{\{ ([\w.]+) \}\}", section))
    assert {"credential.value", "oauth_token", "secrets.NAME", "config_file"} <= placeholders
    missing = sorted(p for p in placeholders if "{{ " + p + " }}" not in _STDIO_RULES)
    assert not missing, f"the Assistant is not told about the placeholders {missing}"
    for word in ("package:", "command:", "env:", "config_file:", "path_in", "exact version"):
        assert word in _STDIO_RULES, word
    assert "never on the command line" in _STDIO_RULES.lower() or "command line" in _STDIO_RULES


def test_the_service_authoring_tools_carry_both_rule_sets():
    for name in ("create_service", "update_service"):
        description = get_admin_tool(name).description
        assert _CODE_RULES in description and _STDIO_RULES in description, name


def test_the_system_prompt_teaches_files_secrets_and_the_draft_to_publish_path():
    prompt = _TOOLS_SYSTEM_PROMPT.lower()
    for fragment in ("attachment", "secret", "publish", "download"):
        assert fragment in prompt, fragment
    assert len(_TOOLS_SYSTEM_PROMPT) < 4500, "the prompt stays tight"


def test_the_assistant_is_told_where_the_persistent_data_folder_is():
    """The env var the README documents is the one the authoring rules name, and the setting
    the rules describe is a field of the tool's input."""
    assert (
        "COLLHIVE_DATA_DIR"
        in README.split("## Persistent data folder", 1)[1].split("## `mcp/`", 1)[0]
    )
    assert "COLLHIVE_DATA_DIR" in _CODE_RULES
    for name in ("create_service", "update_service"):
        description = get_admin_tool(name).description
        assert "storage_enabled" in description and "storage_size_mb" in description, name
        fields = get_admin_tool(name).input_model.model_fields
        assert {"storage_enabled", "storage_size_mb"} <= set(fields), name
