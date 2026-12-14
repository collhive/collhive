"""Request/response schemas + closed-set enums for the Audit Stats Explorer
(moved by name from ``backend/api/admin/audit_stats.py``).

The Literal StrEnums here are the FIRST line of the allowlist defence: every
metric / dimension / filter-op / bucket a query can name is a member of one of
these closed sets, validated by Pydantic before the service's registry lookup
(``backend/services/audit.py``) ever sees it. They drive the codegen'd
TypeScript types — class names and members must not change without the
corresponding frontend regen.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, field_validator, model_validator


class StatMetric(StrEnum):
    """Allowed aggregate metrics.  Each key maps 1-to-1 to the metric registry."""

    COUNT = "count"
    DISTINCT_USERS = "distinct_users"
    DISTINCT_CONVERSATIONS = "distinct_conversations"
    SUCCESS_RATE = "success_rate"
    ERROR_RATE = "error_rate"
    DENIED_RATE = "denied_rate"
    AVG_LATENCY = "avg_latency"
    P50_LATENCY = "p50_latency"
    P95_LATENCY = "p95_latency"
    P99_LATENCY = "p99_latency"
    SUM_INPUT_TOKENS = "sum_input_tokens"
    AVG_INPUT_TOKENS = "avg_input_tokens"
    SUM_OUTPUT_TOKENS = "sum_output_tokens"
    AVG_OUTPUT_TOKENS = "avg_output_tokens"
    SUM_TOTAL_TOKENS = "sum_total_tokens"
    AVG_REQUESTS_PER_TURN = "avg_requests_per_turn"
    # The estimated cost (USD) of the turns, summed from the cost
    # snapshot each audit row stores - and how many turns that sum leaves
    # something out of (an unpriced model, unmeasured usage, or a row from
    # before the snapshot existed).
    SUM_COST_USD = "sum_cost_usd"
    COUNT_COST_PARTIAL = "count_cost_partial"


class StatDimension(StrEnum):
    """Allowed GROUP BY dimensions.  Each key maps 1-to-1 to the dimension registry."""

    TIME = "time"
    USER = "user"
    USER_ROLE = "user_role"
    SKILL_GROUP = "skill_group"
    SKILL_NAME = "skill_name"
    MCP_SERVER = "mcp_server"
    MCP_TOOL = "mcp_tool"
    STATUS = "status"
    DISPATCH_VIA = "dispatch_via"
    SUPERVISOR_MODEL = "supervisor_model"
    SUBAGENT_MODEL = "subagent_model"
    # The model each CALL of a turn ran on (one turn can call
    # several: routing, the persona, the guard, a backup), read from the cost
    # snapshot. Only the count, token and cost metrics group by it; it cannot
    # be filtered on. Rows from before the snapshot fall under no model (null).
    MODEL = "model"


class StatFilterOp(StrEnum):
    """Allowed filter operators."""

    EQ = "eq"
    IN = "in"
    NOT_IN = "not_in"
    GT = "gt"
    LT = "lt"


class StatBucket(StrEnum):
    """Time-truncation bucket for the ``time`` dimension."""

    HOUR = "hour"
    DAY = "day"
    WEEK = "week"
    MONTH = "month"


class StatsFilter(BaseModel):
    """A single WHERE clause element.  ``field`` must be a dimension-registry key."""

    field: StatDimension
    op: StatFilterOp
    value: Any  # validated further inside the query builder


class TimeRange(BaseModel):
    start: datetime
    end: datetime

    @model_validator(mode="after")
    def _start_before_end(self) -> TimeRange:
        if self.start >= self.end:
            raise ValueError("time_range.start must be before time_range.end")
        return self


class StatsQuery(BaseModel):
    metric: StatMetric = StatMetric.COUNT
    dimensions: list[StatDimension] = []
    filters: list[StatsFilter] = []
    time_range: TimeRange
    bucket: StatBucket = StatBucket.DAY

    @field_validator("dimensions")
    @classmethod
    def _max_two_dimensions(cls, v: list[StatDimension]) -> list[StatDimension]:
        if len(v) > 2:
            raise ValueError("At most 2 dimensions are allowed per query")
        return v


class StatsResult(BaseModel):
    columns: list[str]
    rows: list[list[Any]]
