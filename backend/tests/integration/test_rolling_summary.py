"""The rolling conversation summary: the cursor, the cap, the
compare-and-set, encryption at rest, the trace rows (ranges and sizes, never
text), the usage entry, the run boundary, the model fallback, and the whole
path through the model wrappers - trigger, summary in the request, the reactive
retry on a context-too-long error, routing and the guard seeing none of it.
"""

from __future__ import annotations

import json
import uuid
from unittest.mock import patch

import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelContextWindowExceededError
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select, text

from backend.agents._history import HistoryFit, LoadedHistory, summary_block
from backend.agents.backups import ResolvedModels
from backend.agents.llm import run_agent_with_retry_fallback
from backend.constants import CHARS_PER_TOKEN
from backend.db.constants import TraceEventType
from backend.db.models.conversations import Conversation
from backend.db.models.platform import SystemConfig
from backend.providers.labels import ModelLabel, tag_model
from backend.services._conversations_crypto import decrypt_message_content
from backend.services._conversations_persistence import (
    create_conversation,
    load_history_for_llm,
    persist_assistant_message,
    persist_user_message,
)
from backend.services.conversation_summary import (
    RollingSummary,
    load_rolling_summary,
    read_summary_text,
)
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.integration.test_history_by_tokens import (  # noqa: F401
    _cap,
    _mk_run,
    _seed,
    _user,
    db,
)
from backend.tests.integration.test_persona_model_resolution import _make_model, _make_provider

pytestmark = [
    pytest.mark.usefixtures("one_retry_test_doubles"),
    pytest.mark.default_own_automation_persona,
]


class _Summariser:
    """A tagged summariser double: records every prompt it is sent."""

    def __init__(self, answer="THE SUMMARY", window=100_000, fail=False):
        self.prompts: list[str] = []
        self.answer = answer
        self.fail = fail

        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            last = messages[-1]
            assert isinstance(last, ModelRequest)
            self.prompts.append(
                "".join(p.content for p in last.parts if isinstance(p, UserPromptPart))
            )
            if self.fail:
                raise RuntimeError("summariser exploded")
            return ModelResponse(parts=[TextPart(self.answer)])

        self.model = FunctionModel(fn, model_name="summariser")
        tag_model(self.model, ModelLabel("Summariser", "summariser", context_window=window))


def _tracer():
    rows: list[tuple] = []

    def trace(audit_event_id, sequence, event_type, actor, payload=None, *_rest):
        rows.append((event_type, payload))

    return rows, trace


def _of(rows, event_type):
    return [p for t, p in rows if t == event_type]


async def _world(db, *, n=20, size=400, summariser: _Summariser | None = None):  # noqa: F811
    """A user, a conversation of *n* messages and (optionally) a configured
    "Conversation summary" list resolving to *summariser*."""
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await _seed(db, conv, n, size=size)
    patches = []
    if summariser is not None:
        provider = await _make_provider(db)
        model_row = await _make_model(db, provider.id)
        await set_system_models(db, "summary", model_row.id)

        async def _resolve(model_id, _db):
            return summariser.model

        patches.append(patch("backend.providers.registry.resolve_model", side_effect=_resolve))
    return user, conv, patches


def _handle(user, conv, *, text=None, through=None, **kw) -> RollingSummary:
    return RollingSummary(
        scope="conversation",
        conversation_id=conv.id,
        user_id=user.id,
        text=text,
        through=through,
        marker=None,
        enabled=True,
        max_tokens=kw.pop("max_tokens", 2000),
        **kw,
    )


async def _update(handle, upto, *, rows=None, usage=None, ratio=4.0):
    seq = [0]
    return await handle.update(
        upto_sequence=upto,
        call="persona_run",
        reactive=False,
        ratio=ratio,
        audit_event_id=uuid.uuid4(),
        seq=seq,
        actor="subagent",
        usage_out=usage,
    )


# -- the cursor, the text, the cap ---------------------------------------------------


