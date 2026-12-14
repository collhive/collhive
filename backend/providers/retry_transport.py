"""The transport level of a model's retries.

Each provider client CollHive builds gets an HTTP client whose transport is
pydantic-ai's tenacity transport, configured from THAT model's retry
settings (``_make_provider`` runs once per ``llm_models`` row, so nothing is
shared between models). A failed request is re-sent on its own — never the
whole ``agent.run`` — so a 429 at step 5 of a tool loop does not repeat
steps 1–4 and their tool calls.

- **retry**: a temporary status (``LLM_TEMPORARY_HTTP_STATUSES``) or a
  connection that failed before any response arrived; never a permanent
  status. Only while the model call's budget (``RetryCall``) has a retry
  left; with no call open (no turn — an automation, a probe) the transport
  allows ``max_retries`` per request on its own and writes nothing.
- **wait**: our own — Retry-After when the model honours it (``retry-after-ms``,
  then ``retry-after``, then Gemini's ``RetryInfo.retryDelay``; else, the reset of an exhausted
  quota — ``*-remaining`` 0 and its paired ``*-reset`` — with ``wait_source``
  ``rate_limit_reset``); a requested wait over ``retry_after_max_seconds`` STOPS here (the response
  goes back to the SDK, and so the call's failure to the backups, marked
  ``retry_after_exceeds_cap``) rather than being shortened to the cap as
  pydantic-ai's ``wait_retry_after`` would. Else the model's wait rule.
- **before_sleep**: the ``llm_retrying`` row and the ``recovery`` frame, via
  the call's ``on_retry``.
- **reraise**: a connection failure that is not retried reaches the SDK as
  itself; a response that is not retried is returned to the SDK, which
  raises its status error exactly as it would with no transport of ours.

The client is built with pydantic-ai's ``create_async_httpx2_client()``
(timeouts, pool limits, user agent) and its connection transports are then
wrapped, so the proxies it picked up from the environment are kept (passing
``transport=`` to a client turns those off). Groq's and Cohere's SDKs still
need a legacy ``httpx`` client: theirs is pydantic-ai's
``create_async_http_client()`` with pydantic-ai's legacy tenacity transport
(deprecated upstream, removed in pydantic-ai v3).
"""

from __future__ import annotations

import logging
import warnings
from typing import Any

import httpx
import httpx2
from pydantic_ai.models import create_async_http_client, create_async_httpx2_client
from pydantic_ai.retries import AsyncHTTPX2TenacityTransport, AsyncTenacityTransport, RetryConfig
from tenacity import RetryCallState

from backend.constants import LLM_TEMPORARY_HTTP_STATUSES
from backend.providers.retry_policy import (
    RequestedWait,
    RetryEvent,
    RetryPolicy,
    backoff_wait,
    current_retry_call,
    rate_limit_info,
    requested_wait,
)

logger = logging.getLogger(__name__)

# A connection that failed before a response arrived. The transport returns
# once the response headers are in, so anything it raises is pre-response.
_PRE_RESPONSE_ERRORS: tuple[type[BaseException], ...] = tuple(
    getattr(lib, name)
    for lib in (httpx, httpx2)
    for name in (
        "ConnectError",
        "ConnectTimeout",
        "ReadError",
        "ReadTimeout",
        "WriteError",
        "RemoteProtocolError",
    )
)

# What the retry decision hands the wait and before_sleep steps, per attempt.
_DECISION = "_collhive_retry_decision"


class _Decision:
    __slots__ = ("event", "requested")

    def __init__(self, requested: RequestedWait | None) -> None:
        self.requested = requested
        self.event: RetryEvent | None = None


async def _sleep(seconds: float) -> None:
    """The transport's wait (a seam for tests); an ``asyncio.sleep``, so a
    cancelled turn or a closed socket cancels it."""
    import asyncio

    await asyncio.sleep(seconds)


