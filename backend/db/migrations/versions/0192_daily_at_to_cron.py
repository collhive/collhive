"""Scheduled trigger: ``daily_at`` becomes ``cron`` + ``timezone``.

Revision ID: 0192
Revises: 0191
Create Date: 2026-11-17

Data-only. Decision 2026-11-17: ``daily_at`` ("H:MM", UTC, every day) is retired
in favour of ``cron`` (5 fields) read in ``timezone`` (IANA, default UTC).

Upgrade, on ``automation_steps.params`` and ``automation_instance_steps.params``
(the only two columns that hold a trigger step's params):

- ``daily_at: "H:MM"`` (parsed as the old scheduler did, ``split(":", 1)`` +
  ``int()``, hour 0-23, minute 0-59: padded or not, ``+9:05`` and ``009:05`` too) becomes
  ``cron: "M H * * *"`` + ``timezone: "UTC"`` and ``daily_at`` is removed
  ("09:05" -> "5 9 * * *"). Same UTC time every day: behaviour is identical.
  ``next_run_at`` is untouched.
- ``daily_at: null`` (the explicit "not this key" the old override rule wrote
  next to ``interval_seconds``) becomes ``cron: null`` unless a ``cron`` key is
  already there, so an overlay that owned the whole schedule still does.
- A ``daily_at`` that is not a valid time is removed with nothing in its place:
  the old scheduler read it as "event-driven" (it logged and returned None), and
  so does a step with no schedule key.

Downgrade turns exactly that shape back: ``cron: "M H * * *"`` with
``timezone`` absent or ``"UTC"`` becomes ``daily_at: "HH:MM"`` (``cron`` and
``timezone`` removed); ``cron: null`` becomes ``daily_at: null``. Any other
cron stays where it is, though the pre-0192 scheduler ignores it (that step
becomes event-driven until it is edited back to ``daily_at``).
"""

from __future__ import annotations

import json
import logging
import re

import sqlalchemy as sa
from alembic import op

revision = "0192"
down_revision = "0191"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

_TABLES = ("automation_steps", "automation_instance_steps")
_DAILY_CRON = re.compile(r"^(\d{1,2}) (\d{1,2}) \* \* \*$")


def _parse_daily_at(value: object) -> tuple[int, int] | None:
    """The old scheduler's own parse: ``str(v).split(":", 1)`` + ``int()``
    (so " 9", "+9" and "009" all ran), then hour 0-23 and minute 0-59."""
    try:
        hour, minute = (int(part) for part in str(value).split(":", 1))
    except (ValueError, TypeError):
        return None
    return (hour, minute) if 0 <= hour <= 23 and 0 <= minute <= 59 else None


def _upgrade_params(params: dict) -> dict:
    out = dict(params)
    value = out.pop("daily_at")
    if value is None:
        out.setdefault("cron", None)
        return out
    parsed = _parse_daily_at(value)
    if parsed is None:
        logger.warning("dropping unusable daily_at %r", value)
        return out
    out["cron"] = f"{parsed[1]} {parsed[0]} * * *"
    out["timezone"] = "UTC"
    return out


def _downgrade_params(params: dict) -> dict | None:
    cron = params.get("cron")
    if cron is None and "cron" in params:
        out = {k: v for k, v in params.items() if k not in ("cron", "timezone")}
        out["daily_at"] = None
        return out
    match = _DAILY_CRON.match(cron) if isinstance(cron, str) else None
    if match is None or params.get("timezone") not in (None, "UTC"):
        return None
    minute, hour = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return None
    out = {k: v for k, v in params.items() if k not in ("cron", "timezone")}
    out["daily_at"] = f"{hour:02d}:{minute:02d}"
    return out


def _rewrite(select_where: str, convert) -> None:
    conn = op.get_bind()
    for table in _TABLES:
        rows = conn.execute(sa.text(f"SELECT id, params FROM {table} WHERE {select_where}")).all()
        for row_id, params in rows:
            new_params = convert(params)
            if new_params is None:
                continue
            conn.execute(
                sa.text(f"UPDATE {table} SET params = CAST(:p AS jsonb) WHERE id = :i"),
                {"p": json.dumps(new_params), "i": row_id},
            )


def upgrade() -> None:
    _rewrite("params ? 'daily_at'", _upgrade_params)


def downgrade() -> None:
    _rewrite("params ? 'cron'", _downgrade_params)
