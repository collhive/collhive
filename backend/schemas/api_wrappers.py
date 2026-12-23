"""Pydantic schemas for the admin API Wrappers domain — read slice
(API Wrappers domain).

Moved out of ``backend/api/admin/api_wrappers.py`` (behavior-preserving —
class names/fields preserved verbatim so the OpenAPI component names, and
therefore the generated TypeScript types, are byte-identical; this is a pure
move, not a schema-shape change), mirroring
``backend/schemas/mcp_servers.py``'s convention: schemas live here so the
shared service layer (``backend.services.api_wrappers``) and the REST
adapter — and the read-only Admin Control tools
(``backend/admin_agent/tools/api_wrappers.py``) — can all import them
without a circular import.

Originally only the **read-path** schemas moved here (``WrapperResponse``
and its two nested types); a later change moved the write-path schemas
(``WrapperCreate``, ``WrapperPatch``, ``TestRunRequest``/``TestRunResponse``)
here too so the wrapper write/test service functions
(``backend.services.api_wrappers``) can accept/build them without importing
the router. The wrapper *builder* surface is still deliberately NOT exposed
as Admin Control tools (scope note: create/update/delete, the
operations editor, AI discovery, per-op testing are a rich UI flow, not a
tool) — moving the schemas changes nothing about that. The two discovery
request schemas (``DiscoverRequest``, ``SingleOpDiscoverRequest``) stay
inline in ``backend/api/admin/api_wrappers.py`` — the discovery services
take plain parameters, so nothing outside the router needs those shapes.

Secret-safety note: ``WrapperResponse.token_injection`` is injection
*config* (e.g. ``{"type": "header", "name": ..., "value_template": ...}``)
consumed by ``backend/api_wrappers/{http,cli}_transport.py`` to build a
request — never the raw OAuth token itself (that lives encrypted in
``oauth_tokens``, resolved only at dispatch time via
``backend.identity.tokens.get_or_refresh_token``). ``base_config`` likewise
carries only non-secret dispatch config (``base_url`` / ``binary_path``).
Neither field, nor any other field on this schema, ever carries a raw
credential.

These schemas are serialised to OpenAPI / TypeScript via the codegen
pipeline: fastapi export-openapi -> packages/types/schema/openapi.json ->
@hey-api/openapi-ts -> packages/types/generated/. Never hand-edit the
generated output — change these Pydantic models instead.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, field_validator, model_validator

from backend.db.constants import McpAuthType, WrapperTransport
from backend.schemas._tool_source_create import RefusesNameField


def validate_operations(ops: list[dict[str, Any]], transport: str | None = None) -> None:
    """Shape-validate a wrapper's operations list (moved verbatim from the router).

    Raises ``ValueError`` (surfaced by Pydantic as a 422) on a missing/blank
    operation name, a non-object ``response_shape``, a duplicate name, or —
    for HTTP transport — a missing ``path``.
    """
    names: list[str] = []
    for op in ops:
        name = op.get("name")
        if not name or not isinstance(name, str):
            raise ValueError("Each operation must have a non-empty string 'name'.")
        names.append(name)
        rs = op.get("response_shape")
        if rs is not None and not isinstance(rs, dict):
            raise ValueError(
                f"Operation '{name}': response_shape must be a JSON object or null,"
                f" got {type(rs).__name__}."
            )
    seen: set[str] = set()
    for n in names:
        if n in seen:
            raise ValueError(
                f"Duplicate operation name '{n}' — names must be unique within a wrapper."
            )
        seen.add(n)
    if transport == WrapperTransport.HTTP:
        for op in ops:
            path = op.get("path")
            if not path or not isinstance(path, str):
                raise ValueError(
                    f"Operation '{op.get('name')}': HTTP operations require a non-empty 'path'."
                )


class LatestTestResult(BaseModel):
    status: str
    tested_at: datetime
    latency_ms: int | None
    is_stale: bool
    error_message: str | None = None


class TestSummary(BaseModel):
    total_operations: int
    green: int
    red: int
    stale: int
    untested: int


class WrapperResponse(BaseModel):
    id: UUID
    mcp_server_id: UUID
    display_name: str
    transport: str
    base_config: dict[str, Any]
    token_injection: dict[str, Any]
    auth_type: str | None
    # ``auth_type="static_api_key"`` only: whose key is sent. ``shared`` = one key for
    # everyone (stored on the server, write-only: ``has_static_api_key`` says only
    # whether one is set); ``per_user`` = each employee enters their own.
    credential_scope: str = "shared"
    has_static_api_key: bool = False
    # A shared-key wrapper with no key stored: it cannot be called until an admin sets one.
    needs_key: bool = False
    # Key auth saved before key auth was supported, with a token template that has no place
    # for the key: its calls are refused until the template is fixed.
    key_no_place: bool = False
    operations: list[dict[str, Any]]
    cli_extra_env: dict[str, str] | None
    enabled: bool
    created_at: datetime
    updated_at: datetime
    # Populated on GET /{id} only; None on list endpoint.
    latest_test_results: dict[str, LatestTestResult] | None = None
    # Populated on list endpoint; None on GET /{id}.
    test_summary: TestSummary | None = None


class WrapperCreate(RefusesNameField):
    # display_name is the only name; a stray ``name`` is a 422.
    display_name: str
    transport: str
    base_config: dict[str, Any]
    token_injection: dict[str, Any]
    # Closed set: an unknown value is a 422.
    auth_type: McpAuthType | None = McpAuthType.OAUTH
    # ``static_api_key`` only. The key goes where ``token_injection`` says (a header
    # template for HTTP, an environment variable for a command), never to
    # ``credential_header``/``credential_scheme``. Write-only; per-user takes no shared key.
    credential_scope: Literal["shared", "per_user"] = "shared"
    static_api_key: str | None = None
    operations: list[dict[str, Any]] = []
    cli_extra_env: dict[str, str] | None = None
    enabled: bool = True

    @model_validator(mode="after")
    def validate_operations(self) -> WrapperCreate:
        validate_operations(self.operations, self.transport)
        return self


class WrapperPatch(BaseModel):
    display_name: str | None = None
    transport: str | None = None
    base_config: dict[str, Any] | None = None
    token_injection: dict[str, Any] | None = None
    auth_type: McpAuthType | None = None  # closed set
    credential_scope: Literal["shared", "per_user"] | None = None
    static_api_key: str | None = None  # write-only; empty = keep existing
    operations: list[dict[str, Any]] | None = None
    cli_extra_env: dict[str, str] | None = None
    enabled: bool | None = None

    @field_validator("operations", mode="before")
    @classmethod
    def validate_operations(cls, v: Any) -> Any:
        if v is not None:
            validate_operations(v)
        return v


class TestRunRequest(BaseModel):
    arguments: dict[str, Any] = {}


class TestRunResponse(BaseModel):
    status: str
    latency_ms: int
    response_preview: str | None
    truncated: bool
    error_message: str | None
    tested_at: datetime
