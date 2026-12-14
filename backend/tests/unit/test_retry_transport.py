"""The transport level of a model's retries.

Each model is built by ``_build_model`` with its own retry settings and run
through pydantic-ai against a scripted wire — the httpx / httpx2
connection transport (``AsyncHTTPTransport.handle_async_request``) answers
from a queue, so every request the SDK and CollHive's transport make is
counted. The transport's wait is patched (``retry_transport._sleep``) and
recorded, so a Retry-After of an hour costs nothing.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx2
import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError

from backend.constants import LLM_RETRY_BACKOFF_CAP_S
from backend.db.constants import ProviderKind, RetryWaitStrategy
from backend.providers.registry import _build_model
from backend.providers.retry_policy import (
    RetryEvent,
    RetrySettings,
    backoff_wait,
    rate_limit_info,
    requested_wait_seconds,
    retry_call,
    retry_policy_of,
)
from backend.tests.fixtures.llm_wire import ERROR, URL, completion
from backend.tests.fixtures.provider_kinds import sdk_base_url_env_cleared  # noqa: F401

pytestmark = [
    pytest.mark.usefixtures("sdk_base_url_env_cleared"),
    pytest.mark.unattributed_model_calls("a transport probe, no turn"),
]


def _model(kind: str = "openai_compatible", **settings):
    model_id = "openai/gpt-4o" if kind in ("openrouter", "vercel") else "some-model"
    return _build_model(
        model_id, ProviderKind(kind), URL, "sk-dummy", retry_settings=RetrySettings(**settings)
    )


async def _run(model):
    return await Agent(model).run("hi")


# ---------------------------------------------------------------------------
# Every kind with an HTTP client of ours retries in its transport
# ---------------------------------------------------------------------------

_TRANSPORT_KINDS = [
    k.value for k in ProviderKind if k not in (ProviderKind.XAI, ProviderKind.HUGGINGFACE)
]


@pytest.mark.parametrize("kind", _TRANSPORT_KINDS)
@pytest.mark.asyncio
async def test_every_kind_retries_a_503_in_its_transport(kind, wire, waits):
    """``max_retries=2``: a provider that stays at 503 gets exactly 3
    requests (no context open: the transport's own per-request budget)."""
    wire.script((503, ERROR, None))
    with pytest.raises((ModelAPIError, Exception)):
        await _run(_model(kind, max_retries=2, wait_strategy=RetryWaitStrategy.FIXED))
    assert len(wire.requests) == 3, (kind, wire.requests)
    assert waits == [5.0, 5.0]


@pytest.mark.asyncio
async def test_hugging_face_has_no_transport_level(wire, waits):
    """Hugging Face's SDK takes no HTTP client: no transport retry — its
    retries are the engine loop's (``backend.agents.llm``)."""
    wire.script((503, ERROR, None))
    with pytest.raises(Exception):  # noqa: B017 — the SDK's own error type
        await _run(_model("huggingface", max_retries=2))
    assert len(wire.requests) == 1
    assert waits == []


# ---------------------------------------------------------------------------
# What is retried
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [429, 502, 503, 504, 529])
@pytest.mark.asyncio
async def test_a_temporary_status_is_retried_then_succeeds(status, wire, waits):
    wire.script((status, ERROR, None), (200, completion("fine"), None))
    result = await _run(_model(max_retries=3))
    assert result.output == "fine"
    assert len(wire.requests) == 2
    assert len(waits) == 1


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422, 500])
@pytest.mark.asyncio
async def test_a_permanent_status_is_never_retried(status, wire, waits):
    wire.script((status, ERROR, None), (200, completion(), None))
    with pytest.raises(ModelHTTPError) as caught:
        await _run(_model(max_retries=3))
    assert caught.value.status_code == status
    assert len(wire.requests) == 1
    assert waits == []


@pytest.mark.asyncio
async def test_a_connection_failure_before_any_response_is_retried(wire, waits):
    wire.script(httpx2.ConnectError("refused"), (200, completion("back"), None))
    result = await _run(_model(max_retries=1))
    assert result.output == "back"
    assert len(wire.requests) == 2


@pytest.mark.asyncio
async def test_the_last_temporary_response_reaches_the_sdk_as_its_status_error(wire, waits):
    """When the budget is spent the transport hands the response back (no
    ``RetryError``): the SDK raises its own 429 — headers included."""
    wire.script((429, ERROR, {"x-ratelimit-remaining-requests": "0"}))
    with pytest.raises(ModelHTTPError) as caught:
        await _run(_model(max_retries=1))
    assert caught.value.status_code == 429
    assert len(wire.requests) == 2


# ---------------------------------------------------------------------------
# Retry-After
# ---------------------------------------------------------------------------


