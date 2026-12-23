"""Pydantic schemas for the admin native MCP Servers API (MCP
Servers domain).

Moved out of ``backend/api/admin/mcp_servers.py`` (behavior-preserving
refactor) so the shared service layer (``backend.services.mcp_servers``) and
the REST adapter — and the Admin Control MCP tools
(``backend/admin_agent/tools/mcp_servers.py`` / ``mcp_servers_write.py``) —
can all import them without a circular import. Mirrors
``backend/schemas/llm_models.py``'s shape/structure exactly. Class names are
preserved verbatim from the pre-refactor inline versions (``McpServerCreate``,
``McpServerResponse``, ``McpServerPatch``, ``McpTestResult``,
``ManifestRefreshResult``, ``ToolOut``) so the OpenAPI component names — and
therefore the generated TypeScript types — are byte-identical; this is a
pure move, not a schema-shape change.

Scope note: this covers only the base ``mcp_servers`` table (kind
``native_mcp``, ``base_url`` required). Local MCP servers
(``backend/api/admin/local_mcp_servers.py``) and API wrappers
(``backend/api/admin/api_wrappers.py``) are separate slices with their own
schemas — untouched here.

These schemas are serialised to OpenAPI / TypeScript via the codegen
pipeline: fastapi export-openapi -> packages/types/schema/openapi.json ->
@hey-api/openapi-ts -> packages/types/generated/. Never hand-edit the
generated output — change these Pydantic models instead.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from backend.db.constants import DEFAULT_MCP_CREDENTIAL_HEADER, McpAuthType
from backend.schemas._tool_source_create import RefusesNameField

# RFC 7230 §3.2.6 token grammar — the set of characters a header NAME may
# use. An out-of-grammar (or blank/
# whitespace-only) credential_header was accepted at save time and broke
# EVERY subsequent call to that server with a raw `LocalProtocolError:
# Illegal header name` at the transport layer, visible only as a WARNING
# on the manifest-refresh paths. Validating here turns that into a
# save-time 422 instead.
_HEADER_TOKEN_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def _validate_credential_header(value: str) -> str:
    stripped = value.strip()
    if not stripped or not _HEADER_TOKEN_RE.match(stripped):
        raise ValueError(
            "credential_header must be a valid HTTP header name — letters, digits, "
            "and !#$%&'*+-.^_`|~ only, no spaces (e.g. 'X-Api-Key')"
        )
    return stripped


class McpServerCreate(RefusesNameField):
    # Decision 2026-10-20: display_name is the server's only name
    # (unique, case-insensitive, across every tool source). There is no
    # stored slug, and a stray ``name`` is a 422, not silently ignored.
    display_name: str
    base_url: str
    # Closed set: an unknown value is a 422. None = no auth.
    auth_type: McpAuthType | None = None
    enabled: bool = True
    # static_api_key auth shape — meaningful only when
    # auth_type="static_api_key"; see McpCredentialScope/McpCredentialScheme
    # (backend/db/constants.py). Defaults mirror the DB column defaults, so
    # a caller that only sets auth_type gets the pre-existing equivalent shape
    # (one shared key sent as a Bearer token).
    credential_scope: Literal["shared", "per_user"] = "shared"
    credential_scheme: Literal["bearer", "basic", "header"] = "bearer"
    credential_header: str = DEFAULT_MCP_CREDENTIAL_HEADER
    # OAuth settings — meaningful only when auth_type="oauth".
    # Each is optional: an empty authorize/token URL is discovered from the
    # server (RFC 9728 + RFC 8414) and stored, an empty client ID is obtained
    # by dynamic client registration (RFC 7591) when the server offers it,
    # and empty scopes take the discovered ones. A value given here always
    # wins over discovery. The create is refused (422) when what is missing
    # cannot be discovered or registered.
    oauth_authorize_url: str | None = None
    oauth_token_url: str | None = None
    oauth_scopes: list[str] | None = None
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = None  # write-only

    @field_validator("credential_header")
    @classmethod
    def _check_credential_header(cls, v: str) -> str:
        return _validate_credential_header(v)


class McpServerResponse(BaseModel):
    id: UUID
    display_name: str
    base_url: str | None  # NULL for kind='local' servers
    kind: str
    auth_type: str | None
    enabled: bool
    oauth_authorize_url: str | None = None
    oauth_token_url: str | None = None
    oauth_scopes: list[str] | None = None
    oauth_client_id: str | None = None
    has_oauth_client_secret: bool = False
    # Read-only: where the OAuth settings came from.
    # ``oauth_discovered_fields`` lists which of authorize_url / token_url /
    # scopes / client_id discovery or dynamic client registration supplied
    # (the rest were entered by hand); ``oauth_issuer`` is the authorization
    # server they were discovered from and ``oauth_discovered_at`` when.
    # ``oauth_pkce_s256``: the consent sends a PKCE S256 challenge.
    # ``oauth_token_endpoint_auth_method``: client_secret_post |
    # client_secret_basic | none (a public client, no secret).
    oauth_issuer: str | None = None
    # The RFC 8707 ``resource`` sent on authorize/token requests
    # (a discovered server only; None = nothing is sent).
    oauth_resource: str | None = None
    oauth_discovered_at: datetime | None = None
    oauth_discovered_fields: list[str] = Field(default_factory=list)
    oauth_token_endpoint_auth_method: str = "client_secret_post"
    oauth_pkce_s256: bool = False
    has_static_api_key: bool = False
    # A wrapper using one shared API key with none stored: it cannot be called until an
    # admin sets the key (always False for every other kind and for per-employee keys).
    needs_key: bool = False
    credential_scope: str = "shared"
    credential_scheme: str = "bearer"
    credential_header: str = DEFAULT_MCP_CREDENTIAL_HEADER
    manifest_refreshed_at: datetime | None
    created_at: datetime
    updated_at: datetime
    # The number of tools in a native server's cached manifest;
    # None when it has never been fetched, and always None for a wrapper or
    # local row (their tool lists are not a fetched manifest).
    tool_count: int | None = None
    # The personas attaching this server
    # (``persona_servers``, all tools or a subset).
    persona_count: int = 0

    model_config = {"from_attributes": True}


class McpServerPatch(BaseModel):
    display_name: str | None = None
    base_url: str | None = None
    auth_type: McpAuthType | None = None  # closed set
    oauth_authorize_url: str | None = None
    oauth_token_url: str | None = None
    oauth_scopes: list[str] | None = None
    oauth_client_id: str | None = None
    # static_api_key auth shape — see McpServerCreate above.
    credential_scope: Literal["shared", "per_user"] | None = None
    credential_scheme: Literal["bearer", "basic", "header"] | None = None
    credential_header: str | None = None
    oauth_client_secret: str | None = None  # write-only; empty = keep existing
    static_api_key: str | None = None  # write-only; empty = keep existing

    @field_validator("credential_header")
    @classmethod
    def _check_credential_header(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _validate_credential_header(v)


class McpTestResult(BaseModel):
    reachable: bool
    latency_ms: int | None = None
    tool_count: int | None = None
    error: str | None = None
    # True only when `error` is specifically "this admin has no
    # stored per-user credential for this server" — a distinct,
    # machine-readable marker (alongside the human-readable `error`) the
    # admin UI uses to offer an inline "store your own credential"
    # affordance instead of just showing the failure text.
    needs_admin_credential: bool = False
    # True only when `error` is "this admin has no usable OAuth
    # token for this OAuth server" — the admin UI offers "Connect your
    # account" (the existing OAuth consent flow), then retries.
    needs_admin_oauth_connect: bool = False


OAuthRefusalCode = Literal[
    "oauth_discovery_failed",
    "oauth_internal_address",
    "oauth_https_required",
    "oauth_no_registration",
    "oauth_registration_failed",
    "oauth_no_supported_auth_method",
    "oauth_public_url_missing",
    "oauth_client_secret_required",
    "oauth_issuer_changed",
    "oauth_public_client_not_allowed",
    "oauth_not_discovered",
    "oauth_conflict",
]

OAuthFormField = Literal["authorize_url", "token_url", "client_id", "client_secret", "scopes"]


class McpOAuthRefusal(BaseModel):
    """A refused OAuth save or Re-discover — the error body's
    ``detail``, in the ``{code, <where>, message}`` shape of the model
    setting refusals and ``McpAuthSkipDetail``. ``code`` is a closed
    set the admin form maps on (never the English ``message``); ``field`` is
    the OAuth form field it concerns, or None for the form as a whole."""

    code: OAuthRefusalCode
    field: OAuthFormField | None = None
    message: str


class McpOAuthRefusedResponse(BaseModel):
    """The error body of a refused MCP server create, patch or Re-discover:
    a ``McpOAuthRefusal`` for an OAuth refusal; the reason text
    for any other refusal; FastAPI's list for a request that fails schema
    validation."""

    detail: McpOAuthRefusal | str | list[dict[str, Any]]


class OAuthFieldChange(BaseModel):
    """One discovered OAuth value a Re-discover changed."""

    field: Literal[
        "authorize_url", "token_url", "scopes", "client_id", "issuer", "resource", "pkce_s256"
    ]
    old: str | list[str] | bool | None = None
    new: str | list[str] | bool | None = None


class OAuthRediscoverResult(BaseModel):
    """``POST /api/admin/tools/mcp-servers/{id}/rediscover-oauth``.

    Discovery re-ran; only values discovery supplied were updated — a value
    the admin entered by hand is never touched. ``changes`` lists what
    changed (empty when nothing did); ``client_registered`` is true when a
    new client was registered because the authorization server changed;
    ``tokens_invalidated`` is true when every stored token for the server
    was deleted (scopes, issuer, token endpoint or client changed — each
    user connects again on next use)."""

    server: McpServerResponse
    changes: list[OAuthFieldChange] = Field(default_factory=list)
    client_registered: bool = False
    tokens_invalidated: bool = False


# The machine-readable code on a manifest refresh refused
# because the acting admin has no usable OAuth token for the server.
NEEDS_ADMIN_OAUTH_CONNECT = "needs_admin_oauth_connect"


class McpAuthSkipDetail(BaseModel):
    """A manifest refresh refused until the admin connects their own account
    to this OAuth server — the 400 body's ``detail``. Every
    other refusal of that endpoint keeps a plain string ``detail``."""

    code: Literal["needs_admin_oauth_connect"]
    message: str


class McpRefreshRefusedResponse(BaseModel):
    """The refresh endpoint's 400 body: a ``McpAuthSkipDetail`` when the
    admin must connect their account, else the reason text."""

    detail: McpAuthSkipDetail | str


class McpOAuthConnectStart(BaseModel):
    """Starts the calling admin's own OAuth consent for one server:
    the same authorize URL and ``state`` the chat's ``needs_consent``
    frame carries. The IdP redirects to the same
    ``/api/oauth/mcp/{server_id}/callback``, which posts
    ``collhive-oauth-callback`` with a one-time ``claim_handle`` to the opener;
    the admin portal claims it (``POST /api/oauth/consents/claim``) and the
    token is stored as the admin's own ``oauth_tokens`` row."""

    authorize_url: str
    state: str