class _ModelRetries:
    """The tenacity strategy of one model's transport."""

    def __init__(self, policy: RetryPolicy) -> None:
        self.policy = policy

    @property
    def settings(self):
        return self.policy.settings

    async def retry(self, state: RetryCallState) -> bool:
        outcome = state.outcome
        if outcome is None:  # pragma: no cover — tenacity always sets one
            return False
        call = current_retry_call(self.policy)
        if call is not None:
            call.over_cap_wait_ms = None
        if outcome.failed:
            exc = outcome.exception()
            if not isinstance(exc, _PRE_RESPONSE_ERRORS):
                return False
            status, headers, body, error = None, None, None, type(exc).__name__
        else:
            response = outcome.result()
            status = response.status_code
            if status not in LLM_TEMPORARY_HTTP_STATUSES:
                return False
            # A temporary error's body is small: read it now — Gemini's
            # retryDelay is in it, and a response handed back to the SDK
            # keeps it (an httpx response reads its body once).
            await response.aread()
            headers, body, error = response.headers, response.content, None
        if call is not None:
            if call.remaining <= 0:
                return False
        elif state.attempt_number > self.settings.max_retries:
            return False
        requested = (
            requested_wait(headers, body)
            if self.settings.honor_retry_after and status is not None
            else None
        )
        if requested is not None and requested.seconds > self.settings.retry_after_max_seconds:
            logger.warning(
                "Model call: the provider asked to wait %.0f s (status %s, %s), over this "
                "model's %d s cap — not retrying it",
                requested.seconds,
                status,
                requested.source,
                self.settings.retry_after_max_seconds,
            )
            if call is not None:
                call.over_cap_wait_ms = int(requested.seconds * 1000)
                call.over_cap_wait_source = requested.source
            return False
        decision = _Decision(requested)
        retry_number = call.take() if call is not None else state.attempt_number
        wait_s, source = self._wait(decision, retry_number)
        decision.event = RetryEvent(
            attempt=retry_number,
            max_attempts=self.settings.max_retries,
            wait_ms=int(wait_s * 1000),
            wait_source=source,
            status_code=status,
            error=error,
            rate_limit=rate_limit_info(headers),
            level="transport",
        )
        setattr(state, _DECISION, decision)
        return True

    def _wait(self, decision: _Decision, retry_number: int) -> tuple[float, str]:
        if decision.requested is not None:
            return decision.requested.seconds, decision.requested.source
        return backoff_wait(self.settings, retry_number)

    def wait(self, state: RetryCallState) -> float:
        """Our own wait: what the retry decision settled (the honoured
        Retry-After, or the model's wait rule)."""
        decision: _Decision | None = getattr(state, _DECISION, None)
        if decision is None or decision.event is None:  # pragma: no cover
            return 0.0
        return decision.event.wait_ms / 1000.0

    async def before_sleep(self, state: RetryCallState) -> None:
        decision: _Decision | None = getattr(state, _DECISION, None)
        if decision is None or decision.event is None:  # pragma: no cover
            return
        event = decision.event
        logger.warning(
            "Model request failed (status=%s error=%s) — transport retry %d of %d in %d ms (%s)",
            event.status_code,
            event.error,
            event.attempt,
            event.max_attempts,
            event.wait_ms,
            event.wait_source,
        )
        call = current_retry_call(self.policy)
        if call is not None:
            await call.notify(event)
            # Nothing held across the wait.
            await call.release()


def retry_config(policy: RetryPolicy) -> RetryConfig:
    """The tenacity config of a model's transport (its *policy*'s settings)."""
    strategy = _ModelRetries(policy)
    return RetryConfig(
        retry=strategy.retry,
        wait=strategy.wait,
        before_sleep=strategy.before_sleep,
        sleep=lambda seconds: _sleep(seconds),
        reraise=True,
    )


def _wrap_transports(client: Any, wrap: Any) -> Any:
    """Wrap every connection transport of *client* — its default one and
    the proxy mounts it read from the environment."""
    client._transport = wrap(client._transport)
    client._mounts = {
        pattern: (wrap(transport) if transport is not None else None)
        for pattern, transport in client._mounts.items()
    }
    return client


def retrying_httpx2_client(policy: RetryPolicy) -> httpx2.AsyncClient:
    """An ``httpx2`` client for one model, its requests retried per *policy*."""
    config = retry_config(policy)
    return _wrap_transports(
        create_async_httpx2_client(),
        lambda inner: AsyncHTTPX2TenacityTransport(config, wrapped=inner),
    )


def retrying_httpx_client(policy: RetryPolicy) -> httpx.AsyncClient:
    """The same for an SDK that still needs a legacy ``httpx`` client
    (Groq, Cohere)."""
    config = retry_config(policy)

    def _wrap(inner: Any) -> Any:
        with warnings.catch_warnings():
            # Deprecated upstream in favour of the httpx2 transport, which
            # these two SDKs cannot take yet.
            warnings.simplefilter("ignore")
            return AsyncTenacityTransport(config, wrapped=inner)

    return _wrap_transports(create_async_http_client(), _wrap)
