"""Each model's retry policy for a temporary failure.

Two levels share ONE budget per model call:
the model's provider client retries a failed HTTP request in its transport
(``backend.providers.retry_transport``), and the engine's run loop
(``backend.agents.llm``) re-runs the call only for what the transport cannot
see — an error inside a 200 stream, a connection that dropped after the
response started, a provider with no HTTP client of ours (xAI's gRPC,
Hugging Face). ``retry_call`` opens the budget for one model call; both
levels take from it, so a call never makes more than ``max_retries + 1``
requests, whichever level failed.

``resolve_model`` reads the six ``llm_models`` retry columns (migration
0131, plus ``output_retries``, 0161) into a ``RetryPolicy`` and attaches it to the model it builds
(``tag_retry_policy``), so the engine (``backend.agents.llm``) reads the
settings of the model actually RUNNING — a primary, a backup, a chain
member — with no query. A model built anywhere else (a test's
``TestModel``/``FunctionModel``) has no tag: ``retry_policy_of`` then
returns the column defaults.

No pydantic-ai or database import: a leaf module the registry and the
engine both use.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import random
import re
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

from backend.constants import (
    DEFAULT_HONOR_RETRY_AFTER,
    DEFAULT_LLM_MAX_RETRIES,
    DEFAULT_LLM_OUTPUT_RETRIES,
    DEFAULT_RETRY_AFTER_MAX_SECONDS,
    DEFAULT_RETRY_FIXED_WAIT_SECONDS,
    LLM_RATE_LIMIT_HEADER_MAX_CHARS,
    LLM_RATE_LIMIT_REMAINING_HEADERS,
    LLM_RATE_LIMIT_RESET_EPOCH_MS_MIN,
    LLM_RATE_LIMIT_RESET_EPOCH_S_MIN,
    LLM_RATE_LIMIT_RESET_HEADERS,
    LLM_RATE_LIMIT_RESET_MAX_SECONDS,
    LLM_RATE_LIMIT_RETRY_AFTER_HEADERS,
    LLM_RETRY_BACKOFF_BASE_S,
    LLM_RETRY_BACKOFF_CAP_S,
)
from backend.db.constants import RetryWaitStrategy

logger = logging.getLogger(__name__)

_ATTR = "_collhive_retry_policy"


@dataclass(frozen=True)
class RetrySettings:
    """One model's ``llm_models`` retry columns."""

    max_retries: int = DEFAULT_LLM_MAX_RETRIES
    honor_retry_after: bool = DEFAULT_HONOR_RETRY_AFTER
    retry_after_max_seconds: int = DEFAULT_RETRY_AFTER_MAX_SECONDS
    wait_strategy: RetryWaitStrategy = RetryWaitStrategy.EXPONENTIAL_JITTER
    fixed_wait_seconds: int = DEFAULT_RETRY_FIXED_WAIT_SECONDS
    # Pydantic-ai's OUTPUT retries for a run on this model
    # (``agent.run(retries={"output": n})``) - not a transport/loop retry.
    output_retries: int = DEFAULT_LLM_OUTPUT_RETRIES


DEFAULT_RETRY_SETTINGS = RetrySettings()


@dataclass(frozen=True, eq=False)
class RetryPolicy:
    """The retry policy one BUILT model carries. Compared by identity: the
    transport a model's client was built with holds the same instance, so a
    retry context belongs to a transport only when its policy IS that
    transport's (``backend.providers.retry_transport``)."""

    settings: RetrySettings = field(default_factory=RetrySettings)


# What an untagged model (a test double) runs under: the column defaults.
DEFAULT_RETRY_POLICY = RetryPolicy(DEFAULT_RETRY_SETTINGS)