class ToolSkillRef(BaseModel):
    """A shared skill declaring one of a server's tools (``skill_tools``).

    One shape for both places that name them: a tool a manifest refresh
    removed while in use (``RemovedToolInUse.skills``) and a
    tool's "Used by" in the admin tool listing (``ToolOut.used_by``).
    Personal skills are never listed.
    """

    skill_id: UUID
    display_name: str


class ToolPersonaRef(BaseModel):
    """A shared persona attaching a tool — by
    following the server's whole manifest (``tool_names`` NULL) or by naming
    it. ``ToolOut.attached_by``: a sibling of ``used_by`` rather than a
    second kind inside ``ToolSkillRef``, which the refresh report's
    ``RemovedToolInUse.skills`` also uses."""

    persona_id: UUID
    name: str


class RemovedToolProfileRef(BaseModel):
    """A security profile whose tool entry names a tool the refresh removed
    — an allow entry now allows nothing, a deny entry is inert
    until the tool comes back."""

    profile_id: UUID
    name: str
    effect: Literal["allow", "deny"]


class RemovedToolInUse(BaseModel):
    """A tool the previous manifest listed, the refreshed one does not, and
    something still uses. Personal skills are never listed."""

    mcp_tool: str
    skills: list[ToolSkillRef] = Field(default_factory=list)
    profiles: list[RemovedToolProfileRef] = Field(default_factory=list)