@pytest.mark.asyncio
async def test_an_update_folds_the_messages_before_the_cursor_target_and_advances_it(db):  # noqa: F811
    summariser = _Summariser()
    user, conv, patches = await _world(db, n=20, summariser=summariser)
    rows, trace = _tracer()
    handle = _handle(user, conv)
    with (
        patches[0],
        patch("backend.agents.llm.write_trace_event", side_effect=trace),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
        patch("backend.services.conversation_summary.write_trace_event", side_effect=trace),
    ):
        assert await _update(handle, 12) is True
    await db.refresh(conv)
    assert conv.summary_through_sequence == 11
    assert handle.through == 11 and handle.text == "THE SUMMARY"
    # Sequences start at 1: the summariser was sent messages 1..11 (000..010), none after.
    (prompt,) = summariser.prompts
    assert "010" in prompt and "011" not in prompt and "(none yet)" in prompt
    # The marker is the prompt of the turn: the newest user message.
    newest_user = (
        await db.execute(
            text("SELECT max(sequence) FROM messages WHERE conversation_id=:c AND role='user'"),
            {"c": conv.id},
        )
    ).scalar_one()
    assert conv.summary_marker_sequence == newest_user
    assert conv.summary_updated_at is not None


@pytest.mark.asyncio
async def test_the_next_update_rewrites_from_the_old_summary_and_the_new_messages(db):  # noqa: F811
    summariser = _Summariser(answer="SECOND")
    user, conv, patches = await _world(db, n=20, summariser=summariser)
    first_marker = None
    handle = _handle(user, conv)
    with patches[0]:
        summariser.answer = "FIRST"
        assert await _update(handle, 8)
        await db.refresh(conv)
        first_marker = conv.summary_marker_sequence
        summariser.answer = "SECOND"
        assert await _update(handle, 15)
    await db.refresh(conv)
    assert conv.summary_through_sequence == 14
    old, new = summariser.prompts
    assert "(none yet)" in old and "006" in old and "007" not in old
    assert "FIRST" in new and "006" not in new
    assert "007" in new and "013" in new and "014" not in new
    # The thread line stays where summarising first happened.
    assert conv.summary_marker_sequence == first_marker


@pytest.mark.asyncio
async def test_the_summary_is_capped(db):  # noqa: F811
    summariser = _Summariser(answer="word " * 5_000)  # 25,000 chars
    user, conv, patches = await _world(db, summariser=summariser)
    handle = _handle(user, conv, max_tokens=100)
    with patches[0]:
        assert await _update(handle, 10, ratio=4.0)
    assert len(handle.text) <= 100 * 4
    assert handle.text.endswith("…")


@pytest.mark.asyncio
async def test_the_summariser_is_told_the_cap(db):  # noqa: F811
    seen: list[str] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(messages[-1].instructions or "")
        return ModelResponse(parts=[TextPart("ok")])

    model = FunctionModel(fn, model_name="s")
    tag_model(model, ModelLabel("S", "s", context_window=100_000))
    user, conv, _ = await _world(db)
    provider = await _make_provider(db)
    row = await _make_model(db, provider.id)
    await set_system_models(db, "summary", row.id)

    async def _resolve(model_id, _db):
        return model

    handle = _handle(user, conv, max_tokens=321)
    with patch("backend.providers.registry.resolve_model", side_effect=_resolve):
        assert await _update(handle, 6)
    assert "321 tokens" in seen[0]


# -- encryption at rest ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_summary_is_encrypted_with_the_owners_key(db):  # noqa: F811
    summariser = _Summariser(answer="Confidential: the Q3 merger with Initech")
    user, conv, patches = await _world(db, summariser=summariser)
    with patches[0]:
        assert await _update(_handle(user, conv), 10)
    raw = (
        await db.execute(
            text("SELECT rolling_summary FROM conversations WHERE id = :c"), {"c": conv.id}
        )
    ).scalar_one()
    assert b"Initech" not in bytes(raw) and b"Confidential" not in bytes(raw)
    assert await decrypt_message_content(db, bytes(raw), user.id) == summariser.answer
    other = await _user(db)
    with pytest.raises(Exception):  # noqa: B017, PT011 - a wrong key never decrypts
        async with db.begin_nested():
            await decrypt_message_content(db, bytes(raw), other.id)
    # The owner reads it back for "Show summary"; nobody else's id does.
    found = await read_summary_text(db, conv.id, user.id)
    assert found is not None and found[0] == summariser.answer