def _int_or(value: Any, default: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def settings_from_row(row: Any) -> RetrySettings:
    """The retry settings of a model row (``get_model_provider_credential_row``)
    — a column missing or of the wrong type takes its default."""
    honor = getattr(row, "honor_retry_after", None)
    strategy = getattr(row, "retry_wait_strategy", None)
    try:
        wait_strategy = RetryWaitStrategy(strategy)
    except ValueError:
        wait_strategy = RetryWaitStrategy.EXPONENTIAL_JITTER
    return RetrySettings(
        max_retries=_int_or(getattr(row, "max_retries", None), DEFAULT_LLM_MAX_RETRIES),
        honor_retry_after=honor if isinstance(honor, bool) else DEFAULT_HONOR_RETRY_AFTER,
        retry_after_max_seconds=_int_or(
            getattr(row, "retry_after_max_seconds", None), DEFAULT_RETRY_AFTER_MAX_SECONDS
        ),
        wait_strategy=wait_strategy,
        fixed_wait_seconds=_int_or(
            getattr(row, "retry_fixed_wait_seconds", None), DEFAULT_RETRY_FIXED_WAIT_SECONDS
        ),
        output_retries=_int_or(getattr(row, "output_retries", None), DEFAULT_LLM_OUTPUT_RETRIES),
    )


def tag_retry_policy(model: Any, policy: RetryPolicy) -> None:
    """Attach *policy* to *model* (best effort — never raises)."""
    try:
        setattr(model, _ATTR, policy)
    except Exception:  # noqa: BLE001 — a model that refuses attributes stays untagged
        pass


def retry_policy_of(model: Any) -> RetryPolicy:
    """*model*'s policy, else the column defaults (a test double)."""
    policy = getattr(model, _ATTR, None)
    return policy if isinstance(policy, RetryPolicy) else DEFAULT_RETRY_POLICY


# ---------------------------------------------------------------------------
# The wait before a retry
# ---------------------------------------------------------------------------

WAIT_SOURCE_RETRY_AFTER = "retry_after"
# No Retry-After, but a quota header pair says "0 left, resets at T".
WAIT_SOURCE_RATE_LIMIT_RESET = "rate_limit_reset"
WAIT_SOURCE_EXPONENTIAL_JITTER = RetryWaitStrategy.EXPONENTIAL_JITTER.value
WAIT_SOURCE_FIXED = RetryWaitStrategy.FIXED.value

# Gemini's `RetryInfo.retryDelay`: a protobuf Duration as JSON ("17s", "0.5s").
_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)s\s*$")
_RETRY_INFO_TYPE = "type.googleapis.com/google.rpc.RetryInfo"


def backoff_wait(settings: RetrySettings, retry_number: int) -> tuple[float, str]:
    """``(seconds, wait_source)`` before the *retry_number*-th retry (1-based)
    when no Retry-After is honoured: ``fixed`` waits exactly
    ``fixed_wait_seconds``; ``exponential_jitter`` is full jitter,
    ``uniform(0, min(CAP, BASE * 2**(n-1)))``."""
    if settings.wait_strategy == RetryWaitStrategy.FIXED:
        return float(settings.fixed_wait_seconds), WAIT_SOURCE_FIXED
    exponent = max(retry_number, 1) - 1
    # 2**exponent is exact for any n the bounds allow (max_retries <= 20);
    # min() keeps the ceiling at the cap whatever n is.
    ceiling = min(LLM_RETRY_BACKOFF_CAP_S, LLM_RETRY_BACKOFF_BASE_S * 2.0 ** min(exponent, 64))
    return random.uniform(0, ceiling), WAIT_SOURCE_EXPONENTIAL_JITTER


def _seconds(text: str) -> float | None:
    try:
        value = float(text)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _http_date(text: str) -> datetime | None:
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:  # asctime dates carry no zone: UTC (RFC 9110)
        when = when.replace(tzinfo=UTC)
    return when


def _http_date_seconds(text: str) -> float | None:
    when = _http_date(text)
    if when is None:
        return None
    try:
        return max((when - datetime.now(UTC)).total_seconds(), 0.0)
    except OverflowError:  # pragma: no cover — datetime arithmetic bound
        return None


# A reset header's value, in the forms providers send.
_PLAIN_NUMBER = re.compile(r"^\d+(?:\.\d+)?$")
# Go / OpenAI durations: "1m30s", "6ms", "2h0m0s", "500ms".
_GO_DURATION = re.compile(r"^(?:\d+(?:\.\d+)?(?:ns|us|\u00b5s|ms|s|m|h))+$")
_GO_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ns|us|\u00b5s|ms|s|m|h)")
_GO_UNIT_SECONDS = {
    "ns": 1e-9,
    "us": 1e-6,
    "\u00b5s": 1e-6,
    "ms": 1e-3,
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
}


