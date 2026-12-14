"""The stored state behind ↻ Retry and Continue of a failed automation run
 — the engine half: private, taking the caller's open ``db``
(the same shape as ``_automations_engine``: the run's session, lock and
commits stay one connection). ``backend.services.automation_run_actions`` is
the session-owning half the API reads through.

A run keeps its state only when it FAILS with a retryable code
(``ERROR_CODE_RETRYABLE``): ``store_failed_run_state`` writes one
``automation_run_states`` row, every blob encrypted with the automation
owner's key (``_conversations_crypto`` — the same derivation as message
content). The housekeeping reaper (``purge_expired_run_states``) deletes rows
after ``AUTOMATION_RUN_STATE_RETENTION_DAYS``; Retry and Continue go away
with them.

Blob formats (JSON, versioned by ``AUTOMATION_RUN_STATE_VERSION``):
``input_context`` the webhook request's context dict; ``step_outputs``
``{"v", "outputs": {step_id: value}}``; ``failed_step`` ``{"v", "step_id",
"state"}`` where ``state`` is ``ResumeState.dumps()`` text;
``writes`` ``{"v", "writes": [label, ...]}``.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import delete, select, update

from backend.agents.resume import ResumeState, ResumeStateError
from backend.automations.rerun import RunRecord
from backend.constants import (
    AUTOMATION_RUN_STATE_MAX_CHARS,
    AUTOMATION_RUN_STATE_RETENTION_DAYS,
    AUTOMATION_RUN_STATE_VERSION,
    error_retryable,
)
from backend.db.models.automations import AutomationRun, AutomationRunState
from backend.services._conversations_crypto import (
    encrypt_message_content,
    try_decrypt_message_content,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Block columns that decide how a step behaves, hashed into the graph
# fingerprint (an edit to the admin block a step uses counts as an edit).
_BLOCK_FIELDS = ("kind", "subtype", "config", "caps", "max_autonomy", "source", "source_skill_id")
_STEP_FIELDS = (
    "role",
    "block_id",
    "position",
    "params",
    "container_step_id",
    "output_key",
    "personal_skill_id",
    "personal_skill_deleted",
)


def _plain(value: Any) -> Any:
    return json.loads(json.dumps(value, sort_keys=True, default=str))


def graph_fingerprint(
    steps: Iterable[Any], edges: Iterable[Any], paths: Iterable[Any], instance_steps: Any
) -> str:
    """A hash of the graph a run executes, for Continue's "not edited since"
    rule: the steps (with the behaviour-bearing columns of their
    blocks), edges, condition paths, and the instance's own per-step params
    overlay. Runtime state (cursors, delivery conversations, timestamps) is
    left out, so a run finishing never changes it; any edit of the automation
    — or of its blueprint instance — does."""
    step_rows = []
    for s in steps:
        row: dict[str, Any] = {"id": str(s.id), **{f: getattr(s, f, None) for f in _STEP_FIELDS}}
        block = getattr(s, "block", None)
        row["block"] = (
            {f: getattr(block, f, None) for f in _BLOCK_FIELDS} if block is not None else None
        )
        step_rows.append(row)
    step_rows.sort(key=lambda r: r["id"])
    edge_rows = sorted([str(e.from_step_id), str(e.to_step_id), e.outcome_key] for e in edges)
    path_rows = sorted([str(p.condition_step_id), p.outcome_key, p.when] for p in paths)
    overlay_rows = sorted(
        ([str(step_id), inst.params] for step_id, inst in dict(instance_steps).items()),
        key=lambda r: r[0],
    )
    blob = json.dumps(
        _plain(
            {
                "steps": step_rows,
                "edges": edge_rows,
                "paths": path_rows,
                "overlay": overlay_rows,
            }
        ),
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def _within_cap(text: str) -> bool:
    return len(text) <= AUTOMATION_RUN_STATE_MAX_CHARS


async def _seal(db: AsyncSession, owner_id: UUID, text: str) -> bytes:
    return await encrypt_message_content(db, text, owner_id)


async def store_failed_run_state(
    db: AsyncSession, *, run_id: UUID, owner_id: UUID, error_code: str, record: RunRecord
) -> bool:
    """Record the failed run's *error_code* on its row and, when that code is
    retryable, store its state for Retry and Continue. Returns whether a state
    row was written. Commits. The caller guards the call — a failure here
    must never change how the run ended."""
    await db.execute(
        update(AutomationRun).where(AutomationRun.id == run_id).values(error_code=error_code)
    )
    if not error_retryable(error_code):
        await db.commit()
        return False

    input_blob = None
    if record.input_context:
        text = json.dumps(record.input_context, ensure_ascii=False, default=str)
        input_blob = await _seal(db, owner_id, text) if _within_cap(text) else None
        if input_blob is None:
            # The request cannot be replayed: a Retry would run without it,
            # which is not the same run — nothing is stored.
            await db.commit()
            return False

    outputs_blob = None
    if record.outputs_ok:
        text = json.dumps(
            {
                "v": AUTOMATION_RUN_STATE_VERSION,
                "outputs": record.outputs,
                "files": [[str(i), n] for i, n in record.files],
            },
            ensure_ascii=False,
            default=str,
        )
        if _within_cap(text):
            outputs_blob = await _seal(db, owner_id, text)

    failed_blob = None
    failed_step_id = None
    failed_persona_id = None
    failed = record.failed_step_of_run()
    if failed is not None and failed.record.resume is not None and outputs_blob is not None:
        state_text = failed.record.resume.dumps()
        if _within_cap(state_text):
            text = json.dumps(
                {
                    "v": AUTOMATION_RUN_STATE_VERSION,
                    "step_id": str(failed.step_id),
                    "state": state_text,
                },
                ensure_ascii=False,
            )
            failed_blob = await _seal(db, owner_id, text)
            failed_step_id = failed.step_id
            failed_persona_id = failed.record.resume.persona_id

    writes_blob = None
    if record.writes:
        writes_blob = await _seal(
            db,
            owner_id,
            json.dumps(
                {"v": AUTOMATION_RUN_STATE_VERSION, "writes": record.writes}, ensure_ascii=False
            ),
        )

    db.add(
        AutomationRunState(
            run_id=run_id,
            trigger_step_id=record.trigger_step_id,
            input_context=input_blob,
            step_outputs=outputs_blob,
            failed_step_id=failed_step_id,
            failed_step=failed_blob,
            failed_persona_id=failed_persona_id,
            writes=writes_blob,
            wrote=bool(record.writes),
            graph_fingerprint=record.graph_fingerprint,
        )
    )
    await db.commit()
    return True


async def link_rerun_run(
    db: AsyncSession, run_id: UUID, *, retry_of: UUID | None, continue_of: UUID | None
) -> None:
    """Re-assert the Retry / Continue link on a finished run's row (the close
    upsert may have rebuilt the row without it). Commits."""
    await db.execute(
        update(AutomationRun)
        .where(AutomationRun.id == run_id)
        .values(retry_of_run_id=retry_of, continue_of_run_id=continue_of)
    )
    await db.commit()


# --- reads -------------------------------------------------------------------


async def get_run_state(db: AsyncSession, run_id: UUID) -> AutomationRunState | None:
    return (
        await db.execute(select(AutomationRunState).where(AutomationRunState.run_id == run_id))
    ).scalar_one_or_none()


async def get_run_states(db: AsyncSession, run_ids: list[UUID]) -> dict[UUID, AutomationRunState]:
    if not run_ids:
        return {}
    rows = (
        (await db.execute(select(AutomationRunState).where(AutomationRunState.run_id.in_(run_ids))))
        .scalars()
        .all()
    )
    return {r.run_id: r for r in rows}


@dataclass(frozen=True)
class OpenedRunState:
    input_context: dict[str, Any] | None
    outputs: dict[str, Any] | None
    files: tuple[tuple[UUID, str], ...]
    failed_step_id: UUID | None
    resume: ResumeState | None


async def _open(db: AsyncSession, blob: bytes, owner_id: UUID) -> str:
    """The stored blob's plaintext, decrypted under a savepoint: a
    damaged record raises ``ValueError`` (read as malformed by the callers) and
    never aborts the caller's transaction."""
    text = await try_decrypt_message_content(db, blob, owner_id)
    if text is None:
        raise ValueError("the stored run state cannot be decrypted")
    return text