# -- compare-and-set -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_stale_update_never_overwrites_a_newer_summary(db):  # noqa: F811
    summariser = _Summariser()
    user, conv, patches = await _world(db, n=20, summariser=summariser)
    rows, trace = _tracer()
    winner = _handle(user, conv)
    loser = _handle(user, conv)  # both started from "no summary yet"
    with (
        patches[0],
        patch("backend.services.conversation_summary.write_trace_event", side_effect=trace),
    ):
        summariser.answer = "WINNER (through 14)"
        assert await _update(winner, 15)
        summariser.answer = "LOSER (through 8)"
        assert await _update(loser, 9) is False
    await db.refresh(conv)
    assert conv.summary_through_sequence == 14
    assert (await read_summary_text(db, conv.id, user.id))[0] == "WINNER (through 14)"
    # The loser picked up the newer summary instead of keeping its own.
    assert loser.text == "WINNER (through 14)" and loser.through == 14
    (failure,) = _of(rows, TraceEventType.CONVERSATION_SUMMARY_FAILED)
    assert failure["reason"] == "race"


@pytest.mark.asyncio
async def test_the_cursor_only_moves_forward(db):  # noqa: F811
    summariser = _Summariser()
    user, conv, patches = await _world(db, n=20, summariser=summariser)
    with patches[0]:
        h = _handle(user, conv)
        assert await _update(h, 15)
        # A handle that believes the cursor is at 14 asks to cover less: nothing to fold.
        again = _handle(user, conv, text=h.text, through=14)
        assert await _update(again, 10) is False
    await db.refresh(conv)
    assert conv.summary_through_sequence == 14


# -- failure is not fatal ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failing_summariser_is_traced_and_never_raises(db):  # noqa: F811
    summariser = _Summariser(fail=True)
    user, conv, patches = await _world(db, summariser=summariser)
    rows, trace = _tracer()
    handle = _handle(user, conv)
    with (
        patches[0],
        patch("backend.services.conversation_summary.write_trace_event", side_effect=trace),
        patch("backend.agents.llm.write_trace_event"),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
    ):
        assert await _update(handle, 10) is False
    await db.refresh(conv)
    assert conv.rolling_summary is None and conv.summary_through_sequence is None
    assert handle.text is None and handle.through is None
    (failure,) = _of(rows, TraceEventType.CONVERSATION_SUMMARY_FAILED)
    assert failure["reason"] == "model_error" and failure["scope"] == "conversation"
    assert "exploded" not in json.dumps(failure)


@pytest.mark.asyncio
async def test_no_model_anywhere_is_traced_as_no_model(db):  # noqa: F811
    user, conv, _ = await _world(db)
    rows, trace = _tracer()
    with patch("backend.services.conversation_summary.write_trace_event", side_effect=trace):
        assert await _update(_handle(user, conv), 10) is False
    (failure,) = _of(rows, TraceEventType.CONVERSATION_SUMMARY_FAILED)
    assert failure["reason"] == "no_model"


@pytest.mark.asyncio
async def test_an_empty_answer_is_a_failure(db):  # noqa: F811
    summariser = _Summariser(answer="   ")
    user, conv, patches = await _world(db, summariser=summariser)
    rows, trace = _tracer()
    with (
        patches[0],
        patch("backend.services.conversation_summary.write_trace_event", side_effect=trace),
    ):
        assert await _update(_handle(user, conv), 10) is False
    (failure,) = _of(rows, TraceEventType.CONVERSATION_SUMMARY_FAILED)
    assert failure["reason"] == "empty"


# -- the summariser's model ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_empty_summary_list_falls_back_to_the_answering_personas_models(db):  # noqa: F811
    user, conv, _ = await _world(db)
    persona_model = _Summariser(answer="WRITTEN BY THE PERSONA'S MODEL")
    handle = _handle(user, conv)
    handle.bind_answering(ResolvedModels(persona_model.model, [], uuid.uuid4()))
    assert await _update(handle, 10) is True
    assert handle.text == "WRITTEN BY THE PERSONA'S MODEL"
    assert persona_model.prompts


@pytest.mark.asyncio
async def test_the_summary_list_wins_over_the_personas_models(db):  # noqa: F811
    configured = _Summariser(answer="FROM THE SETTING")
    user, conv, patches = await _world(db, summariser=configured)
    persona_model = _Summariser(answer="FROM THE PERSONA")
    handle = _handle(user, conv)
    handle.bind_answering(ResolvedModels(persona_model.model, [], uuid.uuid4()))
    with patches[0]:
        assert await _update(handle, 10) is True
    assert handle.text == "FROM THE SETTING" and not persona_model.prompts


