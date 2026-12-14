#!/usr/bin/env python3
"""Live smoke test: one real chat turn on a priced model, verified end-to-end in the DB.

Pydantic-ai 1.x -> 2.40.0 upgrade. The bug this guards against
ONLY reproduces against a real, priced provider response: pydantic-ai 2.x's
``RunUsage.cost: Decimal | None`` is populated by the provider adapter, and
``TestModel``/``FunctionModel`` (used by the whole backend test suite) never
set it — so the suite stays green even if the ``backend/agents/llm.py``
``_usage_to_jsonable``/``_coerce_decimals`` chokepoint regresses. This script
cannot be run in CI or by an agent with no provider key; it is meant to be
run BY HAND, once, against a real deployment, whenever pydantic-ai (or the
provider SDKs it wraps) moves versions.

WHAT IT DOES
  1. Resolves the caller's own user id via ``GET /api/me`` (Bearer auth) —
     used below to scope the verification query to THIS script's own turn.
  2. Opens the employee chat WebSocket (``/ws/chat``) and authenticates.
  3. Sends one short chat message.
  4. Waits for the server's ``{"type": "response", ...}`` (or ``"error"``) frame.
  5. Polls ``audit_tool_calls`` (fire-and-forget insert — see
     ``backend/telemetry/writer.py``) for the row(s) this turn wrote, scoped
     to ``user_id = <resolved above> AND automation_id IS NULL`` so a
     concurrent, unrelated row (another user's turn, a scheduled automation
     on a priced model) cannot produce a false PASS or FAIL
     — retrying for a few seconds since the insert races the WS
     response frame.
  6. Asserts EVERY matching row's ``token_usage`` JSONB contains a non-null
     ``cost`` somewhere (top-level or inside ``token_usage["calls"]``, the
     ``_aggregate_usage`` per-call shape) — not just the first/latest one.
  7. Prints PASS/FAIL and the row(s), then exits 0/1 accordingly.

SECRETS IN OUTPUT: this script's whole output is a
PASS/FAIL report meant to be pasted into an issue/PR/chat when it fails —
exactly the place a live credential must never end up. Every print/log of
the WebSocket URI redacts the ``token=`` query value
(``_redact_ws_uri``), every print/log of the DB URL shows only
scheme/host/port/dbname, never user or password (``_safe_db_url``), and
every exception message that might echo either secret verbatim (e.g. a
connection-error message that happens to include the request URI) is
scrubbed of the literal token and DB password substrings before printing
(``_scrub``). If you add a new print/log line to this script, route it
through one of these three, not the raw value.

PREREQUISITES (you set these up before running — this script changes nothing)
  - A running CollHive backend (``uvicorn backend.main:app``), reachable at
    ``--backend-url`` / ``$SMOKE_BACKEND_URL`` (default ``http://localhost:8000``).
  - At least one ``llm_models`` row backed by a REAL provider (Anthropic
    Claude or Google Gemini — a provider pydantic-ai's ``fill_response_cost()``
    can actually price) with a real, working API key, and
    the `supervisor` model list (or whichever setting the turn under
    test resolves) pointed at it. Configure this in the admin portal exactly
    as you would for production use — this script does not create providers,
    models, or credentials.
  - Auth: either
      a) a real bearer token for an existing session (copy it from an
         authenticated Electron/web session), passed via ``--token`` /
         ``$SMOKE_AUTH_TOKEN``; or
      b) ``DEV_AUTH_BYPASS=true`` in the target backend's own environment,
         in which case the default token ``dev`` (matching
         ``backend/constants.py::DEFAULT_DEV_AUTH_TOKEN``) authenticates as
         the seeded dev-admin user — convenient for a local/staging smoke
         run, never for a production backend (which refuses to start with
         ``DEV_AUTH_BYPASS=true`` in the first place).
    The SAME token also authenticates the ``GET /api/me`` call this script
    makes over plain HTTP against ``--backend-url`` (step 1 above) — nothing
    extra to set up.
  - Direct DB access for the verification query, via ``--database-url`` /
    ``$SMOKE_DATABASE_URL`` (an asyncpg URL, e.g.
    ``postgresql://user:pass@host/dbname`` — no ``+asyncpg`` driver suffix).

USAGE
    export SMOKE_DATABASE_URL=postgresql://collhive@localhost/collhive
    export SMOKE_AUTH_TOKEN=dev   # or a real bearer token
    python scripts/smoke-priced-model.py
    python scripts/smoke-priced-model.py --backend-url http://localhost:8000 \\
        --message "Say the word pong and nothing else." --timeout 30

This script makes a REAL LLM call against a REAL provider on every run — it
costs real money (a few cents at most for the trivial prompt used by
default) and is NOT wired into pytest, CI, `make e2e`, or any other
automated suite. Run it deliberately, by hand.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit

DEFAULT_BACKEND_URL = "http://localhost:8000"
DEFAULT_MESSAGE = "Say the word pong and nothing else."
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_DB_POLL_SECONDS = 15.0
DEFAULT_DB_POLL_INTERVAL_SECONDS = 1.0
# Matches backend/constants.py::DEFAULT_DEV_AUTH_TOKEN — kept as a literal
# here (not imported) so this script has no dependency on the backend
# package and can be copied/run standalone against a remote deployment.
DEV_AUTH_TOKEN_DEFAULT = "dev"

_TOKEN_QUERY_RE = re.compile(r"([?&]token=)[^&]*")


def _http_to_ws(url: str) -> str:
    """Convert an http(s):// backend URL to its ws(s):// equivalent."""
    parts = urlsplit(url)
    scheme = "wss" if parts.scheme == "https" else "ws"
    return urlunsplit((scheme, parts.netloc, parts.path, parts.query, parts.fragment))


