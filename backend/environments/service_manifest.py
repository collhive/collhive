"""A service's synthesised ``tools/list`` manifest.

The tools are those of the service's **active revision**
(``backend/services/service_revisions.py``): each stored ``{name,
description, input_schema, read_only, destructive}`` becomes one entry with
``annotations.readOnlyHint`` / ``destructiveHint`` and its input schema with
the ``x-collhive-*`` keywords stripped (they describe how CollHive renders a value,
not what the model should send). Persona attachment, security profiles,
``check_tool_access``, the mutating classification and the admin manifest
view all read a server's tools through ``resolve_server_manifest``, so a
service works with them unchanged. No active revision, no tools: the manifest
is ``{"tools": []}``.

Pure (no database). A malformed stored entry (a revision is written only by
the extraction job, but the column is JSON) is skipped, never raised on.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from backend.environments.manifest import (
    SECRET_INPUTS_KEY,
    declared_secret_inputs,
    model_input_schema,
)


def service_manifest(tools: Iterable[Any] | None) -> dict[str, Any]:
    """The manifest of a service whose active revision holds *tools* (None
    or empty: no tools)."""
    entries: list[dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            continue
        schema = tool.get("input_schema")
        secrets = declared_secret_inputs(schema)
        entries.append(
            {
                "name": tool["name"],
                "description": tool.get("description")
                if isinstance(tool.get("description"), str)
                else "",
                "inputSchema": model_input_schema(
                    schema if isinstance(schema, dict) else {"type": "object", "properties": {}}
                ),
                "annotations": {
                    "readOnlyHint": bool(tool.get("read_only")),
                    "destructiveHint": bool(tool.get("destructive")),
                },
                **({SECRET_INPUTS_KEY: secrets} if secrets else {}),
            }
        )
    return {"tools": entries}