# -- trace row, usage ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_trace_row_holds_ranges_and_sizes_never_text(db):  # noqa: F811
    summariser = _Summariser(answer="SECRET-SUMMARY-TEXT")
    user, conv, patches = await _world(db, n=20, summariser=summariser)
    rows, trace = _tracer()
    with (
        patches[0],
        patch("backend.services.conversation_summary.write_trace_event", side_effect=trace),
    ):
        assert await _update(_handle(user, conv), 12)
    (row,) = _of(rows, TraceEventType.CONVERSATION_SUMMARISED)
    assert row["call"] == "persona_run" and row["scope"] == "conversation"
    assert row["from_sequence"] == 1 and row["through_sequence"] == 11
    assert row["messages_summarised"] == 11 and row["batches"] == 1
    assert row["first"] is True and row["reactive"] is False
    assert row["summary_tokens_before"] == 0
    assert row["summary_tokens_after"] == -(-len("SECRET-SUMMARY-TEXT") // 4)
    assert row["input_tokens_estimate"] == (11 * 400) // 4
    assert row["model"] == "Summariser"
    blob = json.dumps(row)
    assert "SECRET-SUMMARY-TEXT" not in blob and "000xxx" not in blob


@pytest.mark.asyncio
async def test_a_later_update_is_not_first(db):  # noqa: F811
    summariser = _Summariser()
    user, conv, patches = await _world(db, n=20, summariser=summariser)
    rows, trace = _tracer()
    handle = _handle(user, conv)
    with (
        patches[0],
        patch("backend.services.conversation_summary.write_trace_event", side_effect=trace),
    ):
        assert await _update(handle, 6)
        assert await _update(handle, 12)
    first, second = _of(rows, TraceEventType.CONVERSATION_SUMMARISED)
    assert first["first"] is True and second["first"] is False
    assert second["from_sequence"] == 6  # the first update covered 1..5


@pytest.mark.asyncio
async def test_the_summariser_call_is_recorded_in_the_turns_usage_with_its_own_purpose(db):  # noqa: F811
    summariser = _Summariser()
    user, conv, patches = await _world(db, summariser=summariser)
    usage: list[dict] = []
    with (
        patches[0],
        patch("backend.agents.llm.write_trace_event"),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
    ):
        assert await _update(_handle(user, conv), 10, usage=usage)
    (entry,) = usage
    assert entry["agent_purpose"] == "conversation_summary"
    assert entry["input_chars"] > 0


# -- the loader ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_loader_carries_the_summary_the_sequences_and_the_unloaded_older_message(db):  # noqa: F811
    user, conv, _ = await _world(db, n=40)
    await _cap(db, 1000)  # 100 tokens a message: the candidate holds ~10
    history = await load_history_for_llm(db, conv.id, user.id)
    assert isinstance(history, LoadedHistory) and history.summary is not None
    assert history.summary.enabled and history.summary.text is None
    assert len(history.sequences) == len(history) < 40
    assert history.sequences[-1] == 40
    assert history.older_max_sequence == history.sequences[0] - 1


@pytest.mark.asyncio
async def test_the_summary_counts_in_the_cost_cap(db):  # noqa: F811
    user, conv, _ = await _world(db, n=40)
    await _cap(db, 1000)
    plain = await load_history_for_llm(db, conv.id, user.id)
    conv.rolling_summary = await _seal(db, "S" * 1600, user)  # 400 tokens
    conv.summary_through_sequence = 3
    await db.flush()
    with_summary = await load_history_for_llm(db, conv.id, user.id)
    assert len(with_summary) < len(plain)
    assert with_summary.summary.text == "S" * 1600


async def _seal(session, plain, user):
    from backend.services._conversations_crypto import encrypt_message_content

    return await encrypt_message_content(session, plain, user.id)


@pytest.mark.asyncio
async def test_the_switch_off_loads_exactly_what_was_loaded_before_summaries(db):  # noqa: F811
    user, conv, _ = await _world(db, n=40)
    await _cap(db, 1000)
    on = await load_history_for_llm(db, conv.id, user.id)
    config = await db.get(SystemConfig, 1)
    config.summarise_older_messages = False
    conv.rolling_summary = await _seal(db, "S" * 1600, user)
    conv.summary_through_sequence = 3
    await db.flush()
    off = await load_history_for_llm(db, conv.id, user.id)
    assert off.summary is None
    assert list(off) == list(on)


@pytest.mark.asyncio
async def test_the_new_settings_default_on_with_a_2000_token_cap(db):  # noqa: F811
    config = await db.get(SystemConfig, 1)
    assert config.summarise_older_messages is True
    assert config.summary_max_tokens == 2000
    handle = await load_rolling_summary(db, uuid.uuid4(), uuid.uuid4())
    assert handle.enabled and handle.max_tokens == 2000


# -- the run boundary -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_summary_never_folds_messages_from_before_the_run_boundary(db):  # noqa: F811
    summariser = _Summariser()
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    for i in range(3):  # an earlier run's messages: sequences 1..6, no run id
        await persist_user_message(db, conv, f"OLD-RUN-Q{i}")
        await persist_assistant_message(db, conv, f"OLD-RUN-A{i}")
    run_id = await _mk_run(db, user)
    await persist_user_message(db, conv, "RUN-START", automation_run_id=run_id)
    await persist_assistant_message(db, conv, "RUN-ANSWER", automation_run_id=run_id)
    for i in range(3):  # the owner's follow-ups in the run
        await persist_user_message(db, conv, f"FOLLOW-UP-Q{i}")
        await persist_assistant_message(db, conv, f"FOLLOW-UP-A{i}")
    provider = await _make_provider(db)
    await set_system_models(db, "summary", (await _make_model(db, provider.id)).id)

    async def _resolve(model_id, _db):
        return summariser.model

    history = await load_history_for_llm(db, conv.id, user.id)
    assert history.summary.boundary_sequence == 7
    with patch("backend.providers.registry.resolve_model", side_effect=_resolve):
        assert await _update(history.summary, 15)
    (prompt,) = summariser.prompts
    assert "RUN-START" in prompt and "FOLLOW-UP-A2" in prompt
    assert "OLD-RUN" not in prompt  # nothing before the boundary
    # A summary that stops short of the latest run's boundary is not the run's.
    conv.rolling_summary = await _seal(db, "old run summary", user)
    conv.summary_through_sequence = 3
    await db.flush()
    again = await load_history_for_llm(db, conv.id, user.id)
    assert again.summary.text is None


# -- through the model wrappers: trigger, request, reactive retry -----------------------------


class _Answerer:
    """Records the requests it is sent; ``fail_first`` rejects the first as too long."""

    def __init__(self, window=100_000, fail_first=0, fail_always=False):
        self.requests: list[list[ModelMessage]] = []
        self.remaining_failures = fail_first
        self.fail_always = fail_always

        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            self.requests.append(list(messages))
            if self.fail_always or self.remaining_failures > 0:
                self.remaining_failures -= 1
                raise ModelContextWindowExceededError(
                    "answerer", "prompt is too long", body="prompt is too long"
                )
            return ModelResponse(parts=[TextPart("the answer")])

        self.model = FunctionModel(fn, model_name="answerer")
        tag_model(
            self.model,
            ModelLabel("Answerer", "answerer", context_window=window, max_output_tokens=100),
        )

    @staticmethod
    def texts(request: list[ModelMessage]) -> list[str]:
        """The text of every user and assistant part, in order."""
        return [
            p.content for m in request for p in m.parts if isinstance(p, UserPromptPart | TextPart)
        ]


async def _run(history, answerer, *, kind="persona_run", usage=None):
    agent: Agent[None, str] = Agent(answerer.model, output_type=str, instructions="be helpful")
    rows, trace = _tracer()
    with (
        patch("backend.agents.llm.write_trace_event", side_effect=trace),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
        patch("backend.services.conversation_summary.write_trace_event", side_effect=trace),
    ):
        result = await run_agent_with_retry_fallback(
            agent,
            "the new question",
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="subagent",
            agent_purpose="tool_loop",
            history_fit=HistoryFit(history, kind=kind),
            usage_out=usage,
        )
    return result, rows


@pytest.mark.asyncio
async def test_a_call_that_drops_messages_summarises_them_first_and_sends_the_summary(db):  # noqa: F811
    summariser = _Summariser(answer="EARLIER: the user is planning a launch")
    user, conv, patches = await _world(db, n=40, summariser=summariser)
    answerer = _Answerer(window=2_000)  # ~ a dozen 400-char messages fit
    history = await load_history_for_llm(db, conv.id, user.id)
    usage: list[dict] = []
    with patches[0]:
        _, rows = await _run(history, answerer, usage=usage)
    (request,) = answerer.requests
    texts = answerer.texts(request)
    assert texts[0] == summary_block("EARLIER: the user is planning a launch")
    sent_messages = [t for t in texts[1:] if t[:3].isdigit()]
    assert 0 < len(sent_messages) < 40
    # The summary covers exactly what is no longer sent.
    first_kept = int(sent_messages[0][:3])  # message i has sequence i + 1
    await db.refresh(conv)
    assert conv.summary_through_sequence == first_kept
    (summarised,) = _of(rows, TraceEventType.CONVERSATION_SUMMARISED)
    assert summarised["through_sequence"] == first_kept
    fits = _of(rows, TraceEventType.HISTORY_FIT)
    assert fits[-1]["summarised"] is True and fits[-1]["trimmed"] is True
    assert [u["agent_purpose"] for u in usage] == ["conversation_summary", "tool_loop"]


@pytest.mark.asyncio
async def test_nothing_is_summarised_when_every_message_fits(db):  # noqa: F811
    summariser = _Summariser()
    user, conv, patches = await _world(db, n=10, size=40, summariser=summariser)
    answerer = _Answerer()
    history = await load_history_for_llm(db, conv.id, user.id)
    with patches[0]:
        _, rows = await _run(history, answerer)
    assert summariser.prompts == []
    assert _of(rows, TraceEventType.CONVERSATION_SUMMARISED) == []
    await db.refresh(conv)
    assert conv.rolling_summary is None
    assert len(answerer.texts(answerer.requests[0])) == 11  # ten messages and the question


@pytest.mark.asyncio
async def test_a_failed_summary_sends_the_plain_history_and_the_turn_goes_on(db):  # noqa: F811
    summariser = _Summariser(fail=True)
    user, conv, patches = await _world(db, n=40, summariser=summariser)
    answerer = _Answerer(window=2_000)
    history = await load_history_for_llm(db, conv.id, user.id)
    with patches[0]:
        result, rows = await _run(history, answerer)
    assert result.output == "the answer"
    texts = answerer.texts(answerer.requests[0])
    assert all("Summary of the earlier" not in t for t in texts)
    assert _of(rows, TraceEventType.CONVERSATION_SUMMARY_FAILED)
    assert _of(rows, TraceEventType.HISTORY_FIT)[-1]["trimmed"] is True


@pytest.mark.asyncio
async def test_the_switch_off_is_the_history_as_before_exactly_through_the_wrappers(db):  # noqa: F811
    summariser = _Summariser()
    user, conv, patches = await _world(db, n=40, summariser=summariser)
    config = await db.get(SystemConfig, 1)
    config.summarise_older_messages = False
    await db.flush()
    answerer = _Answerer(window=2_000)
    history = await load_history_for_llm(db, conv.id, user.id)
    with patches[0]:
        _, rows = await _run(history, answerer)
    assert summariser.prompts == []
    (fit,) = _of(rows, TraceEventType.HISTORY_FIT)
    assert "summarised" not in fit and fit["trimmed"] is True


@pytest.mark.asyncio
async def test_routing_reads_the_stored_summary_plus_six_messages_and_updates_nothing(db):  # noqa: F811
    """The summary a previous turn stored, then the last 6 messages;
    no summariser call, the stored summary and its cursor untouched."""
    summariser = _Summariser(answer="THE SUMMARY")
    user, conv, patches = await _world(db, n=40, summariser=summariser)
    with patches[0]:
        history = await load_history_for_llm(db, conv.id, user.id)
        await _run(history, _Answerer(window=2_000))  # the previous turn's answer folds
    assert len(summariser.prompts) == 1
    await db.refresh(conv)
    stored = (conv.rolling_summary, conv.summary_through_sequence)
    assert stored[0] is not None

    calls_before = len(summariser.prompts)
    answerer = _Answerer(window=2_000)
    history = await load_history_for_llm(db, conv.id, user.id)
    with patches[0]:
        _, rows = await _run(history, answerer, kind="routing")
    assert len(summariser.prompts) == calls_before
    texts = answerer.texts(answerer.requests[0])
    assert texts[0] == summary_block("THE SUMMARY")
    assert len(texts) == 1 + 6 + 1  # summary, the last 6, the new question
    (fit,) = _of(rows, TraceEventType.HISTORY_FIT)
    assert fit["scope"] == "routing_tail" and fit["messages_sent"] == 6
    assert fit["summarised"] is False
    await db.refresh(conv)
    assert (conv.rolling_summary, conv.summary_through_sequence) == stored


@pytest.mark.asyncio
async def test_routing_with_no_summary_yet_gets_six_messages_and_triggers_none(db):  # noqa: F811
    summariser = _Summariser()
    user, conv, patches = await _world(db, n=40, summariser=summariser)
    answerer = _Answerer(window=2_000)
    history = await load_history_for_llm(db, conv.id, user.id)
    with patches[0]:
        _, rows = await _run(history, answerer, kind="routing")
    assert summariser.prompts == []
    assert len(answerer.texts(answerer.requests[0])) == 6 + 1  # + the new question
    await db.refresh(conv)
    assert conv.rolling_summary is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["continue", "regenerate", "synthesis"])
