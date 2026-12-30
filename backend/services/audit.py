"""Service layer for the admin audit read surfaces.

Two read-only jobs over the append-only governance tables, both moved
behaviour-preserving out of ``backend/api/admin/``:

- **Log listings** (from ``audit.py``): tool calls, per-call trace events,
  admin actions (+ their resolutions), and OAuth events — including the
  display-name outerjoins that resolve ``user_id``/``admin_user_id`` to an
  email + display name for the Audit Logs viewer.
- **Stats Explorer** (from ``audit_stats.py``): the allowlist
  registry of fixed SQLAlchemy expressions and the query assembler. The
  registry is the SAFETY CORE of every metric, dimension, filter field
  and operator maps to a fixed server-side expression; no raw or interpolated
  SQL is ever constructed, and filter values are always bound parameters. It
  moved here VERBATIM; do not reshape it. Source table: ``audit_tool_calls``
  ONLY.

Everything above this point is a read — nothing in that part of the module
writes, flushes, or commits.

**Insert primitives, below the read section:** the ORM row
construction for the four ``backend/telemetry/writer.py`` fire-and-forget
writers — ``insert_audit_tool_call_step``, ``insert_audit_event``,
``insert_trace_event``, ``insert_admin_action``. Moved VERBATIM out of
``backend/telemetry/writer.py``'s private ``_insert_*`` functions, including
their ``AsyncSessionLocal`` usage and their exact ``except Exception:
logger.exception(...)`` swallow-and-log contract — this is
security-critical, not incidental, and must not be "improved" or given a
new failure mode. One bug found the concrete way this bites: pydantic-ai
2.x's ``RunUsage.cost: Decimal | None`` reached ``token_usage`` (JSONB) via
a bare ``dataclasses.asdict(result.usage)`` at six call sites in
``backend/agents/llm.py``, and a ``Decimal`` isn't JSON-serializable — the
insert would raise, this ``except Exception`` swallows it, the turn still
succeeds for the user, and the ``audit_tool_calls`` row for it silently
never exists: an append-only audit log failing OPEN, on every priced-model
turn. **This is fixed**: every one of those six call
sites now goes through ``_usage_to_jsonable``/``_coerce_decimals`` (a
``Decimal``-coercing chokepoint in ``backend/agents/llm.py``) before the
dict reaches this module, so the ``Decimal`` never reaches ``json.dumps`` in
the first place — the 1.x hold that used to make the bug merely unreachable
(``pyproject.toml``'s former ``pydantic-ai<2`` pin) is lifted, and
pydantic-ai is now floored at ``>=2.40.0``. The swallow-and-log contract
here is UNCHANGED by that fix and remains not a substitute for it: a
regression at the chokepoint (or a new write site that bypasses it) would
still fail silently through this exact path — see
``backend/tests/unit/test_llm_call_hygiene.py``'s source-scanning guards for
what actually keeps that from happening unnoticed.

These deliberately do NOT use the ``backend.services._session`` seam that
every read function above uses. That seam resolves the AMBIENT session for
the calling request/test (so a service call joins the caller's transaction);
these four are fire-and-forget (``asyncio.create_task`` in ``writer.py``) and
routinely outlive the coroutine that scheduled them, so they need a
genuinely INDEPENDENT session — exactly what calling ``AsyncSessionLocal()``
directly gives, mirroring production (where the caller's request-scoped
session and the writer's own session are two different connections) and
tests (``backend/tests/integration/conftest.py``'s ``patch_writer_session``
patches ``AsyncSessionLocal`` on THIS module now, giving each insert a fresh
engine/connection rather than joining the calling test's rolled-back
transaction — see that fixture's docstring).

``backend/telemetry/writer.py`` imports these four under their original
private names (``as _insert_audit_event`` etc.) so its own public
``write_*`` functions, and every existing test that imports/patches
``backend.telemetry.writer._insert_*`` directly, keep working unchanged —
only the ORM row construction physically moved; the writer facade's public
surface did not.

Transport-agnostic per the service contract: the READ functions above raise
``NotFoundError``/``ValidationError`` (with the pre-refactor status-code
hint), never ``HTTPException``. The INSERT primitives below raise nothing —
they catch and log, exactly as they did in ``writer.py``.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Integer,
    Numeric,
    and_,
    any_,
    bindparam,
    case,
    cast,
    column,
    func,
    or_,
    select,
    true,
    tuple_,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import aliased

from backend.constants import (
    AUDIT_SEARCH_DEFAULT_DAYS,
    AUDIT_SEARCH_DEFAULT_LIMIT,
    AUDIT_SEARCH_MAX_LIMIT,
    AUDIT_SEARCH_MAX_Q_LENGTH,
    AUDIT_SEARCH_MAX_RANGE_DAYS,
    AUDIT_SEARCH_MIN_Q_LENGTH,
    AUDIT_SEARCH_TIMEOUT_MS,
    PROMPT_IMPROVEMENT_AUDIT_LABEL,
    STATS_MAX_ROWS,
    STATS_MAX_TIME_RANGE_DAYS,
)
from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    AuditStatus,
    AuditStepStatus,
    TraceEventType,
)
from backend.db.models.configuration import McpServer
from backend.db.models.governance import (
    AdminAction,
    AdminActionResolution,
    AgentTraceEvent,
    AuditEvent,
    AuditOauthEvent,
    AuditToolCallStep,
)
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel
from backend.db.session import AsyncSessionLocal
from backend.schemas.audit import (
    AdminActionResolutionResponse,
    AdminActionResponse,
    AuditEventPage,
    AuditEventResponse,
    AuditUsageCost,
    OauthEventResponse,
    TraceEventResponse,
)
from backend.schemas.audit_stats import (
    StatDimension,
    StatFilterOp,
    StatMetric,
    StatsFilter,
    StatsQuery,
    StatsResult,
)
from backend.services._session import session
from backend.services.errors import NotFoundError, ValidationError
from backend.services.usage_cost import snapshot_of

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Log listings (Audit Logs viewer)
# ---------------------------------------------------------------------------


def _escape_like(text: str) -> str:
    """Escape ``\\``, ``%`` and ``_`` so a search term matches literally."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _encode_audit_cursor(timestamp: datetime, event_id: UUID) -> str:
    raw = f"{timestamp.isoformat()}|{event_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_audit_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        ts_text, id_text = base64.urlsafe_b64decode(padded.encode()).decode().split("|")
        return _as_utc(datetime.fromisoformat(ts_text)), UUID(id_text)
    except (ValueError, OverflowError, UnicodeDecodeError) as exc:
        raise ValidationError("Invalid cursor", status_code=422) from exc


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _resolve_audit_window(
    time_from: datetime | None, time_to: datetime | None
) -> tuple[datetime, datetime]:
    """The ``[from, to)`` range of an audit search: ``to`` defaults
    to now, ``from`` to ``to`` minus ``AUDIT_SEARCH_DEFAULT_DAYS``; a range wider
    than ``AUDIT_SEARCH_MAX_RANGE_DAYS`` or with ``from`` after ``to`` is a 422,
    and so is a date the calendar or the database cannot hold."""
    try:
        end = _as_utc(time_to) if time_to is not None else datetime.now(UTC)
        start = (
            _as_utc(time_from)
            if time_from is not None
            else end - timedelta(days=AUDIT_SEARCH_DEFAULT_DAYS)
        )
        too_wide = end - start > timedelta(days=AUDIT_SEARCH_MAX_RANGE_DAYS)
    except (OverflowError, ValueError) as exc:
        raise ValidationError("'from' or 'to' is out of range", status_code=422) from exc
    if start > end:
        raise ValidationError("'from' must not be after 'to'", status_code=422)
    if too_wide:
        raise ValidationError(
            f"The date range is limited to {AUDIT_SEARCH_MAX_RANGE_DAYS} days; "
            "narrow 'from' and 'to'",
            status_code=422,
        )
    return start, end