def parse_reset_time(text: str | None, now: datetime | None = None) -> datetime | None:
    """The moment a rate-limit reset header names, as an aware UTC datetime,
    else ``None``. Pure: *now* (default: the clock) anchors the
    relative forms. Forms, tried in order:

    - a plain number: ``>= 1e12`` an epoch in milliseconds, ``>= 1e9`` an
      epoch in seconds, below that seconds from *now*;
    - a Go / OpenAI duration from *now* (``1m30s``, ``6ms``, ``2h0m0s``);
    - RFC 3339 / ISO 8601 (Anthropic) — no zone reads as UTC;
    - an HTTP date.

    A moment in the past is returned as is (the caller reads it as no wait).
    Garbage, a negative, an overflow, or a moment more than
    ``LLM_RATE_LIMIT_RESET_MAX_SECONDS`` away gives ``None``."""
    if not isinstance(text, str):
        return None
    value = text.strip()
    if not value:
        return None
    now = now or datetime.now(UTC)
    when: datetime | None = None
    try:
        if _PLAIN_NUMBER.match(value):
            number = float(value)
            if not math.isfinite(number):
                return None
            if number >= LLM_RATE_LIMIT_RESET_EPOCH_MS_MIN:
                when = datetime.fromtimestamp(number / 1000.0, UTC)
            elif number >= LLM_RATE_LIMIT_RESET_EPOCH_S_MIN:
                when = datetime.fromtimestamp(number, UTC)
            else:
                when = now + timedelta(seconds=number)
        elif _GO_DURATION.match(value):
            seconds = sum(
                float(amount) * _GO_UNIT_SECONDS[unit]
                for amount, unit in _GO_DURATION_PART.findall(value)
            )
            if not math.isfinite(seconds):
                return None
            when = now + timedelta(seconds=seconds)
        else:
            try:
                when = datetime.fromisoformat(value)
            except ValueError:
                when = _http_date(value)
            if when is not None and when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
        if when is None:
            return None
        if (when - now).total_seconds() > LLM_RATE_LIMIT_RESET_MAX_SECONDS:
            return None
    except (OverflowError, ValueError, OSError):
        return None
    return when


def _gemini_retry_delay(body: bytes | str | None) -> float | None:
    """Gemini's ``RetryInfo.retryDelay`` from an error body
    (``{"error": {"details": [{"@type": "…RetryInfo", "retryDelay": "17s"}]}}``,
    sometimes wrapped in a one-element list)."""
    if not body:
        return None
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        return None
    if isinstance(data, list) and data:
        data = data[0]
    error = data.get("error") if isinstance(data, dict) else None
    details = error.get("details") if isinstance(error, dict) else None
    if not isinstance(details, list):
        return None
    for detail in details:
        if not isinstance(detail, dict):
            continue
        delay = detail.get("retryDelay")
        if isinstance(delay, str) and (
            detail.get("@type") == _RETRY_INFO_TYPE or "@type" not in detail
        ):
            match = _DURATION.match(delay)
            if match:
                return _seconds(match.group(1))
    return None


def requested_wait_seconds(
    headers: Mapping[str, str] | None, body: bytes | str | None = None
) -> float | None:
    """The wait the provider asked for, in seconds, else ``None``. Sources,
    in order: ``retry-after-ms`` (OpenAI); ``retry-after`` (seconds or an
    HTTP-date — a date in the past is 0); Gemini's body
    ``RetryInfo.retryDelay``. A value that does not parse (or overflows) is
    ignored, as if absent. *headers* is case-insensitive (httpx)."""
    if headers is not None:
        ms = headers.get("retry-after-ms")
        if ms:
            value = _seconds(ms)
            if value is not None:
                return value / 1000.0
        after = headers.get("retry-after")
        if after:
            value = _seconds(after)
            if value is None:
                value = _http_date_seconds(after)
            if value is not None:
                return value
    return _gemini_retry_delay(body)