async def test_continue_regeneration_and_the_step_limit_summary_carry_the_summary(db, kind):  # noqa: F811
    summariser = _Summariser(answer="THE SUMMARY")
    user, conv, patches = await _world(db, n=40, summariser=summariser)
    answerer = _Answerer(window=2_000)
    history = await load_history_for_llm(db, conv.id, user.id)
    with patches[0]:
        await _run(history, answerer, kind=kind)
    assert answerer.texts(answerer.requests[0])[0] == summary_block("THE SUMMARY")


@pytest.mark.asyncio
async def test_a_context_too_long_error_summarises_and_retries_once(db):  # noqa: F811
    summariser = _Summariser(answer="THE SUMMARY")
    user, conv, patches = await _world(db, n=20, size=100, summariser=summariser)
    answerer = _Answerer(window=500_000, fail_first=1)
    history = await load_history_for_llm(db, conv.id, user.id)
    with patches[0]:
        result, rows = await _run(history, answerer)
    assert result.output == "the answer"
    first, second = answerer.requests
    assert len(answerer.texts(second)) < len(answerer.texts(first))
    assert answerer.texts(second)[0] == summary_block("THE SUMMARY")
    (summarised,) = _of(rows, TraceEventType.CONVERSATION_SUMMARISED)
    assert summarised["reactive"] is True
    fits = _of(rows, TraceEventType.HISTORY_FIT)
    assert len(fits) == 2 and fits[1]["summarised"] is True


