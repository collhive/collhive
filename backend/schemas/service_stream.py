"""A service's live view: which of its tools stream, and the limits they stream under.

A tool call may show the employee what it is doing while it runs (JPEG frames and short status
lines). The definition's ``stream`` block (context API 4, ``SERVICE_STREAM_MIN_CONTEXT_API``) names
the tools that stream; the admin's per-tool switch (``service_tool_settings.live_view``) turns any
tool on or off over it.

Two shapes: ``ServiceStreamDefinition`` is what rides with a version (``services.stream`` for the
draft, ``service_revisions.stream`` frozen on a revision: ``tools`` and ``kinds``), and
``ServiceStreamBlock`` is the whole definition block, which adds the limits and the daemon
statement (live settings of the service, not versioned).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from backend.constants import (
    DEFAULT_STREAM_MAX_FPS,
    DEFAULT_STREAM_MAX_FRAME_BYTES,
    SERVICE_MCP_TOOL_NAME_PATTERN,
    SERVICE_STREAM_TOOLS_MAX,
    STREAM_MAX_FPS_MAX,
    STREAM_MAX_FPS_MIN,
    STREAM_MAX_FRAME_BYTES_MAX,
    STREAM_MAX_FRAME_BYTES_MIN,
)
from backend.db.constants import StreamKind

StreamToolName = Annotated[str, StringConstraints(pattern=f"^{SERVICE_MCP_TOOL_NAME_PATTERN}$")]
_DEFAULT_KINDS = [StreamKind.VIDEO, StreamKind.TEXT]


class ServiceStreamDefinition(BaseModel):
    """The part of a live view that rides with a version."""

    model_config = ConfigDict(extra="forbid")

    tools: list[StreamToolName] = Field(
        default=[],
        max_length=SERVICE_STREAM_TOOLS_MAX,
        description="The tools that stream; omitted or empty = none.",
    )
    kinds: list[StreamKind] = Field(
        default_factory=lambda: list(_DEFAULT_KINDS),
        min_length=1,
        description="What may be streamed: video (JPEG frames) and text (a short status line).",
    )

    @field_validator("tools", "kinds")
    @classmethod
    def _unique(cls, v: list[Any]) -> list[Any]:
        if len(set(v)) != len(v):
            raise ValueError("a name is listed twice")
        return v


class ServiceStreamBlock(ServiceStreamDefinition):
    """A definition's whole ``stream`` block."""

    max_fps: int = Field(
        default=DEFAULT_STREAM_MAX_FPS,
        ge=STREAM_MAX_FPS_MIN,
        le=STREAM_MAX_FPS_MAX,
        description="Frames per second a tool may send.",
    )
    max_frame_bytes: int = Field(
        default=DEFAULT_STREAM_MAX_FRAME_BYTES,
        ge=STREAM_MAX_FRAME_BYTES_MIN,
        le=STREAM_MAX_FRAME_BYTES_MAX,
        description="The most bytes one frame may hold.",
    )
    daemon_safe: bool = Field(
        default=False,
        description=(
            "The statement that no daemon of the service produces what is streamed (a daemon is "
            "shared by every employee). Required true when the service also declares daemons."
        ),
    )

    def version_part(self) -> ServiceStreamDefinition:
        return ServiceStreamDefinition(tools=self.tools, kinds=self.kinds)


def stream_json(
    stream: ServiceStreamDefinition | Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """The stored / hashed form: ``{"tools", "kinds"}`` in the models' JSON, None where no tool
    streams (an empty list is no live view at all)."""
    if stream is None:
        return None
    tools = list(stream["tools"] if isinstance(stream, Mapping) else stream.tools)
    if not tools:
        return None
    kinds = stream["kinds"] if isinstance(stream, Mapping) else stream.kinds
    return {"tools": tools, "kinds": [str(k.value if hasattr(k, "value") else k) for k in kinds]}


def stream_tool_names(stream: Mapping[str, Any] | None) -> list[str]:
    """The tool names a stored ``stream`` names (empty for none or a malformed value)."""
    tools = stream.get("tools") if isinstance(stream, Mapping) else None
    return [t for t in tools if isinstance(t, str)] if isinstance(tools, list) else []


def streaming_tools(
    definition_tools: Iterable[str], overrides: Mapping[str, bool | None]
) -> set[str]:
    """The tools that stream: the definition's ``stream.tools``, minus those the admin switched
    off, plus those the admin switched on. *overrides*: ``service_tool_settings.live_view`` by tool
    name (None = follow the definition). The ONE rule, for the admin response, the export and the
    daemon check."""
    out = set(definition_tools)
    for name, value in overrides.items():
        if value is True:
            out.add(name)
        elif value is False:
            out.discard(name)
    return out
