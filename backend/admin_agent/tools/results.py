"""Structured result returned by ``run_admin_tool`` (with a
``"declined"`` outcome).

Deliberately a separate, Python/API-level closed set — NOT the same
vocabulary as ``AuditStepStatus`` / ``AuditStatus`` in
``backend/db/constants.py`` (both DB-CHECK-constrained closed sets). See
``wrapper.py``'s module docstring for why the two don't line up 1:1 and how
each call is still audited despite that.

``"declined"`` is the outcome of a mutating tool call
whose ``confirm_cb`` was awaited and returned ``False`` (an explicit admin
decline OR a confirm-request timeout — both are declines, never distinguished
past this boundary). Distinct from ``"confirm_required"``, which is what a
mutating call returns when there is no ``confirm_cb`` to ask at all (a
non-interactive caller). Both are clean *results*, never a raised exception.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel

AdminToolResultStatus = Literal["success", "confirm_required", "declined", "error"]


class AdminToolResult(BaseModel):
    """Outcome of one attempted Admin Control tool call.

    Never raises past ``run_admin_tool`` — a confirm-gate denial or a service
    error is a *result*, not an exception the caller has to catch. Mirrors the
    #chokepoint discipline that a tool loop must always get back something it can
    reason about (and eventually feed to the model), never an escaping
    exception it has no protocol for.
    """

    tool_name: str
    status: AdminToolResultStatus
    payload: Any | None = None
    error: str | None = None
