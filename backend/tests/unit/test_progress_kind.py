"""The ``progress`` frame's wire schema matches the engine's closed kind set
a new ``ProgressKind`` that the schema (and so the generated
TypeScript union the clients switch on) does not know fails here."""

from typing import get_args

from backend.api.schemas.chat import ProgressFrame, ProgressKindName, TurnStateFrame
from backend.telemetry.progress import ProgressKind


def test_schema_kinds_are_the_engine_kinds():
    assert set(get_args(ProgressKindName)) == {k.value for k in ProgressKind}


def test_a_progress_frame_validates_and_turn_state_carries_it():
    frame = ProgressFrame(kind="using_tool", server_name="Gmail", turn_id="t")
    assert frame.model_dump(exclude_none=True) == {
        "type": "progress",
        "kind": "using_tool",
        "server_name": "Gmail",
        "turn_id": "t",
    }
    state = TurnStateFrame(
        conversation_id="00000000-0000-0000-0000-000000000001",
        status="running",
        progress={"kind": "consulting", "persona_name": "Finance"},
    )
    assert state.progress is not None and state.progress.persona_name == "Finance"
