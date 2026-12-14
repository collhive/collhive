"""An exhausted quota's reset counts as the requested wait.

The pure parser (``parse_reset_time``), the header pairing
(``exhausted_reset_seconds``), the precedence (``requested_wait``), and the
end-to-end behaviour through the real transport and run loop against the
scripted wire (``backend/tests/fixtures/llm_wire.py``).
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import httpx2
import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError

from backend.agents.llm import (
    Backup,
    LLMTransientError,
    run_agent_with_retry,
    run_agent_with_retry_fallback,
)
from backend.constants import (
    LLM_RATE_LIMIT_REMAINING_HEADERS,
    LLM_RATE_LIMIT_RESET_HEADERS,
    llm_transient_detail,
)
from backend.db.constants import ProviderKind, RetryWaitStrategy, TraceEventType
from backend.providers.registry import _build_model
from backend.providers.retry_policy import (
    RetrySettings,
    exhausted_reset_seconds,
    parse_reset_time,
    rate_limit_info,
    requested_wait,
    retry_call,
    retry_policy_of,
)
from backend.tests.fixtures.llm_wire import ERROR, URL, completion
from backend.tests.fixtures.provider_kinds import sdk_base_url_env_cleared  # noqa: F401

NOW = datetime(2026, 10, 14, 14, 30, 0, tzinfo=UTC)
MIDNIGHT = datetime(2026, 10, 15, 0, 0, 0, tzinfo=UTC)  # 9.5 h ahead
NINE_H_MS = str(int((NOW + timedelta(hours=9)).timestamp() * 1000))


def _h(**headers: str) -> httpx2.Headers:
    return httpx2.Headers({k.replace("_", "-"): v for k, v in headers.items()})


# ---------------------------------------------------------------------------
# The parser
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # epoch milliseconds and its boundary
        ("1792022400000", MIDNIGHT),
        ("1000000000000", datetime.fromtimestamp(1e9, UTC)),
        # epoch seconds and its boundary
        ("1792022400", MIDNIGHT),
        ("1000000000", datetime.fromtimestamp(1e9, UTC)),
        # relative seconds, whole and fractional; just under the epoch floor
        ("0", NOW),
        ("30", NOW + timedelta(seconds=30)),
        ("1.5", NOW + timedelta(seconds=1.5)),
        ("999999999", None),  # ~31 years away: over the sanity bound
        # Go / OpenAI durations
        ("12s", NOW + timedelta(seconds=12)),
        ("1m30s", NOW + timedelta(seconds=90)),
        ("6ms", NOW + timedelta(milliseconds=6)),
        ("2h0m0s", NOW + timedelta(hours=2)),
        ("500ms", NOW + timedelta(milliseconds=500)),
        ("1.5s", NOW + timedelta(seconds=1.5)),
        ("1h2m3s", NOW + timedelta(seconds=3723)),
        # RFC 3339 / ISO 8601
        ("2026-10-15T00:00:00Z", MIDNIGHT),
        ("2026-10-14T20:00:00-04:00", MIDNIGHT),
        ("2026-10-15T00:00:00.250Z", MIDNIGHT + timedelta(milliseconds=250)),
        ("2026-10-15T00:00:00", MIDNIGHT),  # no zone reads as UTC
        # HTTP date
        ("Thu, 15 Oct 2026 00:00:00 GMT", MIDNIGHT),
        # surrounding whitespace
        ("  12s ", NOW + timedelta(seconds=12)),
        # in the past: returned as is (the caller reads it as no wait)
        ("1700000000000", datetime.fromtimestamp(1.7e9, UTC)),
        ("2020-01-01T00:00:00Z", datetime(2020, 1, 1, tzinfo=UTC)),
    ],
)
def test_parse_reset_time_every_format(text, expected):
    assert parse_reset_time(text, NOW) == expected


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "   ",
        "garbage",
        "-5",
        "-1792022400000",
        "NaN",
        "inf",
        "1e400",
        "9" * 400,  # float overflow
        "99999999999999999999999",  # epoch overflow
        "1792022400000000000",  # ns epoch: far past the sanity bound
        "5000000000000",  # year ~2128: over the bound
        "9999-12-31T23:59:59Z",
        "12x",
        "1h-2m",
        "Thu, 99 Foo 2026 00:00:00 GMT",
        "1m30",  # a unit is missing
        123,
    ],
)
def test_parse_reset_time_ignores_garbage_overflow_and_negatives(text):
    assert parse_reset_time(text, NOW) is None


def test_parse_reset_time_uses_the_clock_by_default():
    before = datetime.now(UTC)
    when = parse_reset_time("60")
    assert when is not None
    assert 59 <= (when - before).total_seconds() <= 61


# ---------------------------------------------------------------------------
# Pairing, gate, and which reset
# ---------------------------------------------------------------------------


def test_the_allow_lists_are_parallel():
    assert len(LLM_RATE_LIMIT_REMAINING_HEADERS) == len(LLM_RATE_LIMIT_RESET_HEADERS)
    for rem, reset in zip(
        LLM_RATE_LIMIT_REMAINING_HEADERS, LLM_RATE_LIMIT_RESET_HEADERS, strict=True
    ):
        assert rem.replace("remaining", "") == reset.replace("reset", ""), (rem, reset)


def test_an_exhausted_pair_gives_the_seconds_to_its_reset():
    headers = _h(x_ratelimit_remaining="0", x_ratelimit_reset="1792022400000")
    assert exhausted_reset_seconds(headers, NOW) == pytest.approx(9.5 * 3600)


@pytest.mark.parametrize(
    "headers",
    [
        # remaining above 0: today's backoff
        {"x-ratelimit-remaining": "3", "x-ratelimit-reset": "1792022400000"},
        {"x-ratelimit-remaining": "1", "x-ratelimit-reset": "30"},
        # no reset, or one that does not parse
        {"x-ratelimit-remaining": "0"},
        {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "soon"},
        {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "-4"},
        # remaining is not a number
        {"x-ratelimit-remaining": "none", "x-ratelimit-reset": "30"},
        # a reset alone
        {"x-ratelimit-reset": "30"},
        # the PAIRING: a different family's reset does not belong to it
        {"x-ratelimit-remaining": "0", "x-ratelimit-reset-requests": "30"},
        {"x-ratelimit-remaining-requests": "0", "x-ratelimit-reset-tokens": "30"},
        {"anthropic-ratelimit-requests-remaining": "0", "anthropic-ratelimit-tokens-reset": "30"},
        # a non-allow-listed header is never used
        {"x-other-remaining": "0", "x-other-reset": "30"},
    ],
)
def test_no_exhausted_pair_means_no_requested_wait(headers):
    assert exhausted_reset_seconds(httpx2.Headers(headers), NOW) is None
    assert requested_wait(httpx2.Headers(headers), None, NOW) is None


@pytest.mark.parametrize(
    "rem_name,reset_name",
    list(zip(LLM_RATE_LIMIT_REMAINING_HEADERS, LLM_RATE_LIMIT_RESET_HEADERS, strict=True)),
)
def test_every_family_pairs_its_own_reset(rem_name, reset_name):
    headers = httpx2.Headers({rem_name: "0", reset_name: "45s"})
    assert exhausted_reset_seconds(headers, NOW) == pytest.approx(45)


def test_the_latest_of_several_exhausted_resets_wins():
    headers = _h(
        x_ratelimit_remaining_requests="0",
        x_ratelimit_reset_requests="6s",
        x_ratelimit_remaining_tokens="0",
        x_ratelimit_reset_tokens="1m30s",
        anthropic_ratelimit_tokens_remaining="12",  # not exhausted: ignored
        anthropic_ratelimit_tokens_reset="2026-10-20T00:00:00Z",
    )
    assert exhausted_reset_seconds(headers, NOW) == pytest.approx(90)


def test_an_unparseable_exhausted_pair_does_not_hide_a_parseable_one():
    headers = _h(
        x_ratelimit_remaining_requests="0",
        x_ratelimit_reset_requests="???",
        x_ratelimit_remaining_tokens="0",
        x_ratelimit_reset_tokens="20s",
    )
    assert exhausted_reset_seconds(headers, NOW) == pytest.approx(20)


@pytest.mark.parametrize("reset", ["1700000000000", "0", "0s", "2020-01-01T00:00:00Z"])
def test_a_reset_at_or_before_now_is_not_a_requested_wait(reset):
    """remaining 0 with a reset already past is contradictory (clock skew)."""
    headers = _h(x_ratelimit_remaining="0", x_ratelimit_reset=reset)
    assert exhausted_reset_seconds(headers, NOW) is None
    assert requested_wait(headers, None, NOW) is None


def test_a_past_reset_does_not_hide_a_future_one():
    headers = _h(
        x_ratelimit_remaining_requests="0",
        x_ratelimit_reset_requests="1700000000000",
        x_ratelimit_remaining_tokens="0",
        x_ratelimit_reset_tokens="20s",
    )
    assert exhausted_reset_seconds(headers, NOW) == pytest.approx(20)


def test_remaining_zero_point_zero_counts_as_zero():
    assert exhausted_reset_seconds(_h(x_ratelimit_remaining="0.0", x_ratelimit_reset="5"), NOW) == 5


def test_an_explicit_retry_after_beats_the_reset():
    base = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1792022400000"}
    for extra, seconds in (
        ({"retry-after-ms": "1500"}, 1.5),
        ({"retry-after": "17"}, 17.0),
    ):
        got = requested_wait(httpx2.Headers({**base, **extra}), None, NOW)
        assert (got.seconds, got.source) == (seconds, "retry_after")
    # Gemini's body delay is an explicit Retry-After too
    body = {"error": {"details": [{"retryDelay": "9s"}]}}

    got = requested_wait(httpx2.Headers(base), json.dumps(body), NOW)
    assert (got.seconds, got.source) == (9.0, "retry_after")


def test_the_reset_is_the_source_when_nothing_else_asked():
    got = requested_wait(
        _h(x_ratelimit_remaining="0", x_ratelimit_reset="1792022400000"), None, NOW
    )
    assert got.source == "rate_limit_reset"
    assert got.seconds == pytest.approx(9.5 * 3600)


def test_an_unusable_retry_after_falls_through_to_the_reset():
    headers = _h(retry_after="abc", x_ratelimit_remaining="0", x_ratelimit_reset="30")
    assert requested_wait(headers, None, NOW).source == "rate_limit_reset"


def test_rate_limit_info_carries_the_parsed_reset_at():
    info = rate_limit_info(
        _h(
            x_ratelimit_remaining="0",
            x_ratelimit_reset="1792022400000",
            x_ratelimit_reset_tokens="1m30s",
            x_ratelimit_reset_requests="garbage",
        ),
        NOW,
    )
    assert info["reset"]["x-ratelimit-reset"] == "1792022400000"  # the raw value stays
    assert info["reset_at"] == {
        "x-ratelimit-reset": "2026-10-15T00:00:00Z",
        "x-ratelimit-reset-tokens": "2026-10-14T14:31:30Z",
    }


# ---------------------------------------------------------------------------
# End to end through the real transport and the run loop
# ---------------------------------------------------------------------------


def _model(name: str = "some-model", **settings):
    return _build_model(
        name,
        ProviderKind.OPENAI_COMPATIBLE,
        URL,
        "sk-dummy",
        retry_settings=RetrySettings(**settings),
    )


def _exhausted(reset: str) -> dict[str, str]:
    return {"x-ratelimit-remaining": "0", "x-ratelimit-reset": reset}


def _ms_ahead(seconds: float) -> str:
    return str(int((time.time() + seconds) * 1000))


class _Rows:
    def __init__(self) -> None:
        self.all: list[tuple[TraceEventType, dict | None]] = []

    def write(self, audit_event_id, sequence, event_type, actor, payload=None):
        self.all.append((event_type, payload))

    def write_step(self, audit_event_id, sequence, event_type, actor, payload, stream_payload):
        self.all.append((event_type, payload))

    def of(self, event_type: TraceEventType) -> list[dict]:
        return [p for t, p in self.all if t == event_type]


@pytest.fixture
def rows():
    r = _Rows()
    with (
        patch("backend.agents.llm.write_trace_event", side_effect=r.write),
        patch("backend.agents.llm.write_trace_event_streamed_as", side_effect=r.write_step),
        patch("random.uniform", return_value=0.0),
    ):
        yield r


def _trace() -> dict:
    return {"audit_event_id": uuid4(), "seq": [0], "actor": "supervisor"}


@pytest.mark.usefixtures("sdk_base_url_env_cleared")
@pytest.mark.asyncio
async def test_an_exhausted_quota_over_the_cap_makes_one_call_then_the_backup(wire, waits, rows):
    """Remaining 0, a reset 9 h ahead, no Retry-After, a
    120 s cap: exactly one request to the model, then the backup."""
    wire.script((429, ERROR, _exhausted(_ms_ahead(9 * 3600))), (200, completion("backup"), None))
    result = await run_agent_with_retry_fallback(
        Agent(_model("p", max_retries=10, retry_after_max_seconds=120)),
        "hi",
        backups=[Backup.of(_model("b"))],
        **_trace(),
    )
    assert result.output == "backup"
    assert len(wire.requests) == 2
    assert waits == []
    assert rows.of(TraceEventType.LLM_RETRYING) == []
    (hop,) = rows.of(TraceEventType.LLM_FALLBACK)
    assert hop["reason"] == "retry_after_exceeds_cap"
    assert hop["wait_source"] == "rate_limit_reset"
    assert 9 * 3600 * 1000 - 5000 <= hop["requested_wait_ms"] <= 9 * 3600 * 1000 + 5000


@pytest.mark.usefixtures("sdk_base_url_env_cleared")
@pytest.mark.unattributed_model_calls("a transport probe, no turn")
@pytest.mark.asyncio
async def test_the_transport_marks_the_call_when_the_reset_is_over_the_cap(wire, waits):
    wire.script((429, ERROR, _exhausted(_ms_ahead(9 * 3600))), (200, completion(), None))
    model = _model(max_retries=3, retry_after_max_seconds=120)
    with retry_call(retry_policy_of(model)) as call:
        with pytest.raises(ModelHTTPError):
            await Agent(model).run("hi")
    assert len(wire.requests) == 1
    assert call.over_cap_wait_source == "rate_limit_reset"
    assert call.remaining == 3  # nothing spent


@pytest.mark.usefixtures("sdk_base_url_env_cleared")
@pytest.mark.asyncio
async def test_the_loop_stops_on_the_over_cap_reset_with_no_backup(wire, waits, rows):
    wire.script((429, ERROR, _exhausted("2h0m0s")))
    with pytest.raises(LLMTransientError) as caught:
        await run_agent_with_retry_fallback(
            Agent(_model(max_retries=10, retry_after_max_seconds=120)), "hi", **_trace()
        )
    assert len(wire.requests) == 1
    assert caught.value.reason == "retry_after_exceeds_cap"
    assert caught.value.requested_wait_source == "rate_limit_reset"
    assert caught.value.requested_wait_ms == 7_200_000


@pytest.mark.usefixtures("sdk_base_url_env_cleared")
@pytest.mark.asyncio
async def test_a_reset_under_the_cap_is_waited_exactly(wire, waits, rows):
    wire.script((429, ERROR, _exhausted("45s")), (200, completion("ok"), None))
    result = await run_agent_with_retry(
        Agent(_model(max_retries=3, retry_after_max_seconds=120)), "hi", **_trace()
    )
    assert result.output == "ok"
    assert waits == [pytest.approx(45.0, abs=0.01)]
    (row,) = rows.of(TraceEventType.LLM_RETRYING)
    assert row["wait_source"] == "rate_limit_reset"
    assert row["wait_ms"] == pytest.approx(45_000, abs=10)
    assert row["rate_limit"]["reset"] == {"x-ratelimit-reset": "45s"}  # raw kept
    assert "x-ratelimit-reset" in row["rate_limit"]["reset_at"]


@pytest.mark.usefixtures("sdk_base_url_env_cleared")
@pytest.mark.asyncio
async def test_a_reset_exactly_at_the_cap_is_waited(wire, waits, rows):
    wire.script((429, ERROR, _exhausted("120")), (200, completion("ok"), None))
    await run_agent_with_retry(
        Agent(_model(max_retries=3, retry_after_max_seconds=120)), "hi", **_trace()
    )
    assert waits == [pytest.approx(120.0, abs=0.01)]


@pytest.mark.usefixtures("sdk_base_url_env_cleared")
@pytest.mark.asyncio
async def test_a_reset_in_the_past_keeps_the_models_own_wait_rule(wire, waits, rows):
    """Never a 0 s instant retry: the model's backoff / fixed wait applies."""
    wire.script((429, ERROR, _exhausted("1700000000000")), (200, completion("ok"), None))
    await run_agent_with_retry(
        Agent(_model(max_retries=3, wait_strategy=RetryWaitStrategy.FIXED, fixed_wait_seconds=5)),
        "hi",
        **_trace(),
    )
    assert waits == [5.0]
    (row,) = rows.of(TraceEventType.LLM_RETRYING)
    assert row["wait_source"] == "fixed"


