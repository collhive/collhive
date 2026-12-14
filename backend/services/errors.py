"""Domain-error base classes for the service layer.

The service layer must never import or raise ``fastapi.HTTPException`` (or
anything else transport-specific) — that would leak an HTTP concern into
code that's also meant to be called directly by an Admin Control MCP tool
or, eventually, the CLI. Service functions raise these domain errors
instead; each caller (REST handler today, MCP tool later) translates them
into its own transport's error shape at the boundary.

Example (REST adapter translating a service error to HTTP):

    try:
        return await get_automation_block(admin, block_id)
    except NotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
"""

from __future__ import annotations


class ServiceError(Exception):
    """Base class for all service-layer domain errors."""


class NotFoundError(ServiceError):
    """Raised when a requested entity does not exist."""


class ConflictError(ServiceError):
    """Raised when an operation conflicts with existing state.

    E.g. deleting an ``automation_blocks`` row that is still referenced by
    an ``automation_steps`` row (``ON DELETE RESTRICT``) — the pre-refactor
    REST handler pre-checked this and returned 409 rather than letting the
    DB raise an ``IntegrityError``; the service now owns that guard.

    ``detail`` is an optional structured payload (a dict, or anything
    JSON-serializable), for callers whose pre-refactor 409 body was a
    structured object rather than a plain string message — e.g.
    ``backend.services.llm_models.delete_model``'s
    ``ModelDeleteBlockers``, which ``apps/admin``'s ``RemoveModelModal``
    parses field-by-field. Defaults to ``None``, in which case a REST
    adapter falls back to ``str(exc)`` for the response body — every
    pre-existing ``ConflictError`` call site (a plain string message) is
    unaffected.
    """

    def __init__(self, message: str, *, detail: object | None = None) -> None:
        super().__init__(message)
        self.detail = detail


class PreconditionFailedError(ServiceError):
    """Raised when an operation requires state the caller has not established.

    E.g. testing an OAuth-authenticated wrapper operation when the acting
    admin has no connected token for that wrapper — the pre-refactor REST
    handler returned 412 with a structured ``{"error": "not_connected", ...}``
    body. ``detail`` carries that structured payload (anything
    JSON-serializable); a REST adapter puts it on the response verbatim,
    while a non-HTTP caller may just surface ``str(exc)``.
    """

    def __init__(self, message: str, *, detail: object | None = None) -> None:
        super().__init__(message)
        self.detail = detail


class InternalStateError(ServiceError):
    """Raised when state the system itself should have guaranteed is missing
    or corrupt — the caller did nothing wrong and cannot fix it.

    E.g. the seeded ``scheduled`` trigger / ``chat`` delivery automation
    block being absent (the DB seed never ran or was manually deleted), or
    an automation row with no trigger step at all. The pre-refactor REST
    handlers returned 500 for these; a REST adapter translates this error
    to 500 the same way, while a non-HTTP caller just surfaces ``str(exc)``.
    """


class ValidationError(ServiceError):
    """Raised when service-layer input fails business validation.

    Covers cases a Pydantic field/model validator can't reach because they
    need DB state (e.g. ``required_skill_id`` must reference an existing
    row) or the merged EFFECTIVE value of a partial update (e.g. an
    UPDATE's post-patch (kind, subtype) pair or subtype-specific config
    shape — see ``backend.schemas.automations.validate_kind_subtype_pair``
    and friends).

    ``status_code`` is an optional HTTP-status *hint*, not an HTTP
    dependency baked into this class — it exists because the pre-refactor
    REST handlers returned different codes for different validation
    failures under this same domain (400 for a dangling
    ``required_skill_id``, 422 for an invalid config/kind-subtype pair) and
    the REST adapter needs a way to reproduce that exactly. An MCP-tool
    caller is free to ignore it and just surface ``str(exc)``.

    ``detail`` is an optional structured payload for the REST adapter's
    response body (like ``ConflictError.detail``) — e.g. a model setting's
    refusal, ``{code, setting, message}``. ``None`` means the
    message alone; a tool caller keeps surfacing ``str(exc)`` either way.
    """

    def __init__(
        self, message: str, *, status_code: int = 422, detail: object | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail

    @property
    def http_detail(self) -> object:
        """The response body's ``detail``: the structured payload, else the
        message."""
        return self.detail if self.detail is not None else str(self)


class ToolNotTeachableError(ValidationError):
    """A declared tool is outside the teachable set. ``position`` is its
    0-based index in the submitted list, so a caller that must not echo the
    model-supplied tool name (the chat skill tools) can name the
    position instead; the REST message names the tool, as before."""

    def __init__(self, message: str, position: int) -> None:
        super().__init__(message, status_code=422)
        self.position = position


class TooManyRunsInFlightError(ServiceError):
    """Raised by ``backend.automations.manual_run.start_manual_run`` when
    this PROCESS already has ``RUN_CONCURRENCY_LIMIT`` manual/webhook
    automation runs in flight.

    A capacity limit, not a per-automation conflict — distinct from the
    existing ``False`` return ("this automation/instance is already
    running elsewhere", translated to a 409 by every caller): this error
    means "the WHOLE PROCESS is at capacity right now," which every caller
    translates to 429 (a clear, retryable "too many runs in flight, retry"
    rather than a pool-exhaustion traceback surfacing from deep inside
    ``open_held_connection_session``).
    """