class ManifestRefreshResult(BaseModel):
    tool_count: int
    manifest_refreshed_at: datetime
    reclassified_count: int = 0
    # The manifest is still replaced; this only reports which
    # removed tools were in use. Empty on a first fetch.
    removed_tools_in_use: list[RemovedToolInUse] = Field(default_factory=list)


class ToolOut(BaseModel):
    name: str
    description: str | None = None
    input_schema: dict | None = None
    # The tool's OWN inferred classification (no skill
    # context — the same read-only-vs-mutating inference
    # backend.mcp_client.mutating.infer_mutating applies at dispatch: HTTP method
    # for a wrapper, MCP readOnlyHint/destructiveHint annotations for a
    # native_mcp/local server). False = read-only, True = mutating, None =
    # unclassified (unknown method/no annotations). Lets the admin skill
    # editor show a resolved classification for a candidate tool BEFORE it
    # is declared on any skill (a skill's own per-declaration `mutating`
    # override, once declared, wins over this — see DeclaredTool).
    mutating: bool | None = None
    # The shared skills declaring this (server, tool) pair,
    # sorted by display name. Personal skills are never listed or counted.
    used_by: list[ToolSkillRef] = Field(default_factory=list)
    # The shared personas attaching this tool
    # (``persona_servers``), sorted by name.
    attached_by: list[ToolPersonaRef] = Field(default_factory=list)
    # The tool's own "Ask before running" setting (``default`` = no
    # row, follows the workspace setting), whether it is classified
    # destructive (MCP ``destructiveHint``, an HTTP DELETE operation, a
    # built-in / environment / service tool's own flag), and whether a call
    # asks the employee first under the settings as they are now
    # (``asks_reason`` says whether the tool's own setting or the workspace
    # default decided; ``mutating`` above is the classification the default
    # reads, unclassified included).
    ask_mode: Literal["default", "ask", "dont_ask"] = "default"
    destructive: bool = False
    asks: bool = False
    asks_reason: Literal["tool", "workspace"] = "workspace"


class ToolAskModeIn(BaseModel):
    """Body of ``PUT /api/admin/tools/mcp-servers/{id}/tools/{tool}/ask``."""

    mode: Literal["default", "ask", "dont_ask"]


class ToolAskModeOut(BaseModel):
    """Result of setting a tool's own "Ask before running"."""

    mcp_server_id: UUID
    tool: str
    previous: Literal["default", "ask", "dont_ask"]
    mode: Literal["default", "ask", "dont_ask"]


class McpServerManifest(BaseModel):
    """A server's manifest as stored, for the admin raw-JSON view.

    ``manifest`` is ``tools/list``-shaped: a native server's cached
    ``capability_manifest``, a wrapper's manifest synthesised from its
    operations, or a local server's declared manifest — ``None`` when there
    is none (a native server never fetched). Typed as any JSON value, not a
    dict: ``fetch_manifest`` validates what it stores, but a
    manifest stored before that, or a local server's declared one, can still
    be any JSON, and this view shows what is stored, malformed or not.
    """

    manifest: Any = None
    manifest_refreshed_at: datetime | None = None