@pytest.mark.usefixtures("sdk_base_url_env_cleared")
@pytest.mark.asyncio
async def test_retry_after_beats_the_reset_end_to_end(wire, waits, rows):
    headers = {**_exhausted(_ms_ahead(9 * 3600)), "retry-after": "7"}
    wire.script((429, ERROR, headers), (200, completion("ok"), None))
    await run_agent_with_retry(
        Agent(_model(max_retries=3, retry_after_max_seconds=120)), "hi", **_trace()
    )
    assert waits == [7.0]
    (row,) = rows.of(TraceEventType.LLM_RETRYING)
    assert row["wait_source"] == "retry_after"


@pytest.mark.usefixtures("sdk_base_url_env_cleared")
@pytest.mark.asyncio
async def test_remaining_above_zero_keeps_the_backoff(wire, waits, rows):
    headers = {"x-ratelimit-remaining": "4", "x-ratelimit-reset": _ms_ahead(9 * 3600)}
    wire.script((429, ERROR, headers), (200, completion("ok"), None))
    await run_agent_with_retry(
        Agent(
            _model(
                max_retries=3,
                retry_after_max_seconds=120,
                wait_strategy=RetryWaitStrategy.FIXED,
                fixed_wait_seconds=5,
            )
        ),
        "hi",
        **_trace(),
    )
    assert waits == [5.0]
    (row,) = rows.of(TraceEventType.LLM_RETRYING)
    assert row["wait_source"] == "fixed"