def _redact_ws_uri(uri: str) -> str:
    """Return `uri` with its `token=...` query value replaced by `<redacted>`.

    The chat WebSocket URI carries the live bearer token verbatim in its
    query string (``/ws/chat?token=<token>``) — every print/log of the
    connection URI must go through this instead of the raw string
    (security hygiene).
    """
    return _TOKEN_QUERY_RE.sub(r"\1<redacted>", uri)


def _safe_db_url(url: str) -> str:
    """Return a safe-to-print form of a DB URL: scheme + host[:port] + dbname only.

    NEVER includes the username or password component. `--database-url`'s
    own docs show it carrying a password
    (``postgresql://user:pass@host/dbname``) — every print/log of it must go
    through this instead of the raw string, `!r` included (which only adds
    quoting, not safety).
    """
    try:
        parts = urlsplit(url)
        if not parts.scheme or not parts.hostname:
            # Doesn't parse into a recognisable scheme://[user[:pass]@]host[:port]/db
            # shape (e.g. malformed input with no "//") -- urlsplit is lenient and
            # dumps everything unrecognised into `.path`, which could be the
            # credentials themselves. Refuse rather than guess.
            return "<unparseable DB URL, redacted>"
        port = f":{parts.port}" if parts.port else ""
        dbname = parts.path or ""
        return f"{parts.scheme}://{parts.hostname}{port}{dbname}"
    except Exception:
        return "<unparseable DB URL, redacted>"


def _scrub(text: str, *secrets: str) -> str:
    """Replace every occurrence of each non-empty secret substring in `text`.

    Applied to exception messages before they're printed: a secret can
    surface in a stack trace / exception repr raised by a library this
    script doesn't control (e.g. a connection error that happens to echo
    the request URI or DSN back verbatim), not just in the lines this
    script writes on purpose — `_redact_ws_uri`/`_safe_db_url` alone don't
    cover that case.
    """
    for secret in secrets:
        if secret:
            text = text.replace(secret, "<redacted>")
    return text


def _find_cost(value: Any) -> float | None:
    """Recursively search a token_usage JSON blob for the first non-null 'cost'.

    Mirrors the shape written by backend/agents/llm.py::_aggregate_usage —
    cost lives inside token_usage["calls"][i]["cost"], not at the top level —
    but this walks dicts/lists generically so it doesn't assume that shape.
    """
    if isinstance(value, dict):
        if "cost" in value and value["cost"] is not None:
            return value["cost"]
        for v in value.values():
            found = _find_cost(v)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _find_cost(item)
            if found is not None:
                return found
    return None