@pytest.mark.asyncio
async def test_the_reactive_retry_happens_once_only(db):  # noqa: F811
    summariser = _Summariser()
    user, conv, patches = await _world(db, n=20, size=100, summariser=summariser)
    answerer = _Answerer(window=500_000, fail_always=True)
    history = await load_history_for_llm(db, conv.id, user.id)
    with patches[0], pytest.raises(ModelContextWindowExceededError):
        await _run(history, answerer)
    assert len(answerer.requests) == 2  # the first attempt, and the one retry
    assert len(summariser.prompts) == 1


@pytest.mark.asyncio
async def test_a_context_error_with_the_summary_off_is_not_retried(db):  # noqa: F811
    summariser = _Summariser()
    user, conv, patches = await _world(db, n=20, size=100, summariser=summariser)
    config = await db.get(SystemConfig, 1)
    config.summarise_older_messages = False
    await db.flush()
    answerer = _Answerer(window=500_000, fail_first=1)
    history = await load_history_for_llm(db, conv.id, user.id)
    with patches[0], pytest.raises(ModelContextWindowExceededError):
        await _run(history, answerer)
    assert len(answerer.requests) == 1 and summariser.prompts == []


@pytest.mark.asyncio
async def test_a_deleted_conversation_takes_its_summary_with_it(db):  # noqa: F811
    summariser = _Summariser()
    user, conv, patches = await _world(db, summariser=summariser)
    with patches[0]:
        assert await _update(_handle(user, conv), 10)
    await db.execute(text("DELETE FROM conversations WHERE id = :c"), {"c": conv.id})
    assert (
        await db.execute(select(Conversation).where(Conversation.id == conv.id))
    ).first() is None