@pytest.mark.usefixtures("sdk_base_url_env_cleared")
@pytest.mark.asyncio
async def test_an_unparseable_reset_keeps_the_backoff(wire, waits, rows):
    wire.script((429, ERROR, _exhausted("soon")), (200, completion("ok"), None))
    await run_agent_with_retry(
        Agent(
            _model(
                max_retries=3,
                wait_strategy=RetryWaitStrategy.FIXED,
                fixed_wait_seconds=5,
            )
        ),
        "hi",
        **_trace(),
    )
    assert waits == [5.0]
    (row,) = rows.of(TraceEventType.LLM_RETRYING)
    assert row["wait_source"] == "fixed"


@pytest.mark.usefixtures("sdk_base_url_env_cleared")
@pytest.mark.asyncio
async def test_a_permanent_status_with_an_exhausted_quota_is_not_retried(wire, waits, rows):
    wire.script((401, ERROR, _exhausted("30")), (200, completion("ok"), None))
    with pytest.raises(ModelHTTPError):
        await run_agent_with_retry(Agent(_model(max_retries=3)), "hi", **_trace())
    assert len(wire.requests) == 1


@pytest.mark.usefixtures("sdk_base_url_env_cleared")
@pytest.mark.asyncio
async def test_honor_retry_after_off_ignores_the_reset_too(wire, waits, rows):
    wire.script((429, ERROR, _exhausted(_ms_ahead(9 * 3600))), (200, completion("ok"), None))
    await run_agent_with_retry(
        Agent(
            _model(
                max_retries=3,
                honor_retry_after=False,
                retry_after_max_seconds=120,
                wait_strategy=RetryWaitStrategy.FIXED,
                fixed_wait_seconds=5,
            )
        ),
        "hi",
        **_trace(),
    )
    assert waits == [5.0]


def test_the_transient_detail_words_an_exhausted_quota_apart_from_a_retry_after():
    quota = llm_transient_detail(34_320_000, "rate_limit_reset")
    assert "usage quota is used up and resets in 9 h 32 min" in quota
    assert "ask your administrator to add a backup model" in quota
    assert "asked to wait" not in quota
    for source in ("retry_after", None):
        text = llm_transient_detail(34_320_000, source)
        assert "busy and asked to wait 9 h 32 min" in text
    assert llm_transient_detail(None, "rate_limit_reset") == (
        "The AI model is temporarily unavailable. Please try again in a moment."
    )
