"""The one debug gate.

The stream-only debug payloads (``llm_request_payload`` /
``llm_response_payload`` — verbatim prompts, tool schemas and raw model
output for the caller's own turn) reach a client iff the caller holds the
per-user grant ``users.debug_enabled`` AND the client asked for them this
turn. Nothing else opens it: ``DEV_AUTH_BYPASS`` and the dev-bypass seed
user no longer do (decided 2026-10-06, maintainer) — the seed admin is simply
created with the grant (``backend.auth.dev.get_or_create_dev_admin``).

Both WebSocket call sites (``backend/api/chat.py::_process_turn`` and
``backend/api/admin/agent_ws.py::_process_admin_turn``) call this with an
``Actor`` rebuilt from a freshly loaded ``users`` row at the start of every
turn, so a revoked grant stops debug on the next turn. ``GET /api/me``'s
``can_debug`` reports the same column, so the clients never re-derive the
rule.
"""

from __future__ import annotations

from backend.services.actor import Actor


def debug_payloads_allowed(actor: Actor, *, requested: bool) -> bool:
    """True iff *actor* holds the debug grant and the client *requested*
    debug for this turn. ``requested`` is required (keyword-only) so a
    call site cannot silently forget the client's own toggle."""
    return bool(requested) and actor.debug_enabled