def test_the_default_ratio_is_what_the_trace_sizes_use():
    assert CHARS_PER_TOKEN == 4


# -- through the persona's run, Continue and the Supervisor ---------------------------------


class _PersonaModel:
    """One model that both answers and, with no "Conversation summary" list,
    writes the summary: it tells the two apart by the prompt."""

    def __init__(self, window=2_000):
        self.answers: list[list[str]] = []
        self.summary_prompts: list[str] = []

        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            last = messages[-1]
            first_text = next((p.content for p in last.parts if isinstance(p, UserPromptPart)), "")
            if isinstance(first_text, str) and first_text.startswith("Current summary:"):
                self.summary_prompts.append(first_text)
                return ModelResponse(parts=[TextPart("PERSONA-WRITTEN SUMMARY")])
            self.answers.append(_Answerer.texts(list(messages)))
            return ModelResponse(parts=[TextPart("the answer")])

        async def sfn(messages: list[ModelMessage], info: AgentInfo):
            self.answers.append(_Answerer.texts(list(messages)))
            yield "the answer"

        self.model = FunctionModel(fn, stream_function=sfn, model_name="persona-model")
        tag_model(
            self.model,
            ModelLabel("Persona", "persona-model", context_window=window, max_output_tokens=100),
        )


async def _persona_turn(db, history_user_conv, method: str):  # noqa: F811
    from backend.agents.groups.base import PersonaSubagent
    from backend.agents.llm import _text_chunk_cb
    from backend.tests.fixtures.persona_access import connect, make_persona
    from backend.tests.integration.test_persona_model_resolution import (
        _make_role_user,  # noqa: F401
    )

    user, conv = history_user_conv
    provider = await _make_provider(db)
    model_row = await _make_model(db, provider.id)
    persona = await make_persona(db, model_id=model_row.id)
    await connect(db, user.id, persona.id)
    double = _PersonaModel()

    async def _resolve(model_id, _db):
        return double.model

    history = await load_history_for_llm(db, conv.id, user.id)
    chunks: list[str] = []

    async def cb(text):
        chunks.append(text)

    token = _text_chunk_cb.set(cb)
    rows, trace = _tracer()
    try:
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.providers.registry.resolve_model", side_effect=_resolve),
            patch("backend.agents.llm.write_trace_event", side_effect=trace),
            patch("backend.agents.llm.write_trace_event_streamed_as"),
            patch("backend.services.conversation_summary.write_trace_event", side_effect=trace),
        ):
            subagent = PersonaSubagent(persona.id)
            kwargs = dict(
                user_id=user.id,
                audit_event_id=uuid.uuid4(),
                sequence=0,
                db=db,
                message_history=history,
            )
            if method == "run":
                await subagent.run(message="the new question", **kwargs)
            else:
                await subagent.continue_answer(**kwargs)
    finally:
        _text_chunk_cb.reset(token)
    return double, rows


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["run", "continue_answer"])
async def test_a_persona_run_and_a_continue_summarise_with_the_personas_own_model(db, method):  # noqa: F811
    user, conv, _ = await _world(db, n=40)  # no "Conversation summary" list configured
    double, rows = await _persona_turn(db, (user, conv), method)
    assert double.summary_prompts, "the persona's model wrote the summary"
    assert double.answers[0][0] == summary_block("PERSONA-WRITTEN SUMMARY")
    (summarised,) = _of(rows, TraceEventType.CONVERSATION_SUMMARISED)
    assert summarised["call"] == ("persona_run" if method == "run" else "continue")
    await db.refresh(conv)
    assert conv.summary_through_sequence == summarised["through_sequence"]