def _http_date(seconds_from_now: int) -> str:
    return format_datetime(datetime.now(UTC) + timedelta(seconds=seconds_from_now), usegmt=True)


@pytest.mark.parametrize(
    ("headers", "body", "expected"),
    [
        ({"retry-after-ms": "1500"}, ERROR, 1.5),
        ({"retry-after": "17"}, ERROR, 17.0),
        ({"retry-after-ms": "250", "retry-after": "9"}, ERROR, 0.25),  # -ms first
        (
            None,
            {
                "error": {
                    "code": 429,
                    "status": "RESOURCE_EXHAUSTED",
                    "details": [
                        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "17s"}
                    ],
                }
            },
            17.0,
        ),
    ],
)
@pytest.mark.asyncio
async def test_each_retry_after_form_is_honoured_when_on(headers, body, expected, wire, waits):
    wire.script((429, body, headers), (200, completion(), None))
    await _run(_model(max_retries=3))
    assert waits == [pytest.approx(expected)]


@pytest.mark.asyncio
async def test_an_http_date_retry_after_is_honoured(wire, waits):
    wire.script((429, ERROR, {"retry-after": _http_date(30)}), (200, completion(), None))
    await _run(_model(max_retries=3))
    assert len(waits) == 1
    assert 25 <= waits[0] <= 31


@pytest.mark.asyncio
async def test_retry_after_is_ignored_when_off(wire, waits):
    wire.script((429, ERROR, {"retry-after": "17"}), (200, completion(), None))
    await _run(
        _model(max_retries=3, honor_retry_after=False, wait_strategy=RetryWaitStrategy.FIXED)
    )
    assert waits == [5.0]


@pytest.mark.asyncio
async def test_retry_after_over_the_cap_stops_and_marks_the_call(wire, waits):
    """A requested wait over ``retry_after_max_seconds`` is not shortened to
    the cap: the transport stops, the SDK raises the 429, and the open call
    records the requested wait — for ``retry_after_exceeds_cap``."""
    wire.script((429, ERROR, {"retry-after": "3600"}), (200, completion(), None))
    model = _model(max_retries=3, retry_after_max_seconds=120)
    with retry_call(retry_policy_of(model)) as call:
        with pytest.raises(ModelHTTPError):
            await _run(model)
    assert len(wire.requests) == 1
    assert waits == []
    assert call.over_cap_wait_ms == 3_600_000
    assert call.remaining == 3  # nothing spent


@pytest.mark.asyncio
async def test_retry_after_at_the_cap_is_waited(wire, waits):
    wire.script((429, ERROR, {"retry-after": "120"}), (200, completion(), None))
    await _run(_model(max_retries=3, retry_after_max_seconds=120))
    assert waits == [120.0]


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"retry-after": "abc"}, None),
        ({"retry-after": "-5"}, None),
        ({"retry-after": "nan"}, None),
        ({"retry-after": "inf"}, None),
        ({"retry-after-ms": "1e400"}, None),
        ({"retry-after": "1e400"}, None),
        ({"retry-after": "Fri, 31 Dec 99999 23:59:59 GMT"}, None),
        ({"retry-after": _http_date(-60)}, 0.0),  # in the past: no wait
        ({}, None),
    ],
)
def test_retry_after_parsing_guards(headers, expected):
    assert requested_wait_seconds(httpx2.Headers(headers)) == expected


def test_a_far_http_date_parses_to_a_huge_wait_not_an_error():
    assert requested_wait_seconds(httpx2.Headers({"retry-after": _http_date(10**8)})) > 3600


# ---------------------------------------------------------------------------
# The wait rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("n", range(1, 22))
def test_exponential_jitter_stays_within_its_bounds(n, monkeypatch):
    settings = RetrySettings()
    ceiling = min(LLM_RETRY_BACKOFF_CAP_S, 2.0 ** (n - 1))
    monkeypatch.setattr("random.uniform", lambda a, b: b)
    assert backoff_wait(settings, n) == (ceiling, "exponential_jitter")
    monkeypatch.setattr("random.uniform", lambda a, b: a)
    assert backoff_wait(settings, n) == (0.0, "exponential_jitter")
    monkeypatch.undo()
    for _ in range(50):
        wait, _source = backoff_wait(settings, n)
        assert 0.0 <= wait <= ceiling


def test_fixed_waits_exactly_its_value():
    settings = RetrySettings(wait_strategy=RetryWaitStrategy.FIXED, fixed_wait_seconds=42)
    assert backoff_wait(settings, 1) == (42.0, "fixed")
    assert backoff_wait(settings, 9) == (42.0, "fixed")