@dataclass(frozen=True)
class RequestedWait:
    """The wait the provider asked for: ``seconds``, and what said so
    (``WAIT_SOURCE_RETRY_AFTER`` or ``WAIT_SOURCE_RATE_LIMIT_RESET``)."""

    seconds: float
    source: str


def exhausted_reset_seconds(
    headers: Mapping[str, str] | None, now: datetime | None = None
) -> float | None:
    """Seconds until the latest reset of an exhausted quota, else ``None``
    a ``*-remaining`` header equal to 0 whose PAIRED
     ``*-reset`` header (same index in the two allow-lists) parses. A reset
     at or before *now* is contradictory with a 0 remaining (clock skew) and
     is ignored. With several exhausted, the latest wins."""
    if headers is None:
        return None
    now = now or datetime.now(UTC)
    latest: float | None = None
    for remaining_name, reset_name in zip(
        LLM_RATE_LIMIT_REMAINING_HEADERS, LLM_RATE_LIMIT_RESET_HEADERS, strict=True
    ):
        remaining = headers.get(remaining_name)
        if not isinstance(remaining, str) or not _PLAIN_NUMBER.match(remaining.strip()):
            continue
        if float(remaining) != 0:
            continue
        when = parse_reset_time(headers.get(reset_name), now)
        if when is None:
            continue
        seconds = (when - now).total_seconds()
        if seconds <= 0:
            # A reset at or before now while `remaining` is still 0 is
            # contradictory (clock skew): not a requested wait.
            continue
        latest = seconds if latest is None else max(latest, seconds)
    return latest


def requested_wait(
    headers: Mapping[str, str] | None,
    body: bytes | str | None = None,
    now: datetime | None = None,
) -> RequestedWait | None:
    """The wait a temporary error asks for: an explicit
    Retry-After (``requested_wait_seconds``) always wins; else an exhausted
    quota's reset (``exhausted_reset_seconds``); else ``None``."""
    explicit = requested_wait_seconds(headers, body)
    if explicit is not None:
        return RequestedWait(explicit, WAIT_SOURCE_RETRY_AFTER)
    reset = exhausted_reset_seconds(headers, now)
    if reset is not None:
        return RequestedWait(reset, WAIT_SOURCE_RATE_LIMIT_RESET)
    return None


def rate_limit_info(
    headers: Mapping[str, str] | None, now: datetime | None = None
) -> dict[str, Any] | None:
    """``{retry_after, remaining, reset, reset_at}`` from the allow-listed
    rate-limit headers, for Detailed view. ``retry_after``
    is the raw header (``retry-after-ms`` as ``"<n>ms"``); ``remaining`` and
    ``reset`` map each present header to its raw value, and ``reset_at``
    maps each reset header that parses to the moment it names (ISO 8601,
    UTC — parsed once here, relative to *now*, so a viewer never has to
    guess what a relative value was relative to). Each value is cut to a
    bounded length; keys with nothing are left out; ``None`` when empty."""
    if headers is None:
        return None

    def _value(name: str) -> str | None:
        raw = headers.get(name)
        if not isinstance(raw, str) or not raw.strip():
            return None
        return raw.strip()[:LLM_RATE_LIMIT_HEADER_MAX_CHARS]

    info: dict[str, Any] = {}
    for name in LLM_RATE_LIMIT_RETRY_AFTER_HEADERS:
        value = _value(name)
        if value is not None:
            info["retry_after"] = f"{value}ms" if name == "retry-after-ms" else value
            break
    for key, names in (
        ("remaining", LLM_RATE_LIMIT_REMAINING_HEADERS),
        ("reset", LLM_RATE_LIMIT_RESET_HEADERS),
    ):
        values = {n: v for n in names if (v := _value(n)) is not None}
        if values:
            info[key] = values
    now = now or datetime.now(UTC)
    reset_at: dict[str, str] = {}
    for name, raw in info.get("reset", {}).items():
        when = parse_reset_time(raw, now)
        if when is not None:
            reset_at[name] = (
                when.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
            )
    if reset_at:
        info["reset_at"] = reset_at
    return info or None