async def _resolve_user_id(backend_url: str, token: str, timeout: float) -> str:
    """Resolve the authenticated caller's own user id via `GET /api/me`.

    Used to scope the audit_tool_calls verification query to THIS script's
    own turn rather than matching any row in the
    timestamp window — a concurrent, unrelated row (another user's
    interactive turn, a scheduled automation on a priced model) could
    otherwise produce a false PASS (the row this script finds isn't the one
    its own turn wrote) or a false FAIL (an unrelated row with no cost, or
    no cost yet, sorts last).
    """
    import httpx

    async with httpx.AsyncClient(base_url=backend_url, timeout=timeout) as client:
        resp = await client.get("/api/me", headers={"Authorization": f"Bearer {token}"})
        resp.raise_for_status()
        return resp.json()["id"]


async def _run_turn(backend_url: str, token: str, message: str, timeout: float) -> None:
    """Send one chat turn over /ws/chat and wait for the response/error frame."""
    import websockets

    ws_base = _http_to_ws(backend_url)
    uri = f"{ws_base}/ws/chat?token={token}"
    print(f"Connecting to {_redact_ws_uri(uri)} ...")

    async with websockets.connect(uri, open_timeout=timeout) as ws:
        await ws.send(json.dumps({"message": message, "detailed_view": False}))
        print(f"Sent turn: {message!r}")

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"No response frame within {timeout}s")
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            frame = json.loads(raw)
            frame_type = frame.get("type")
            if frame_type == "text_chunk":
                continue  # streamed answer text — not needed here
            if frame_type == "trace_event":
                continue  # detailed_view is off, but be tolerant either way
            if frame_type == "tool_image":
                continue
            if frame_type == "error":
                raise RuntimeError(f"Chat turn returned an error frame: {frame}")
            if frame_type == "response":
                print(f"Received response: {frame.get('content')!r}")
                return
            print(f"(ignoring unrecognised frame type: {frame_type!r})")


async def _verify_audit_rows(
    database_url: str, since: datetime, user_id: str, poll_seconds: float
) -> list[dict] | None:
    """Poll for THIS smoke turn's own audit_tool_calls row(s).

    Scoped by ``user_id`` (this script's own authenticated identity,
    resolved via `_resolve_user_id`/``GET /api/me``) AND
    ``automation_id IS NULL`` (excludes unattended automation runs, which
    write their own audit rows through a completely different call path —
    `backend/automations/runner.py`, never `backend/api/chat.py`) AND
    ``timestamp >= since``. This is still a best-effort scope, not an
    absolute guarantee — a second concurrent interactive turn from the SAME
    user in the SAME window would also match — but it is exactly what this
    script needs: a by-hand smoke run against an otherwise-quiescent
    backend, not a check that must hold under arbitrary concurrent load.

    Returns ``None`` if no matching row appears within `poll_seconds`;
    otherwise returns EVERY matching row from the window (not just the
    latest), so the caller can require ALL of them to carry a cost rather
    than getting lucky on whichever one sorts first.
    """
    import asyncpg

    conn = await asyncpg.connect(database_url)
    try:
        deadline = time.monotonic() + poll_seconds
        user_uuid = uuid.UUID(user_id)
        while True:
            rows = await conn.fetch(
                """
                SELECT id, timestamp, status, skill_group, skill_name,
                       supervisor_model_id, subagent_model_id, token_usage
                FROM audit_tool_calls
                WHERE timestamp >= $1 AND user_id = $2 AND automation_id IS NULL
                ORDER BY timestamp ASC
                """,
                since,
                user_uuid,
            )
            if rows:
                return [dict(r) for r in rows]
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(DEFAULT_DB_POLL_INTERVAL_SECONDS)
    finally:
        await conn.close()


def _row_token_usage(row: dict) -> Any:
    """asyncpg may hand back a JSONB column as a Python object OR as text."""
    token_usage = row.get("token_usage")
    if isinstance(token_usage, str):
        token_usage = json.loads(token_usage)
    return token_usage


