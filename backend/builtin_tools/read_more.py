"""``read_more`` — the one always-on tool.

Not a ``BuiltinTool``: it is not in the registry, the built-in server's
manifest, a persona's attach panel, a security profile or any settings table.
Every tool loop builds it itself (``PersonaSubagent._build_read_more_tool``)
and offers it to the model only in an answer where a tool result was cut. This
module holds what the loop and the admin Built-in tab both need: its
model-facing text and schema, and how the tab describes it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from backend.constants import READ_MORE_TOOL_NAME

READ_MORE_DESCRIPTION = (
    "Read more of a tool result that was cut or replaced by a short note. Two kinds can be "
    "read: a result whose text ends in a '…[N KB cut — call read_more with call=cN to see "
    "the rest]…' marker, and an older result replaced by a note such as 'Output of `tool`, "
    "N KB, already read; call read_more with call=cN to see it again.' Pass that call id "
    "and where to start (characters from the start of the full result, default 0). Each "
    "page is shorter than the limit and ends with the from value of the next page. It "
    "re-reads what the tool already returned; it never runs the tool again."
)

READ_MORE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "call": {
            "type": "string",
            "description": "The call id named in the cut marker, e.g. c1.",
        },
        "from": {
            "type": "integer",
            "minimum": 0,
            "description": "Character offset in the full result to start at (default 0).",
        },
        "length": {
            "type": "integer",
            "minimum": 1,
            "description": "How many characters to read (default: as many as fit).",
        },
    },
    "required": ["call"],
}


@dataclass(frozen=True)
class AlwaysOnToolSpec:
    """A tool listed on the Built-in tab that is not attachable and has no
    settings: what the tab shows (name, description, when it is offered)."""

    name: str
    description: str
    availability: str
    #: The JSON Schema the model sees for the tool.
    input_schema: dict[str, Any]


ALWAYS_ON_TOOLS: tuple[AlwaysOnToolSpec, ...] = (
    AlwaysOnToolSpec(
        name=READ_MORE_TOOL_NAME,
        description=READ_MORE_DESCRIPTION,
        availability="Always on — offered automatically when a tool result was cut or compacted",
        input_schema=READ_MORE_SCHEMA,
    ),
)