@pytest.mark.asyncio
async def test_the_supervisors_routing_call_sees_the_stored_summary_and_the_last_six(db):  # noqa: F811
    from types import SimpleNamespace

    from pydantic_ai.messages import ToolCallPart

    from backend.agents.supervisor import Supervisor, _Clarify

    user, conv, _ = await _world(db, n=40)
    conv.rolling_summary = await _seal(db, "A SUMMARY THE ROUTER READS", user)
    conv.summary_through_sequence = 10
    await db.flush()
    history = await load_history_for_llm(db, conv.id, user.id)
    assert history.summary.text
    seen: list[list[str]] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(_Answerer.texts(list(messages)))
        return ModelResponse(parts=[ToolCallPart(tool_name="clarify", args={"question": "?"})])

    model = FunctionModel(fn)
    tag_model(model, ModelLabel("sup", "sup", context_window=3_000, max_output_tokens=100))
    first = SimpleNamespace(id=uuid.uuid4(), name="Finance", description="Money")
    second = SimpleNamespace(id=uuid.uuid4(), name="Legal", description="Contracts")
    rows, trace = _tracer()
    with patch("backend.agents.llm.write_trace_event", side_effect=trace):
        routed = await Supervisor()._route(
            model,
            "second question",
            [first, second],
            message_history=history,
            audit_event_id=uuid.uuid4(),
            seq=[0],
        )
    assert isinstance(routed, _Clarify)
    assert "THE ROUTER READS" in seen[0][0] and "automatic summary" in seen[0][0]
    assert len(seen[0]) == 1 + 6 + 1  # summary, the last 6, the question
    assert _of(rows, TraceEventType.CONVERSATION_SUMMARISED) == []
