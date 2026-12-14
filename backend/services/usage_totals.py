"""Per-user usage totals over the audit rows: the Admin > Users
"This month" tokens and estimated cost. The month is the calendar month in
UTC. Tokens come from each row's ``token_usage`` totals (the title is never in
them), cost from the row's cost snapshot; a row with usage and no complete
snapshot (partial, or written before migration 0169) makes the user's month
*partial*."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import Integer, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models.governance import AuditEvent
from backend.services.usage_boxes import UsageBoxes
from backend.services.usage_view import merge_usage, usage_from_row


@dataclass(frozen=True)
class MonthUsage:
    tokens: int = 0
    cost_usd: Decimal = Decimal(0)
    partial: bool = False


def month_start(now: datetime | None = None) -> datetime:
    """00:00 UTC on the first day of the month *now* (default: now) is in."""
    moment = now or datetime.now(UTC)
    return moment.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _tokens() -> Any:
    def field(name: str) -> Any:
        return func.coalesce(cast(AuditEvent.token_usage[name].astext, Integer), 0)

    return func.sum(field("input_tokens") + field("output_tokens"))


def month_usage_subquery(since: datetime, user_ids: list[UUID] | None = None) -> Any:
    """``user_id, tokens, cost, partial`` per user, for rows since *since* (and,
    when given, only those users - the page's)."""
    stmt = (
        select(
            AuditEvent.user_id.label("user_id"),
            _tokens().label("tokens"),
            func.sum(AuditEvent.cost_usd).label("cost"),
            func.bool_or(
                and_(
                    AuditEvent.token_usage.is_not(None),
                    or_(AuditEvent.cost_partial.is_(None), AuditEvent.cost_partial.is_(True)),
                )
            ).label("partial"),
        )
        .where(AuditEvent.timestamp >= since)
        .group_by(AuditEvent.user_id)
    )
    if user_ids is not None:
        stmt = stmt.where(AuditEvent.user_id.in_(user_ids))
    return stmt.subquery()


async def month_usage_for_users(
    db: AsyncSession, user_ids: list[UUID], *, now: datetime | None = None
) -> dict[UUID, MonthUsage]:
    """This month's usage of each of *user_ids* (a user with none is absent)."""
    if not user_ids:
        return {}
    sub = month_usage_subquery(month_start(now), user_ids)
    rows = await db.execute(select(sub.c.user_id, sub.c.tokens, sub.c.cost, sub.c.partial))
    return {
        user_id: MonthUsage(int(tokens or 0), Decimal(cost or 0), bool(partial))
        for user_id, tokens, cost, partial in rows.all()
    }


async def answer_usages(
    db: AsyncSession,
    audit_ids: list[UUID],
    user_id: UUID,
    visibility: UsageBoxes,
) -> dict[UUID, dict[str, Any] | None]:
    """The usage of each answer whose first audit row is in *audit_ids*, in the
    wire shape, for *visibility*: that row's own usage merged with
    the rows of every Continue of the answer (``continues_audit_event_id``),
    oldest first - so chained Continues accumulate and the line equals the
    conversation total. Only *user_id*'s rows count."""
    if not audit_ids or not visibility.any:
        return {}
    rows = (
        (
            await db.execute(
                select(AuditEvent).where(
                    AuditEvent.user_id == user_id,
                    (AuditEvent.id.in_(audit_ids))
                    | (AuditEvent.continues_audit_event_id.in_(audit_ids)),
                )
            )
        )
        .scalars()
        .all()
    )

    def wire(r: AuditEvent) -> dict[str, Any] | None:
        return usage_from_row(
            r.token_usage,
            cost_usd=r.cost_usd,
            cost_partial=r.cost_partial,
            cost_details=r.cost_details,
            visibility=visibility,
        )

    out: dict[UUID, dict[str, Any] | None] = {
        r.id: wire(r) for r in rows if r.continues_audit_event_id is None
    }
    for r in sorted(
        (r for r in rows if r.continues_audit_event_id is not None), key=lambda r: r.timestamp
    ):
        out[r.continues_audit_event_id] = merge_usage(out.get(r.continues_audit_event_id), wire(r))
    return out
