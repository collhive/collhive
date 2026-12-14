"""Export the FastAPI OpenAPI schema to packages/types/schema/openapi.json."""

import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend.env import load_backend_env  # noqa: E402

load_backend_env()

from pydantic import TypeAdapter  # noqa: E402

from backend.admin_agent.actions import (  # noqa: E402
    AgentAction,
    FocusElement,
    HighlightElement,
    NavigateTo,
    OpenDrawer,
    PrefillField,
)
from backend.admin_agent.agent import AdminAgentResponse  # noqa: E402
from backend.api.schemas.chat import (  # noqa: E402
    ChatFrame,
    ChatIncomingMessage,
    StopFrame,
    ToolConfirmReply,
    ToolLimitReply,
    UserChoiceReply,
    WatchFrame,
)
from backend.api.schemas.trace_payloads import (  # noqa: E402
    ClarificationRequestedPayload,
    ErrorPayload,
    IdentityProxiedPayload,
    PersonaConsultedPayload,
    RbacCheckPayload,
    RbacDeniedPayload,
    ResponseSynthesizedPayload,
    RoutedPayload,
    SkillSelectedPayload,
    ToolCalledPayload,
    ToolConfirmPayload,
    ToolLimitPausedPayload,
    ToolResultPayload,
    ToolSelectedPayload,
    UserChoicePayload,
)
from backend.main import create_app  # noqa: E402

# ---------------------------------------------------------------------------
# FastAPI-generated schema (covers all routed endpoints)
# ---------------------------------------------------------------------------

app = create_app()
schema = app.openapi()

# ---------------------------------------------------------------------------
# Inject extra schemas — types used over WebSocket / SSE that have no route
# ---------------------------------------------------------------------------

_REF_TEMPLATE = "#/components/schemas/{model}"

_extra_models: list[type] = [
    AdminAgentResponse,
    NavigateTo,
    HighlightElement,
    OpenDrawer,
    PrefillField,
    FocusElement,
    ChatIncomingMessage,
    ToolLimitReply,
    ToolConfirmReply,
    UserChoiceReply,
    StopFrame,
    WatchFrame,
    RoutedPayload,
    ClarificationRequestedPayload,
    RbacCheckPayload,
    RbacDeniedPayload,
    SkillSelectedPayload,
    ToolSelectedPayload,
    IdentityProxiedPayload,
    ToolCalledPayload,
    ToolResultPayload,
    ResponseSynthesizedPayload,
    ErrorPayload,
    PersonaConsultedPayload,
    ToolLimitPausedPayload,
    UserChoicePayload,
    ToolConfirmPayload,
]

_extra_unions: list[tuple[str, Any]] = [
    ("AgentAction", AgentAction),
    ("ChatFrame", ChatFrame),
]

components = schema.setdefault("components", {})
schemas_section = components.setdefault("schemas", {})


def _inject(name: str, type_: Any) -> None:
    adapter = TypeAdapter(type_)
    model_schema = adapter.json_schema(ref_template=_REF_TEMPLATE, mode="serialization")
    defs = model_schema.pop("$defs", {})
    schemas_section.update(defs)
    schemas_section[name] = model_schema


for model_cls in _extra_models:
    _inject(model_cls.__name__, model_cls)

for union_name, union_type in _extra_unions:
    _inject(union_name, union_type)

# ---------------------------------------------------------------------------

out = Path(__file__).parent.parent / "packages" / "types" / "schema" / "openapi.json"
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps(schema, indent=2) + "\n")

num_paths = len(schema.get("paths", {}))
num_schemas = len(schema.get("components", {}).get("schemas", {}))
print(f"Wrote {num_paths} paths and {num_schemas} schemas to {out}")