async def main_async(args: argparse.Namespace) -> int:
    db_password = urlsplit(args.database_url).password or ""
    secrets = (args.token, db_password)

    try:
        user_id = await _resolve_user_id(args.backend_url, args.token, args.timeout)
    except Exception as exc:
        print(
            f"FAIL: could not resolve the caller's user id via GET /api/me: "
            f"{_scrub(repr(exc), *secrets)}"
        )
        return 1

    started_at = datetime.now(UTC)
    try:
        await _run_turn(args.backend_url, args.token, args.message, args.timeout)
    except Exception as exc:
        print(f"FAIL: chat turn did not complete: {_scrub(repr(exc), *secrets)}")
        return 1

    print(
        f"Polling {_safe_db_url(args.database_url)} for this turn's own "
        f"audit_tool_calls row(s) (user={user_id}, up to {args.db_poll}s)..."
    )
    try:
        rows = await _verify_audit_rows(args.database_url, started_at, user_id, args.db_poll)
    except Exception as exc:
        print(f"FAIL: could not query the database: {_scrub(repr(exc), *secrets)}")
        return 1

    if rows is None:
        print(
            "FAIL: no audit_tool_calls row found for user="
            f"{user_id} with automation_id IS NULL and timestamp >= "
            f"{started_at.isoformat()} after {args.db_poll}s of polling. The turn's "
            "fire-and-forget audit write may have failed silently (the exact "
            "failure mode this smoke test exists to prevent) or never landed."
        )
        return 1

    print(f"Found {len(rows)} audit_tool_calls row(s) scoped to this turn:")
    missing_cost_ids: list[Any] = []
    for row in rows:
        token_usage = _row_token_usage(row)
        display = {k: v for k, v in row.items() if k != "token_usage"}
        print(f"  {display}")
        print(f"    token_usage: {token_usage!r}")
        if token_usage is None or _find_cost(token_usage) is None:
            missing_cost_ids.append(row["id"])

    if missing_cost_ids:
        print(
            f"FAIL: {len(missing_cost_ids)} of {len(rows)} row(s) scoped to this turn have "
            f"no non-null token_usage.cost: {missing_cost_ids}. Either the configured model "
            "isn't a provider pydantic-ai can price (use a real Claude or Gemini model), or "
            "the cost-coercion chokepoint (_usage_to_jsonable in backend/agents/llm.py) "
            "regressed and the row would previously have been silently dropped entirely."
        )
        return 1

    print(
        f"PASS: all {len(rows)} audit_tool_calls row(s) scoped to this turn "
        f"(user={user_id!r}, automation_id IS NULL) have a non-null token_usage.cost."
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--backend-url",
        default=os.environ.get("SMOKE_BACKEND_URL", DEFAULT_BACKEND_URL),
        help="Backend base URL (http/https). Default: %(default)s",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("SMOKE_AUTH_TOKEN", DEV_AUTH_TOKEN_DEFAULT),
        help="Bearer token for /api/me and /ws/chat (default: dev-bypass token 'dev').",
    )
    parser.add_argument(
        "--database-url",
        default=os.environ.get("SMOKE_DATABASE_URL"),
        help="asyncpg-style DB URL (no '+asyncpg' suffix) for the verification query. Required.",
    )
    parser.add_argument(
        "--message",
        default=os.environ.get("SMOKE_MESSAGE", DEFAULT_MESSAGE),
        help="Chat message to send. Default: %(default)r",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.environ.get("SMOKE_TIMEOUT", DEFAULT_TIMEOUT_SECONDS)),
        help="Seconds to wait for the WS response frame. Default: %(default)s",
    )
    parser.add_argument(
        "--db-poll",
        type=float,
        default=float(os.environ.get("SMOKE_DB_POLL_SECONDS", DEFAULT_DB_POLL_SECONDS)),
        help="Seconds to poll for the audit row after the response arrives. Default: %(default)s",
    )
    args = parser.parse_args()

    if not args.database_url:
        parser.error(
            "--database-url (or $SMOKE_DATABASE_URL) is required — this script verifies "
            "the audit_tool_calls row directly, not just the chat response."
        )

    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
