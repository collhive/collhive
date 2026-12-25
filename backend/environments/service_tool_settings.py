"""A stdio MCP service's per-tool settings applied to its tools.

Pure and database-free. The extracted tools of a version are the SERVER's: its own
``readOnlyHint`` / ``destructiveHint`` (an unannotated tool is a write and not destructive).
The admin may switch a tool off and override either flag; those are LIVE settings keyed by
tool name (``service_tool_settings``), applied here whenever the tools are read - the
manifest, the dispatch, the ask-before-tool classification (which reads the manifest's
annotations) and the admin page - so they take effect on the next call and survive a new
version.

The description, too, may be overridden (what the model reads); the server's own stays
visible beside it. The effective flags are the override when there is one, else the server's.
A pair that ends up both true (an override of one against the server's other) resolves to
the CAUTIOUS side: destructive, so it asks first; ``tool_flags_conflict`` refuses saving
such an override.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ToolSetting:
    enabled: bool = True
    read_only: bool | None = None
    destructive: bool | None = None
    #: Replaces the server's own description for the model (None = the server's).
    description: str | None = None
    #: A CODE service's live view of the tool: True on, False off (over the definition's
    #: ``stream.tools``), None follows the definition. Never read by ``apply_settings``: the model
    #: is not told a tool has a live view.
    live_view: bool | None = None

    @property
    def is_default(self) -> bool:
        return (
            self.enabled
            and self.read_only is None
            and self.destructive is None
            and self.description is None
            and self.live_view is None
        )


DEFAULT_SETTING = ToolSetting()


def effective_flags(tool: Mapping[str, Any], setting: ToolSetting) -> tuple[bool, bool]:
    """(read_only, destructive) after the overrides."""
    read_only = setting.read_only if setting.read_only is not None else bool(tool.get("read_only"))
    destructive = (
        setting.destructive if setting.destructive is not None else bool(tool.get("destructive"))
    )
    if read_only and destructive:
        read_only = False
    return read_only, destructive


def conflicting(tool: Mapping[str, Any], setting: ToolSetting) -> bool:
    """Whether the overrides make the tool both read-only and destructive."""
    read_only = setting.read_only if setting.read_only is not None else bool(tool.get("read_only"))
    destructive = (
        setting.destructive if setting.destructive is not None else bool(tool.get("destructive"))
    )
    return read_only and destructive


def apply_settings(
    tools: Iterable[Any] | None, settings: Mapping[str, ToolSetting]
) -> list[dict[str, Any]]:
    """Each stored tool as a dict with the effective ``read_only`` / ``destructive``, its
    ``enabled`` switch, the overrides and the server's own flags. A malformed entry is
    skipped (the column is JSON)."""
    out: list[dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            continue
        setting = settings.get(tool["name"], DEFAULT_SETTING)
        read_only, destructive = effective_flags(tool, setting)
        out.append(
            {
                **tool,
                "read_only": read_only,
                "destructive": destructive,
                "description": (
                    setting.description
                    if setting.description is not None
                    else tool.get("description", "")
                ),
                "description_override": setting.description,
                "server_description": tool.get("description", ""),
                "enabled": setting.enabled,
                "read_only_override": setting.read_only,
                "destructive_override": setting.destructive,
                "server_read_only": bool(tool.get("read_only")),
                "server_destructive": bool(tool.get("destructive")),
            }
        )
    return out


def offered(tools: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The tools employees are offered: the enabled ones."""
    return [t for t in tools if t.get("enabled", True)]