def _clean_search_term(q: str | None) -> str:
    """The trimmed ``q``, or "" for none; 422 on a NUL byte or fewer than
    ``AUDIT_SEARCH_MIN_Q_LENGTH`` characters (no trigram to use)."""
    term = (q or "").strip()
    if "\x00" in term:
        raise ValidationError("The search contains an invalid character", status_code=422)
    if term and len(term) < AUDIT_SEARCH_MIN_Q_LENGTH:
        raise ValidationError(
            f"Search needs at least {AUDIT_SEARCH_MIN_Q_LENGTH} characters", status_code=422
        )
    if len(term) > AUDIT_SEARCH_MAX_Q_LENGTH:
        raise ValidationError(
            f"Search is limited to {AUDIT_SEARCH_MAX_Q_LENGTH} characters", status_code=422
        )
    return term


def _is_query_canceled(exc: DBAPIError) -> bool:
    """Whether the database cancelled the statement (``statement_timeout``,
    SQLSTATE 57014)."""
    orig = exc.orig
    for candidate in (orig, getattr(orig, "__cause__", None)):
        if (
            getattr(candidate, "sqlstate", None) == "57014"
            or getattr(candidate, "pgcode", None) == "57014"
        ):
            return True
    return False


async def list_audit_events(
    *,
    q: str | None = None,
    status: str | None = None,
    user_id: UUID | None = None,
    mcp_server_id: UUID | None = None,
    time_from: datetime | None = None,
    time_to: datetime | None = None,
    limit: int = AUDIT_SEARCH_DEFAULT_LIMIT,
    cursor: str | None = None,
) -> AuditEventPage:
    """Search the employee tool calls, newest first, one keyset page at a time.

    ``q`` is a case-insensitive substring over NAMES only: the
    user's email and display name, the skill name, the tool name and the server
    name (current display name, else the one recorded at the call, so a deleted
    server is found by its recorded name). ``arguments`` and
    ``response_summary`` are never searched. Read-only.

    The name matches are written so the planner can answer them from indexes
    (migration 0164): user and server names are resolved to ids first (two
    small-table reads), then ORed with the trigram-indexed ``mcp_tool`` /
    ``skill_name`` / recorded ``mcp_server`` columns. The whole search runs under
    ``AUDIT_SEARCH_TIMEOUT_MS``; past it, a 422.
    """
    start, end = _resolve_audit_window(time_from, time_to)
    term = _clean_search_term(q)
    limit = max(1, min(limit, AUDIT_SEARCH_MAX_LIMIT))
    after = _decode_audit_cursor(cursor) if cursor else None
    try:
        async with session() as db:
            await db.execute(
                select(
                    func.set_config("statement_timeout", str(AUDIT_SEARCH_TIMEOUT_MS), True),
                    # asyncpg prepares and caches statements per connection; from the sixth run
                    # of one shape Postgres may choose a generic plan, which cannot see the
                    # ILIKE pattern or the id array and falls back to walking the window by
                    # timestamp (seconds at 1M rows). Custom plans keep the indexes in play.
                    func.set_config("plan_cache_mode", "force_custom_plan", True),
                )
            )
            EventUser = aliased(User)
            stmt = (
                select(AuditEvent, EventUser.email, EventUser.display_name, McpServer.display_name)
                .outerjoin(EventUser, AuditEvent.user_id == EventUser.id)
                .outerjoin(McpServer, AuditEvent.mcp_server_id == McpServer.id)
                .where(AuditEvent.timestamp >= start, AuditEvent.timestamp < end)
            )
            if status is not None:
                stmt = stmt.where(AuditEvent.status == status)
            if user_id is not None:
                stmt = stmt.where(AuditEvent.user_id == user_id)
            if mcp_server_id is not None:
                stmt = stmt.where(AuditEvent.mcp_server_id == mcp_server_id)
            if term:
                pattern = f"%{_escape_like(term)}%"
                user_ids = (
                    (
                        await db.execute(
                            select(User.id).where(
                                or_(
                                    User.email.ilike(pattern, escape="\\"),
                                    User.display_name.ilike(pattern, escape="\\"),
                                )
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                server_ids = (
                    (
                        await db.execute(
                            select(McpServer.id).where(
                                McpServer.display_name.ilike(pattern, escape="\\")
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                branches = [
                    AuditEvent.mcp_tool.ilike(pattern, escape="\\"),
                    AuditEvent.skill_name.ilike(pattern, escape="\\"),
                    # A deleted server (id NULL) is found by the name recorded at the call.
                    and_(
                        AuditEvent.mcp_server_id.is_(None),
                        AuditEvent.mcp_server.ilike(pattern, escape="\\"),
                    ),
                ]
                if user_ids:
                    branches.append(AuditEvent.user_id == any_(_uuid_array(user_ids)))
                if server_ids:
                    branches.append(AuditEvent.mcp_server_id == any_(_uuid_array(server_ids)))
                stmt = stmt.where(or_(*branches))
            if after is not None:
                stmt = stmt.where(tuple_(AuditEvent.timestamp, AuditEvent.id) < tuple_(*after))
            result = await db.execute(
                stmt.order_by(AuditEvent.timestamp.desc(), AuditEvent.id.desc()).limit(limit + 1)
            )
            rows = result.all()
    except DBAPIError as exc:
        if _is_query_canceled(exc):
            raise ValidationError(
                "This search took too long. Narrow the dates or the search.", status_code=422
            ) from exc
        raise
    has_more = len(rows) > limit
    rows = rows[:limit]
    items = []
    model_names = await _model_names([event for event, *_ in rows])
    for event, email, display_name, server_label in rows:
        resp = _event_response(event, model_names)
        resp.user_email = email
        resp.user_display_name = display_name
        if server_label is not None:
            # The CURRENT display name; the recorded text
            # stays for a deleted server or a row that matched nothing.
            resp.mcp_server = server_label
        items.append(resp)
    next_cursor = _encode_audit_cursor(rows[-1][0].timestamp, rows[-1][0].id) if has_more else None
    return AuditEventPage(items=items, next_cursor=next_cursor)


def _event_response(event: AuditEvent, model_names: dict[UUID, str]) -> AuditEventResponse:
    """The read model of one audit row: its columns, the stored cost snapshot as one
    object, and the models' display names (an unknown id reads as the id)."""
    resp = AuditEventResponse.model_validate(event)
    if event.cost_usd is not None:
        resp.usage_cost = AuditUsageCost(
            cost_usd=str(event.cost_usd),
            partial=bool(event.cost_partial),
            details=event.cost_details,
        )
    for model_id, attr in (
        (event.supervisor_model_id, "supervisor_model_name"),
        (event.subagent_model_id, "subagent_model_name"),
    ):
        if model_id is not None:
            setattr(resp, attr, model_names.get(model_id, str(model_id)))
    return resp


async def _model_names(events: Sequence[AuditEvent], db: Any = None) -> dict[UUID, str]:
    """Display names of the models *events* name (one query; empty when none)."""
    ids = {m for e in events for m in (e.supervisor_model_id, e.subagent_model_id) if m is not None}
    if not ids:
        return {}
    if db is None:
        async with session() as own:
            return await _model_names(events, own)
    rows = await db.execute(select(LlmModel.id, LlmModel.display_name).where(LlmModel.id.in_(ids)))
    return {model_id: name for model_id, name in rows.all()}


def _uuid_array(ids: Sequence[UUID]) -> Any:
    return bindparam(None, list(ids), type_=ARRAY(PG_UUID(as_uuid=True)))


async def get_audit_event(event_id: UUID) -> AuditEventResponse:
    async with session() as db:
        event = await db.get(AuditEvent, event_id)
        if event is None:
            raise NotFoundError("Audit event not found")
        resp = _event_response(event, await _model_names([event], db))
        if event.mcp_server_id is not None:
            label = await db.scalar(
                select(McpServer.display_name).where(McpServer.id == event.mcp_server_id)
            )
            if label is not None:
                resp.mcp_server = label
        return resp


async def list_trace_events(event_id: UUID) -> list[TraceEventResponse]:
    async with session() as db:
        result = await db.execute(
            select(AgentTraceEvent)
            .where(AgentTraceEvent.audit_event_id == event_id)
            .order_by(AgentTraceEvent.sequence)
        )
        return [TraceEventResponse.model_validate(e) for e in result.scalars().all()]


#: How the audit shows a row the system wrote itself (an automatic publish).
SYSTEM_ACTOR_LABEL = "CollHive (automatic)"


async def list_admin_actions(*, limit: int = 100) -> list[AdminActionResponse]:
    async with session() as db:
        ActingAdmin = aliased(User)
        result = await db.execute(
            select(AdminAction, ActingAdmin.email, ActingAdmin.display_name)
            .outerjoin(ActingAdmin, AdminAction.admin_user_id == ActingAdmin.id)
            .order_by(AdminAction.timestamp.desc())
            .limit(limit)
        )
        rows = result.all()
        actions = [row[0] for row in rows]

        action_ids = [a.id for a in actions]
        if action_ids:
            res_result = await db.execute(
                select(AdminActionResolution).where(AdminActionResolution.action_id.in_(action_ids))
            )
            resolutions = {r.action_id: r for r in res_result.scalars().all()}
        else:
            resolutions = {}

        out = []
        for action, email, display_name in rows:
            resp = AdminActionResponse.model_validate(action)
            resp.admin_user_email = email
            resp.admin_user_display_name = display_name
            if action.admin_user_id is None:
                resp.automatic = True
                resp.admin_user_display_name = SYSTEM_ACTOR_LABEL
            res = resolutions.get(action.id)
            if res:
                resp.resolution = AdminActionResolutionResponse.model_validate(res)
            out.append(resp)
        return out


async def get_admin_action(action_id: UUID) -> AdminActionResponse:
    async with session() as db:
        action = await db.get(AdminAction, action_id)
        if action is None:
            raise NotFoundError("Admin action not found")

        resp = AdminActionResponse.model_validate(action)
        if action.admin_user_id is None:
            resp.automatic = True
            resp.admin_user_display_name = SYSTEM_ACTOR_LABEL
        res_result = await db.execute(
            select(AdminActionResolution).where(AdminActionResolution.action_id == action_id)
        )
        res = res_result.scalar_one_or_none()
        if res:
            resp.resolution = AdminActionResolutionResponse.model_validate(res)
        return resp


async def list_oauth_events(
    *, event_type: str | None = None, limit: int = 100
) -> list[OauthEventResponse]:
    async with session() as db:
        OauthUser = aliased(User)
        q = (
            select(AuditOauthEvent, OauthUser.email, OauthUser.display_name, McpServer.display_name)
            .outerjoin(OauthUser, AuditOauthEvent.user_id == OauthUser.id)
            .outerjoin(McpServer, AuditOauthEvent.mcp_server_id == McpServer.id)
            .order_by(AuditOauthEvent.timestamp.desc())
            .limit(limit)
        )
        if event_type is not None:
            q = q.where(AuditOauthEvent.event_type == event_type)
        result = await db.execute(q)
        rows = result.all()
        out = []
        for event, email, display_name, server_label in rows:
            resp = OauthEventResponse.model_validate(event)
            resp.user_email = email
            resp.user_display_name = display_name
            if server_label is not None:
                resp.mcp_server_name = server_label
            out.append(resp)
        return out


# ---------------------------------------------------------------------------
# Stats Explorer — allowlist registries (moved verbatim)
# ---------------------------------------------------------------------------
# These functions are the SINGLE source of truth for what SQL expressions can
# be generated.  The closed-set enums in ``backend/schemas/audit_stats.py``
# must match the keys here exactly.  Pydantic Literals gate the first line of
# defence; the explicit registry lookup below is a defense-in-depth guard that
# surfaces as a 400 on any miss.


def _token_int(field: str) -> Any:
    """Cast a JSONB text value to Integer, NULLing out non-numeric values."""
    return cast(AuditEvent.token_usage[field].astext, Integer)


# The metrics that add up what was spent: an Answer check's and a prompt improvement's row
# count in them.
_SPEND_METRICS = frozenset(
    {
        StatMetric.SUM_INPUT_TOKENS,
        StatMetric.SUM_OUTPUT_TOKENS,
        StatMetric.SUM_TOTAL_TOKENS,
        StatMetric.SUM_COST_USD,
        StatMetric.COUNT_COST_PARTIAL,
    }
)

# The metrics that group by the ``model`` dimension, which fans
# each audit row out to the model calls of its cost snapshot.
_PER_CALL_METRICS = frozenset(
    {
        StatMetric.COUNT,
        StatMetric.SUM_INPUT_TOKENS,
        StatMetric.SUM_OUTPUT_TOKENS,
        StatMetric.SUM_TOTAL_TOKENS,
        StatMetric.SUM_COST_USD,
    }
)


def _call_tokens(call: Any, field: str) -> Any:
    """Tokens of one model call; a row with no snapshot (``call`` NULL) falls
    back to its own turn total, so its tokens still land in the "no model" group."""
    return func.coalesce(cast(call[field].astext, Integer), _token_int(field))


def _build_per_call_metric_expr(metric: StatMetric, call: Any) -> Any:
    """The aggregate for *metric* over the model calls of the cost snapshot
    (*call* is the ``jsonb_array_elements`` value column, NULL for a row from
    before the snapshot)."""
    if metric == StatMetric.COUNT:
        return func.count()
    if metric == StatMetric.SUM_INPUT_TOKENS:
        return func.sum(_call_tokens(call, "input_tokens"))
    if metric == StatMetric.SUM_OUTPUT_TOKENS:
        return func.sum(_call_tokens(call, "output_tokens"))
    if metric == StatMetric.SUM_TOTAL_TOKENS:
        return func.sum(
            func.coalesce(_call_tokens(call, "input_tokens"), 0)
            + func.coalesce(_call_tokens(call, "output_tokens"), 0)
        )
    if metric == StatMetric.SUM_COST_USD:
        return func.sum(cast(call["cost"].astext, Numeric))
    raise ValidationError(  # pragma: no cover - guarded by _PER_CALL_METRICS
        f"Metric {metric!r} cannot be grouped by model", status_code=400
    )


def _build_metric_expr(metric: StatMetric) -> Any:
    """Return the SQLAlchemy aggregate expression for *metric*.

    Percentile functions use PostgreSQL's ``percentile_cont`` ordered-set
    aggregate via ``func.percentile_cont(fraction).within_group(column)``.
    Status-ratio metrics use ``avg(case(when condition then 1.0 else 0.0 end))``
    which is NULL-safe and returns NULL for empty slices (not 0).
    """
    if metric == StatMetric.COUNT:
        return func.count()

    if metric == StatMetric.DISTINCT_USERS:
        return func.count(AuditEvent.user_id.distinct())

    if metric == StatMetric.DISTINCT_CONVERSATIONS:
        return func.count(AuditEvent.conversation_id.distinct())

    if metric == StatMetric.SUCCESS_RATE:
        return func.avg(
            case(
                (AuditEvent.status == AuditStatus.SUCCESS, 1.0),
                else_=0.0,
            )
        )

    if metric == StatMetric.ERROR_RATE:
        return func.avg(
            case(
                (AuditEvent.status == AuditStatus.ERROR, 1.0),
                else_=0.0,
            )
        )

    if metric == StatMetric.DENIED_RATE:
        return func.avg(
            case(
                (AuditEvent.status == AuditStatus.RBAC_DENIED, 1.0),
                else_=0.0,
            )
        )

    if metric == StatMetric.AVG_LATENCY:
        return func.avg(AuditEvent.latency_ms)

    if metric == StatMetric.P50_LATENCY:
        return func.percentile_cont(0.5).within_group(AuditEvent.latency_ms)

    if metric == StatMetric.P95_LATENCY:
        return func.percentile_cont(0.95).within_group(AuditEvent.latency_ms)

    if metric == StatMetric.P99_LATENCY:
        return func.percentile_cont(0.99).within_group(AuditEvent.latency_ms)

    if metric == StatMetric.SUM_INPUT_TOKENS:
        return func.sum(_token_int("input_tokens"))

    if metric == StatMetric.AVG_INPUT_TOKENS:
        return func.avg(_token_int("input_tokens"))

    if metric == StatMetric.SUM_OUTPUT_TOKENS:
        return func.sum(_token_int("output_tokens"))

    if metric == StatMetric.AVG_OUTPUT_TOKENS:
        return func.avg(_token_int("output_tokens"))

    if metric == StatMetric.SUM_TOTAL_TOKENS:
        return func.sum(
            func.coalesce(_token_int("input_tokens"), 0)
            + func.coalesce(_token_int("output_tokens"), 0)
        )

    if metric == StatMetric.AVG_REQUESTS_PER_TURN:
        return func.avg(_token_int("requests"))

    if metric == StatMetric.SUM_COST_USD:
        return func.sum(AuditEvent.cost_usd)

    if metric == StatMetric.COUNT_COST_PARTIAL:
        # A turn with usage whose cost snapshot is partial, or missing (a row
        # written before migration 0169 - prices then are unknown).
        return func.count().filter(
            and_(
                AuditEvent.token_usage.is_not(None),
                or_(AuditEvent.cost_partial.is_(None), AuditEvent.cost_partial.is_(True)),
            )
        )

    # Unreachable — Pydantic Literal guards the enum, but defence-in-depth:
    raise ValueError(f"Unknown metric: {metric!r}")  # pragma: no cover


# The one McpServer alias the stats query joins when it touches the
# ``mcp_server`` dimension. Module-level so the filter builder and the
# assembler share it.
_StatsServer = aliased(McpServer, flat=True)


def _persona_label() -> Any:
    """The persona a statistics row belongs to (``skill_group``). A prompt improvement's row
    names no persona (it holds nothing of the draft), so it gets one named bucket instead of an
    empty one."""
    return case(
        (AuditEvent.prompt_improvement.is_(True), PROMPT_IMPROVEMENT_AUDIT_LABEL),
        else_=AuditEvent.skill_group,
    )


def _mcp_server_label() -> Any:
    """The ``mcp_server`` dimension/filter expression (decision
    2026-10-20): the server's CURRENT display name, joined by
    ``audit_tool_calls.mcp_server_id``, else the name recorded at call time (a
    deleted server, a consulted persona's row, an unmatched old row). Rows of
    one server therefore group together across a rename and across old/new
    rows; display names are unique, so two servers never share a label."""
    return func.coalesce(_StatsServer.display_name, AuditEvent.mcp_server)


def _build_filter_clause(f: StatsFilter) -> Any:
    """Return a SQLAlchemy WHERE clause element for *f*.

    ``field`` must be a ``StatDimension`` (validated by Pydantic).
    ``op`` must be a ``StatFilterOp`` (validated by Pydantic).
    The value is ALWAYS a bound parameter — never string-interpolated.

    The ``time`` dimension is intentionally excluded from filters
    (use ``time_range`` instead for the main time predicate).
    User / model filter fields use the raw ID column (correctness + index use).
    """
    # Map dimension field → column expression for filter purposes.
    # NOTE: user, supervisor_model, subagent_model dims filter on the raw ID
    # columns (not the joined display names) for correctness and index use.
    column_map: dict[StatDimension, Any] = {
        StatDimension.USER: AuditEvent.user_id,
        StatDimension.USER_ROLE: AuditEvent.user_role,
        StatDimension.SKILL_GROUP: _persona_label(),
        StatDimension.SKILL_NAME: AuditEvent.skill_name,
        StatDimension.MCP_SERVER: _mcp_server_label(),
        StatDimension.MCP_TOOL: AuditEvent.mcp_tool,
        StatDimension.STATUS: AuditEvent.status,
        StatDimension.DISPATCH_VIA: AuditEvent.dispatch_via,
        StatDimension.SUPERVISOR_MODEL: AuditEvent.supervisor_model_id,
        StatDimension.SUBAGENT_MODEL: AuditEvent.subagent_model_id,
    }

    if f.field == StatDimension.TIME:
        raise ValidationError(
            "Cannot filter on 'time' dimension — use time_range instead",
            status_code=400,
        )

    if f.field == StatDimension.MODEL:
        raise ValidationError(
            "Cannot filter on the 'model' dimension — filter on supervisor_model or "
            "subagent_model, or group by model",
            status_code=400,
        )

    col = column_map.get(f.field)
    if col is None:
        # Defense-in-depth: Pydantic should have caught this already.
        raise ValidationError(f"Unknown filter field: {f.field!r}", status_code=400)

    op = f.op
    val = f.value  # bound parameter — SQLAlchemy handles escaping

    if op == StatFilterOp.EQ:
        return col == val

    if op == StatFilterOp.IN:
        if not isinstance(val, list):
            raise ValidationError(
                f"Filter op 'in' requires a list value; got {type(val).__name__}",
                status_code=400,
            )
        return col.in_(val)

    if op == StatFilterOp.NOT_IN:
        if not isinstance(val, list):
            raise ValidationError(
                f"Filter op 'not_in' requires a list value; got {type(val).__name__}",
                status_code=400,
            )
        return col.not_in(val)

    if op == StatFilterOp.GT:
        return col > val

    if op == StatFilterOp.LT:
        return col < val

    # Unreachable — Pydantic Literal guards the op enum.
    raise ValidationError(f"Unknown filter op: {op!r}", status_code=400)  # pragma: no cover


# ---------------------------------------------------------------------------
# Stats Explorer — query assembler
# ---------------------------------------------------------------------------


async def query_audit_stats(query: StatsQuery) -> StatsResult:
    """Assemble and execute the stats SELECT, returning ``StatsResult``.

    All metric / dimension / filter-field / op lookups are done against the
    allowlist registries above.  No raw SQL is constructed at any point.

    Caps:
    - Time range must be ≤ ``STATS_MAX_TIME_RANGE_DAYS`` (90) days.
    - Result set is capped at ``STATS_MAX_ROWS`` (10 000) rows; queries that
      would exceed this limit raise a ``ValidationError`` (→ 400).
    """
    # --- 1. Validate time range span ---
    tr = query.time_range
    # Ensure timezone-aware for arithmetic (coerce naive to UTC if needed).
    start = tr.start if tr.start.tzinfo else tr.start.replace(tzinfo=UTC)
    end = tr.end if tr.end.tzinfo else tr.end.replace(tzinfo=UTC)

    if (end - start) > timedelta(days=STATS_MAX_TIME_RANGE_DAYS):
        raise ValidationError(
            f"time_range span exceeds the maximum of {STATS_MAX_TIME_RANGE_DAYS} days. "
            "Narrow your query window.",
            status_code=400,
        )

    # --- 2. Set up aliased joins for display-name dimensions ---
    EventUser = aliased(User, flat=True)
    SupervisorModel = aliased(LlmModel, flat=True)
    SubagentModel = aliased(LlmModel, flat=True)

    needs_user_join = any(d == StatDimension.USER for d in query.dimensions) or any(
        f.field == StatDimension.USER for f in query.filters
    )

    needs_supervisor_join = any(
        d == StatDimension.SUPERVISOR_MODEL for d in query.dimensions
    ) or any(f.field == StatDimension.SUPERVISOR_MODEL for f in query.filters)

    needs_subagent_join = any(d == StatDimension.SUBAGENT_MODEL for d in query.dimensions) or any(
        f.field == StatDimension.SUBAGENT_MODEL for f in query.filters
    )

    # The ``model`` dimension fans each row out to the model calls
    # of its cost snapshot (a lateral ``jsonb_array_elements``); a row with no
    # snapshot yields one NULL call, i.e. the "no model" group.
    group_by_model = StatDimension.MODEL in query.dimensions
    if group_by_model and query.metric not in _PER_CALL_METRICS:
        raise ValidationError(
            f"Metric {str(query.metric)!r} cannot be grouped by model; use count, "
            "sum_input_tokens, sum_output_tokens, sum_total_tokens or sum_cost_usd",
            status_code=400,
        )
    CallModel = aliased(LlmModel, flat=True)
    model_calls = (
        func.jsonb_array_elements(
            case(
                (func.jsonb_typeof(AuditEvent.cost_details) == "array", AuditEvent.cost_details),
                else_=None,
            )
        )
        .table_valued(column("value", JSONB))
        .lateral("model_call")
    )
    call_value = model_calls.c.value

    # --- 3. Build dimension expressions + column labels ---
    dim_exprs: list[tuple[Any, str]] = []
    for dim in query.dimensions:
        if dim == StatDimension.MODEL:
            expr = func.coalesce(CallModel.display_name, call_value["model"].astext)
            label = "model"
        elif dim == StatDimension.USER:
            # For the user dimension we emit the display_name from EventUser join.
            expr = func.coalesce(EventUser.display_name, EventUser.email)
            label = "user"
        elif dim == StatDimension.SUPERVISOR_MODEL:
            expr = SupervisorModel.display_name
            label = "supervisor_model"
        elif dim == StatDimension.SUBAGENT_MODEL:
            expr = SubagentModel.display_name
            label = "subagent_model"
        elif dim == StatDimension.TIME:
            expr = func.date_trunc(str(query.bucket), AuditEvent.timestamp)
            label = "time"
        else:
            # Direct column dimensions — look up from a fixed map.
            _direct_col_map: dict[StatDimension, Any] = {
                StatDimension.USER_ROLE: AuditEvent.user_role,
                StatDimension.SKILL_GROUP: _persona_label(),
                StatDimension.SKILL_NAME: AuditEvent.skill_name,
                StatDimension.MCP_SERVER: _mcp_server_label(),
                StatDimension.MCP_TOOL: AuditEvent.mcp_tool,
                StatDimension.STATUS: AuditEvent.status,
                StatDimension.DISPATCH_VIA: AuditEvent.dispatch_via,
            }
            if dim not in _direct_col_map:
                raise ValidationError(f"Unknown dimension: {dim!r}", status_code=400)
            expr = _direct_col_map[dim]
            label = str(dim)
        dim_exprs.append((expr, label))

    # --- 4. Build metric expression ---
    try:
        metric_expr = (
            _build_per_call_metric_expr(query.metric, call_value)
            if group_by_model
            else _build_metric_expr(query.metric)
        )
    except ValueError as exc:
        raise ValidationError(str(exc), status_code=400) from exc

    metric_label = str(query.metric)

    # --- 5. Assemble SELECT columns ---
    select_cols = [expr.label(label) for expr, label in dim_exprs]
    select_cols.append(metric_expr.label(metric_label))

    # --- 6. Build base query ---
    # Anchor the FROM to AuditEvent explicitly: the select columns can lead with an
    # aggregate (func.count()) or an aliased-join column, leaving SQLAlchemy unable to
    # infer the left side of the display-name outerjoins ("Don't know how to join…").
    q = (
        select(*select_cols)
        .select_from(AuditEvent)
        .where(
            AuditEvent.timestamp >= start,
            AuditEvent.timestamp < end,
        )
    )
    # With the model dimension a count is a count of model calls, which a check makes too.
    if query.metric not in _SPEND_METRICS and not group_by_model:
        # An Answer check's or a prompt improvement's row is not a turn: every turn-shaped
        # metric leaves it out. Its tokens and cost are spend like any other, so the spend
        # metrics keep it (an Answer check's under the persona whose answer it reviewed, which
        # its row names).
        q = q.where(
            AuditEvent.answer_check_message_id.is_(None), AuditEvent.prompt_improvement.is_(False)
        )

    # --- 7. Add joins (only when needed) ---
    if any(d == StatDimension.MCP_SERVER for d in query.dimensions) or any(
        f.field == StatDimension.MCP_SERVER for f in query.filters
    ):
        q = q.outerjoin(_StatsServer, AuditEvent.mcp_server_id == _StatsServer.id)

    if group_by_model:
        q = q.outerjoin(model_calls, true()).outerjoin(
            CallModel, cast(call_value["model_id"].astext, PG_UUID) == CallModel.id
        )

    if needs_user_join:
        q = q.outerjoin(EventUser, AuditEvent.user_id == EventUser.id)

    if needs_supervisor_join:
        q = q.outerjoin(SupervisorModel, AuditEvent.supervisor_model_id == SupervisorModel.id)

    if needs_subagent_join:
        q = q.outerjoin(SubagentModel, AuditEvent.subagent_model_id == SubagentModel.id)

    # --- 8. Apply filters ---
    for f in query.filters:
        clause = _build_filter_clause(f)
        q = q.where(clause)

    # --- 9. GROUP BY all dimension expressions ---
    if dim_exprs:
        q = q.group_by(*[expr for expr, _ in dim_exprs])

    # --- 10. ORDER BY: time first if present, then metric desc ---
    order_clauses = []
    for expr, label in dim_exprs:
        if label == "time":
            order_clauses.append(expr.asc())
    if not order_clauses:
        # Non-time queries: order by metric value descending so top results surface first.
        order_clauses.append(metric_expr.desc())
    q = q.order_by(*order_clauses)

    # --- 11. Apply row cap ---
    q = q.limit(STATS_MAX_ROWS + 1)

    # --- 12. Execute ---
    async with session() as db:
        result = await db.execute(q)
        raw_rows = result.fetchall()

    if len(raw_rows) > STATS_MAX_ROWS:
        raise ValidationError(
            f"Query would return more than {STATS_MAX_ROWS} rows. "
            "Add more filters or dimensions to narrow the result set.",
            status_code=400,
        )

    # --- 13. Serialise ---
    columns = [label for _, label in dim_exprs] + [metric_label]
    rows: list[list[Any]] = []
    for row in raw_rows:
        serialised: list[Any] = []
        for val in row:
            if isinstance(val, UUID):
                serialised.append(str(val))
            elif isinstance(val, datetime):
                serialised.append(val.isoformat())
            else:
                serialised.append(val)
        rows.append(serialised)

    return StatsResult(columns=columns, rows=rows)


# ---------------------------------------------------------------------------
# Insert primitives for backend/telemetry/writer.py's fire-and-forget writers
# — moved VERBATIM. See the module docstring for why these open
# their own AsyncSessionLocal session instead of using the services._session
# seam, and for the writer.py aliased-import contract that keeps every
# existing caller/patch target unchanged.
# ---------------------------------------------------------------------------


_SERVER_LINK_FKS = frozenset(
    {"fk_audit_tool_calls_mcp_server_id", "fk_audit_tool_call_steps_mcp_server_id"}
)
_SESSION_LINK_FK = "fk_audit_tool_call_steps_environment_session_id"


def _violated_constraint(exc: IntegrityError) -> str | None:
    # Same resolution as ``_automations_shared.integrity_error_constraint_name``
    # (inlined: importing it here is a cycle): asyncpg chains the real error
    # one level down, as ``exc.orig.__cause__``.
    orig = exc.orig
    name = getattr(orig, "constraint_name", None) or getattr(
        getattr(orig, "__cause__", None), "constraint_name", None
    )
    return name


def _is_server_link_violation(exc: IntegrityError) -> bool:
    """A foreign-key violation on an audit row's ``mcp_server_id`` (the server is
    gone, or was never committed)."""
    return _violated_constraint(exc) in _SERVER_LINK_FKS


def _is_session_link_violation(exc: IntegrityError) -> bool:
    """A foreign-key violation on a step row's ``environment_session_id``."""
    return _violated_constraint(exc) == _SESSION_LINK_FK


async def insert_audit_tool_call_step(
    step_id: UUID,
    audit_tool_call_id: UUID,
    position: int,
    skill_name: str | None,
    skill_group: str,
    mcp_server: str,
    mcp_tool: str,
    status: AuditStepStatus,
    response_summary: str,
    latency_ms: int,
    arguments: dict | None = None,
    dispatch_via: str | None = None,
    mcp_server_id: UUID | None = None,
    environment_session_id: UUID | None = None,
) -> None:
    # The row names its server by id (FK ON DELETE SET NULL). A
    # server deleted between the call and this write (or not committed at all)
    # must cost only the link, never the audit row — retry without it;
    # ``mcp_server`` keeps the display name recorded at call time. The same
    # holds for ``environment_session_id``.
    server_id = mcp_server_id
    session_id = environment_session_id
    for _attempt in range(3):
        try:
            async with AsyncSessionLocal() as db:
                db.add(
                    AuditToolCallStep(
                        mcp_server_id=server_id,
                        environment_session_id=session_id,
                        id=step_id,
                        audit_tool_call_id=audit_tool_call_id,
                        position=position,
                        skill_name=skill_name,
                        skill_group=skill_group,
                        mcp_server=mcp_server,
                        mcp_tool=mcp_tool,
                        arguments=arguments,
                        dispatch_via=dispatch_via,
                        status=status.value,
                        response_summary=response_summary,
                        latency_ms=latency_ms,
                    )
                )
                await db.commit()
            return
        except IntegrityError as exc:
            if server_id is not None and _is_server_link_violation(exc):
                server_id = None
                continue
            if session_id is not None and _is_session_link_violation(exc):
                session_id = None
                continue
            logger.exception(
                "Failed to write audit tool call step audit=%s position=%d",
                audit_tool_call_id,
                position,
            )
            return
        except Exception:
            logger.exception(
                "Failed to write audit tool call step audit=%s position=%d",
                audit_tool_call_id,
                position,
            )
            return


async def _usage_cost_columns(kwargs: dict[str, object]) -> dict[str, object]:
    """The cost snapshot columns of the row about to be inserted.

    ``usage_cost`` (a precomputed ``UsageCost`` - the chat turn computes it
    once for its ``response`` frame and hands it here, so the frame and the
    row never differ) is taken as given; otherwise it is computed now from
    ``token_usage`` and the models' current prices. Nothing here may cost the
    audit row: a failed price lookup leaves the columns NULL (the row then
    counts as partial, like one from before the migration)."""
    given = kwargs.pop("usage_cost", None)
    snapshot = given
    if snapshot is None and kwargs.get("token_usage"):
        try:
            async with AsyncSessionLocal() as db:
                snapshot = await snapshot_of(db, kwargs["token_usage"])  # type: ignore[arg-type]
        except Exception:
            logger.exception("Failed to price the usage of an audit event")
            snapshot = None
    if snapshot is None:
        return {}
    return {
        "cost_usd": snapshot.cost_usd,
        "cost_partial": snapshot.partial,
        "cost_details": snapshot.details,
    }


async def insert_audit_event(
    event_id: UUID,
    user_id: UUID,
    user_role: str,
    status: AuditStatus,
    **kwargs: object,
) -> None:
    attempt = dict(kwargs)
    attempt.update(await _usage_cost_columns(attempt))
    # Same server-link fallback as ``insert_audit_tool_call_step``; and
    # a model that was deleted while the turn ran must not cost the row:
    # each dangling link is dropped and the insert retried, once per link.
    while True:
        try:
            async with AsyncSessionLocal() as db:
                db.add(
                    AuditEvent(
                        id=event_id,
                        user_id=user_id,
                        user_role=user_role,
                        status=status.value,
                        **attempt,
                    )
                )
                await db.commit()
            return
        except IntegrityError as exc:
            dropped = _drop_dangling_link(attempt, exc)
            if dropped is None:
                logger.exception("Failed to write audit event %s", event_id)
                return
            attempt = dropped
        except Exception:
            logger.exception("Failed to write audit event %s", event_id)
            return


_MODEL_LINK_FKS = {
    "audit_tool_calls_supervisor_model_id_fkey": "supervisor_model_id",
    "audit_tool_calls_subagent_model_id_fkey": "subagent_model_id",
}


def _drop_dangling_link(attempt: dict[str, Any], exc: IntegrityError) -> dict[str, Any] | None:
    """*attempt* without the link a foreign-key violation names (the server, or a
    model), or ``None`` when it was not a violation of a link still set."""
    violated = _violated_constraint(exc)
    if violated in _SERVER_LINK_FKS and attempt.get("mcp_server_id"):
        return {**attempt, "mcp_server_id": None}
    column = _MODEL_LINK_FKS.get(violated or "")
    if column is not None and attempt.get(column):
        return {**attempt, column: None}
    return None


async def insert_trace_event(
    audit_event_id: UUID,
    sequence: int,
    event_type: TraceEventType,
    actor: str,
    payload: dict | None = None,
    timestamp: datetime | None = None,
) -> None:
    # `timestamp`: the instant the live frame also carried; None
    # leaves the column's server default.
    extra = {} if timestamp is None else {"timestamp": timestamp}
    try:
        async with AsyncSessionLocal() as db:
            db.add(
                AgentTraceEvent(
                    audit_event_id=audit_event_id,
                    sequence=sequence,
                    event_type=event_type.value,
                    actor=actor,
                    payload=payload,
                    **extra,
                )
            )
            await db.commit()
    except Exception:
        logger.exception("Failed to write trace event audit=%s seq=%d", audit_event_id, sequence)


async def insert_admin_action(
    action_id: UUID,
    admin_user_id: UUID,
    action_type: AdminActionType,
    status: AdminActionStatus,
    **kwargs,
) -> None:
    try:
        async with AsyncSessionLocal() as db:
            db.add(
                AdminAction(
                    id=action_id,
                    admin_user_id=admin_user_id,
                    action_type=action_type.value,
                    status=status.value,
                    **kwargs,
                )
            )
            await db.commit()
    except Exception:
        logger.exception("Failed to write admin action %s", action_id)