def test_rate_limit_info_is_an_allow_list():
    headers = httpx2.Headers(
        {
            "retry-after-ms": "1200",
            "x-ratelimit-remaining-requests": "0",
            "anthropic-ratelimit-tokens-reset": "2026-10-12T10:00:00Z",
            "x-secret": "never",
            "x-ratelimit-reset-tokens": "x" * 500,
        }
    )
    assert rate_limit_info(headers) == {
        "retry_after": "1200ms",
        "remaining": {"x-ratelimit-remaining-requests": "0"},
        "reset": {
            "x-ratelimit-reset-tokens": "x" * 64,
            "anthropic-ratelimit-tokens-reset": "2026-10-12T10:00:00Z",
        },
        # What parses is also given as a moment; "xxx…" does not.
        "reset_at": {"anthropic-ratelimit-tokens-reset": "2026-10-12T10:00:00Z"},
    }
    assert rate_limit_info(httpx2.Headers({"content-type": "json"})) is None


# ---------------------------------------------------------------------------
# The call's budget and before_sleep
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_transport_takes_from_the_calls_budget_and_reports_each_retry(wire, waits):
    events: list[RetryEvent] = []

    async def _on_retry(event: RetryEvent) -> None:
        events.append(event)

    wire.script(
        (429, ERROR, {"retry-after": "2", "x-ratelimit-remaining-requests": "0"}),
        (503, ERROR, None),
        (200, completion(), None),
    )
    model = _model(max_retries=3, wait_strategy=RetryWaitStrategy.FIXED, fixed_wait_seconds=7)
    with retry_call(retry_policy_of(model), on_retry=_on_retry) as call:
        await _run(model)
    assert call.remaining == 1
    seen = [(e.attempt, e.max_attempts, e.wait_ms, e.wait_source, e.status_code) for e in events]
    assert seen == [
        (1, 3, 2000, "retry_after", 429),
        (2, 3, 7000, "fixed", 503),
    ]
    assert events[0].rate_limit == {
        "retry_after": "2",
        "remaining": {"x-ratelimit-remaining-requests": "0"},
    }
    assert events[1].rate_limit is None
    assert all(e.level == "transport" for e in events)
    assert waits == [2.0, 7.0]


@pytest.mark.asyncio
async def test_a_spent_budget_stops_the_transport(wire, waits):
    """The budget is the CALL's, not the request's: with one retry left the
    transport makes one more request, whatever ``max_retries`` says."""
    wire.script((503, ERROR, None))
    model = _model(max_retries=3)
    with retry_call(retry_policy_of(model)) as call:
        call.remaining = 1
        with pytest.raises(ModelHTTPError):
            await _run(model)
    assert len(wire.requests) == 2
    assert call.remaining == 0


@pytest.mark.asyncio
async def test_with_no_call_open_the_transport_retries_silently(wire, waits):
    """No turn (an automation probe, a test double's caller): the transport
    retries on its own budget and writes nothing — never an error."""
    wire.script((503, ERROR, None), (503, ERROR, None), (200, completion("ok"), None))
    result = await _run(_model(max_retries=2))
    assert result.output == "ok"
    assert len(wire.requests) == 3


@pytest.mark.asyncio
async def test_a_call_open_for_another_model_is_not_this_transports(wire, waits):
    """The budget belongs to the model the call runs on: a call opened for
    another model leaves this transport on its own per-request budget."""
    other = _model(max_retries=0)
    wire.script((503, ERROR, None), (200, completion(), None))
    with retry_call(retry_policy_of(other)) as call:
        await _run(_model(max_retries=1))
    assert len(wire.requests) == 2
    assert call.remaining == 0  # untouched (max_retries=0)


@pytest.mark.asyncio
async def test_a_failing_on_retry_never_fails_the_call(wire, waits):
    async def _boom(event: RetryEvent) -> None:
        raise RuntimeError("trace down")

    wire.script((503, ERROR, None), (200, completion("ok"), None))
    model = _model(max_retries=1)
    with retry_call(retry_policy_of(model), on_retry=_boom):
        result = await _run(model)
    assert result.output == "ok"


@pytest.mark.asyncio
async def test_openrouter_http_429_with_headers_retries_in_the_transport(wire, waits):
    """OpenRouter's first path: an HTTP-level 429 (headers and all) is a
    transport retry, Retry-After honoured."""
    wire.script(
        (429, ERROR, {"retry-after": "3", "x-ratelimit-reset": "1700000000"}),
        (200, completion("routed"), None),
    )
    events: list[RetryEvent] = []

    async def _on_retry(event: RetryEvent) -> None:
        events.append(event)

    model = _model("openrouter", max_retries=3)
    with retry_call(retry_policy_of(model), on_retry=_on_retry):
        result = await _run(model)
    assert result.output == "routed"
    assert waits == [3.0]
    assert events[0].rate_limit == {
        "retry_after": "3",
        "reset": {"x-ratelimit-reset": "1700000000"},
        "reset_at": {"x-ratelimit-reset": "2023-11-14T22:13:20Z"},
    }
