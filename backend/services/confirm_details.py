"""What a mutating Admin Control tool is about to do, for the confirm card.
Lives in the service layer so a service can build one without
importing the tool registry; the registry and the websocket re-use it."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ConfirmDetails:
    """What a mutating tool will do, as a compact table for the admin's
    confirm card (``confirm_request`` frame, ``details``). Read-only: computed
    by the tool's ``confirm_details`` hook BEFORE the question is asked.

    ``columns`` / ``rows`` are display strings; ``notes`` are extra lines
    (e.g. what was not found or could not be checked). ``payload`` is
    server-side only, never sent: it carries exactly what was shown so the
    handler can write THAT and nothing else (it reads it through
    ``approved_confirm_details``).
    """

    columns: list[str]
    rows: list[list[str]]
    notes: list[str] = field(default_factory=list)
    payload: Any = None

    def to_frame(self) -> dict[str, Any]:
        return {"columns": self.columns, "rows": self.rows, "notes": self.notes}


#: Set by ``wrapper.run_admin_tool`` while an APPROVED tool's handler runs, to
#: the details the admin was shown (``None`` for a tool without the hook or a
#: call that skipped the card).
approved_confirm_details: ContextVar[ConfirmDetails | None] = ContextVar(
    "approved_confirm_details", default=None
)