async def open_run_state(
    db: AsyncSession, state: AutomationRunState, owner_id: UUID
) -> OpenedRunState:
    """Decrypt a stored state. Raises ``ResumeStateError`` on a record that
    cannot be read (unknown version, bad JSON)."""
    try:
        input_context = None
        if state.input_context is not None:
            raw = json.loads(await _open(db, state.input_context, owner_id))
            if not isinstance(raw, dict):
                raise ResumeStateError("the stored input is not an object")
            input_context = raw
        outputs = None
        files: tuple[tuple[UUID, str], ...] = ()
        if state.step_outputs is not None:
            raw = json.loads(await _open(db, state.step_outputs, owner_id))
            if raw.get("v") != AUTOMATION_RUN_STATE_VERSION or not isinstance(
                raw.get("outputs"), dict
            ):
                raise ResumeStateError("unknown run state version")
            outputs = raw["outputs"]
            files = tuple((UUID(str(i)), str(n)) for i, n in raw.get("files", []))
        resume = None
        failed_step_id = None
        if state.failed_step is not None:
            raw = json.loads(await _open(db, state.failed_step, owner_id))
            if raw.get("v") != AUTOMATION_RUN_STATE_VERSION:
                raise ResumeStateError("unknown run state version")
            failed_step_id = UUID(str(raw["step_id"]))
            resume = ResumeState.loads(raw["state"])
        return OpenedRunState(input_context, outputs, files, failed_step_id, resume)
    except ResumeStateError:
        raise
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ResumeStateError("the stored run state is malformed") from exc


async def read_write_labels(
    db: AsyncSession, state: AutomationRunState, owner_id: UUID
) -> list[str]:
    """The writes a run made, as labels; empty when none or unreadable."""
    if state.writes is None:
        return []
    try:
        raw = json.loads(await _open(db, state.writes, owner_id))
        return [str(w) for w in raw.get("writes", [])]
    except (ValueError, TypeError, AttributeError):
        logger.warning("Unreadable write record of automation run %s", state.run_id)
        return []


async def consume_run_state(db: AsyncSession, run_id: UUID) -> bool:
    """Delete *run_id*'s state: once a Retry or Continue
    of a failed run has started, the buttons live on the latest attempt only.
    Returns whether a row was deleted — ``False`` means another redo of the
    same run got there first. Commits."""
    result = await db.execute(delete(AutomationRunState).where(AutomationRunState.run_id == run_id))
    await db.commit()
    return (result.rowcount or 0) > 0


async def purge_expired_run_states(db: AsyncSession) -> int:
    """Delete every state older than the retention window; returns how many.
    Commits."""
    cutoff = datetime.now(UTC) - timedelta(days=AUTOMATION_RUN_STATE_RETENTION_DAYS)
    result = await db.execute(
        delete(AutomationRunState).where(AutomationRunState.stored_at < cutoff)
    )
    await db.commit()
    return result.rowcount or 0