# ---------------------------------------------------------------------------
# One model call's budget, shared by both levels
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RetryEvent:
    """One retry about to happen — what the ``llm_retrying`` trace row and
    the ``recovery`` frame carry. ``attempt`` is the retry's number
    (1-based) of ``max_attempts`` (= the model's ``max_retries``)."""

    attempt: int
    max_attempts: int
    wait_ms: int
    wait_source: str
    status_code: int | None
    error: str | None
    rate_limit: dict[str, Any] | None = None
    level: str = "transport"  # "transport" | "loop"
    # Set by the loop level, which sees the provider error itself: the
    # model the error names and an in-stream error's kind.
    model_name: str | None = None
    error_kind: str | None = None


@dataclass
class RetryCall:
    """The retry budget of ONE model call (``retry_call``). ``remaining``
    retries are left; both levels take from it. ``over_cap_wait_ms`` is set
    by the transport when it stopped because the provider asked for a wait
    longer than the model's ``retry_after_max_seconds`` — the call's failure
    then goes to the backups (``retry_after_exceeds_cap``) with no retry at
    the loop level either. ``on_retry`` (set by the engine) writes the trace
    row and so the ``recovery`` frame, and counts the retry in the step's
    ``llm_step_models`` row; ``None`` (no turn) retries silently."""

    policy: RetryPolicy
    remaining: int
    on_retry: Callable[[RetryEvent], Awaitable[None]] | None = None
    over_cap_wait_ms: int | None = None
    # What the over-cap wait came from (``retry_after`` | ``rate_limit_reset``).
    over_cap_wait_source: str = WAIT_SOURCE_RETRY_AFTER
    # Run before every retry WAIT, at either level:
    # the engine commits the caller's DB session there, so a wait — up to
    # an hour per retry — never pins a pooled connection "idle in
    # transaction". ``None``: nothing to release.
    before_wait: Callable[[], Awaitable[None]] | None = None
    # A reply that ended on the model's output limit gets at most
    # ONE retry on the same model, within its retry budget (an identical call
    # usually ends the same way, so the backups are the useful part; a model
    # whose admin set max_retries=0 gets none).
    # The output-retries limit shares this flag: a run that exhausted pydantic-ai's output
    # retries is the same kind of failure (re-asking the same model rarely
    # helps), so ONE such retry per call, whichever of the two it was.
    output_limit_retried: bool = False

    @property
    def settings(self) -> RetrySettings:
        return self.policy.settings

    @property
    def used(self) -> int:
        return self.settings.max_retries - self.remaining

    def take(self) -> int:
        """Spend one retry of the budget; return its number (1-based)."""
        self.remaining -= 1
        return self.used

    async def release(self) -> None:
        """Run ``before_wait`` — called right before a retry's wait. Never
        raises: a failed release must not turn a
        retryable error into a crash — the wait and the retry go ahead."""
        if self.before_wait is None:
            return
        try:
            await self.before_wait()
        except Exception:  # noqa: BLE001 — a release failure never fails the call
            logger.warning(
                "Releasing the caller's session before a retry wait failed", exc_info=True
            )

    async def notify(self, event: RetryEvent) -> None:
        if self.on_retry is None:
            return
        try:
            await self.on_retry(event)
        except Exception:  # noqa: BLE001 — a trace failure never fails the call
            logger.warning("Writing the llm_retrying row failed", exc_info=True)


_retry_call: ContextVar[RetryCall | None] = ContextVar("_retry_call", default=None)


@contextlib.contextmanager
def retry_call(
    policy: RetryPolicy,
    *,
    on_retry: Callable[[RetryEvent], Awaitable[None]] | None = None,
    before_wait: Callable[[], Awaitable[None]] | None = None,
) -> Iterator[RetryCall]:
    """Open the budget of one model call on a model with *policy* — every
    HTTP request the call makes, at either level, takes from it.
    *before_wait* runs before each retry's wait."""
    call = RetryCall(
        policy=policy,
        remaining=policy.settings.max_retries,
        on_retry=on_retry,
        before_wait=before_wait,
    )
    token = _retry_call.set(call)
    try:
        yield call
    finally:
        _retry_call.reset(token)


def current_retry_call(policy: RetryPolicy) -> RetryCall | None:
    """The open model call's budget when it belongs to a model with
    *policy* (a transport is per model), else ``None``."""
    call = _retry_call.get()
    return call if call is not None and call.policy is policy else None
