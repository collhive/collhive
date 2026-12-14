"""A model that exhausts pydantic-ai's output retries.

A model asked for a structured output delivered as a tool call (the routing
pick, the chat-policy verdict) that answers in prose instead, again and again,
ends pydantic-ai's run with ``UnexpectedModelBehavior("Exceeded maximum output
retries (n)")`` whose ``__cause__`` is a ``ToolRetryError``. The engine
recognises it by that TYPE (not by the message), gives the call ONE retry on the
same model, then walks the backups; with nothing left the
exhausted ``LLMTransientError`` carries ``error_kind == "output_retries"`` and
chat answers with the retryable ``model_output_retries`` code. ``n`` is the
running model's ``llm_models.output_retries`` (``RetrySettings.output_retries``),
passed per run as pydantic-ai's OUTPUT retries only.

Every exception here is the REAL one, raised by an unmodified pydantic-ai
``Agent`` driven by a ``FunctionModel``.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import BaseModel
from pydantic_ai import Agent, ModelRetry, ToolOutput
from pydantic_ai.exceptions import (
    ToolRetryError,
    UnexpectedModelBehavior,
)
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from backend.agents.llm import (
    Backup,
    LLMTransientError,
    _is_transient,
    _kind_of,
    _output_retries_kwargs,
    is_output_limit,
    is_output_retries_exhausted,
    run_agent_with_retry_fallback,
)
from backend.api.chat import _continue_error
from backend.constants import (
    ERROR_CODE_RETRYABLE,
    FAILURE_KIND_OUTPUT_RETRIES,
    MODEL_OUTPUT_RETRIES_DETAIL,
)
from backend.db.constants import TraceEventType
from backend.providers.retry_policy import RetryPolicy, RetrySettings, tag_retry_policy
from backend.tests.fixtures.caplog_records import own_records

pytestmark = pytest.mark.unattributed_model_calls("bare Agent.run on FunctionModels")

SECRET_PROSE = "SECRET-MODEL-TEXT-DO-NOT-LEAK"


class Pick(BaseModel):
    x: int


class _Script:
    """A ``FunctionModel`` playing one step per request: ``"prose"`` (text where
    the output tool call is required), ``"badargs"`` (an output tool call that
    fails the schema), ``"ok"`` (a valid output tool call), ``"length"`` (an
    empty reply cut by the token limit)."""

    def __init__(self, name: str, steps: list[str], *, output_retries: int | None = None) -> None:
        self.name = name
        self.steps = list(steps)
        self.requests = 0
        self.output_retries = output_retries

    def model(self) -> FunctionModel:
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            step = self.steps[min(self.requests, len(self.steps) - 1)]
            self.requests += 1
            if step == "prose":
                return ModelResponse(parts=[TextPart(SECRET_PROSE)])
            if step == "badargs":
                return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"x": "no"})])
            if step == "length":
                return ModelResponse(parts=[], finish_reason="length")
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"x": 7})])

        model = FunctionModel(fn, model_name=self.name)
        if self.output_retries is not None:
            tag_retry_policy(model, RetryPolicy(RetrySettings(output_retries=self.output_retries)))
        return model

    def backup(self) -> Backup:
        return Backup(name=self.name, model=self.model())


def _agent(model: FunctionModel, **kwargs: Any) -> Agent:
    return Agent(model, output_type=ToolOutput(Pick), retries=2, **kwargs)


async def _real_exception(step: str, *, validator: bool = False) -> Exception:
    agent = _agent(_Script("m", [step]).model())
    if validator:

        @agent.output_validator
        def _v(o: Pick) -> Pick:
            raise ModelRetry("nope")

    try:
        await agent.run("hi")
    except Exception as exc:  # noqa: BLE001
        return exc
    raise AssertionError("the run did not fail")


async def _run(
    primary: _Script, backups: list[Backup], purpose: str = "routing"
) -> tuple[Any, list[tuple]]:
    writes: list[tuple] = []

    def _write(audit_event_id, sequence, event_type, actor, payload=None):
        writes.append((event_type, payload))

    def _write_step(audit_event_id, sequence, event_type, actor, payload, stream_payload):
        writes.append((event_type, payload))

    with (
        patch("backend.agents.llm.write_trace_event", side_effect=_write),
        patch("backend.agents.llm.write_trace_event_streamed_as", side_effect=_write_step),
        patch("backend.agents.llm.random.uniform", return_value=0.001),
    ):
        try:
            result = await run_agent_with_retry_fallback(
                _agent(primary.model()),
                "hello",
                backups=backups,
                audit_event_id=uuid.uuid4(),
                seq=[0],
                actor="supervisor",
                agent_purpose=purpose,
            )
        except Exception as exc:  # noqa: BLE001 — the outcome is the assertion
            return exc, writes
    return result.output, writes


# ---------------------------------------------------------------------------
# The classifier, against the installed pydantic-ai's real exception chain
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_real_prose_for_a_tool_call_chain_is_recognised_by_type():
    exc = await _real_exception("prose")
    # The pinned shape: an UnexpectedModelBehavior caused by a ToolRetryError.
    assert type(exc) is UnexpectedModelBehavior
    assert isinstance(exc.__cause__, ToolRetryError)
    assert "Exceeded maximum output retries (2)" in str(exc)
    assert not is_output_limit(exc)
    assert is_output_retries_exhausted(exc)
    assert _is_transient(exc)
    assert _kind_of(exc) == FAILURE_KIND_OUTPUT_RETRIES


@pytest.mark.asyncio
async def test_recognition_does_not_depend_on_the_message():
    exc = await _real_exception("prose")
    renamed = UnexpectedModelBehavior("something else entirely")
    renamed.__cause__ = exc.__cause__
    assert is_output_retries_exhausted(renamed)
    # ...and the old message with another cause is not it.
    assert not is_output_retries_exhausted(
        UnexpectedModelBehavior("Exceeded maximum output retries (2)")
    )


@pytest.mark.asyncio
async def test_an_output_validator_model_retry_exhaustion_stays_as_it_was():
    exc = await _real_exception("ok", validator=True)
    assert type(exc) is UnexpectedModelBehavior
    assert "Exceeded maximum output retries" in str(exc)
    assert isinstance(exc.__cause__, ModelRetry)
    assert not is_output_retries_exhausted(exc)
    assert not _is_transient(exc)
    assert _kind_of(exc) is None


@pytest.mark.asyncio
async def test_a_text_output_validator_model_retry_exhaustion_stays_as_it_was():
    """On a str-output agent pydantic-ai wraps a validator's ModelRetry in a
    ToolRetryError (UMB -> ToolRetryError -> ModelRetry): still not this."""
    agent = Agent(_Script("m", ["prose"]).model(), output_type=str, retries=2)

    @agent.output_validator
    def _v(o: str) -> str:
        raise ModelRetry("nope")

    with pytest.raises(UnexpectedModelBehavior) as info:
        await agent.run("hi")
    exc = info.value
    assert isinstance(exc.__cause__, ToolRetryError)
    assert isinstance(exc.__cause__.__cause__, ModelRetry)
    assert not is_output_retries_exhausted(exc)
    assert not _is_transient(exc)


@pytest.mark.asyncio
async def test_a_function_tool_retry_exhaustion_is_not_this_failure():
    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("lookup", {"q": 1})])  # bad args

    agent = Agent(FunctionModel(fn, model_name="m"), retries=2)

    @agent.tool_plain
    def lookup(q: str) -> str:
        return "ok"

    with pytest.raises(UnexpectedModelBehavior) as info:
        await agent.run("hi")
    assert not is_output_retries_exhausted(info.value)
    assert not _is_transient(info.value)


@pytest.mark.asyncio
async def test_a_schema_validation_exhaustion_stays_as_it_was():
    exc = await _real_exception("badargs")
    assert type(exc) is UnexpectedModelBehavior
    assert not is_output_retries_exhausted(exc)
    assert not _is_transient(exc)


@pytest.mark.asyncio
async def test_the_output_limit_is_not_this_failure():
    from pydantic_ai import Agent as A

    try:
        await A(_Script("m", ["length"]).model(), output_type=str).run("hi")
    except Exception as exc:  # noqa: BLE001
        assert is_output_limit(exc)
        assert not is_output_retries_exhausted(exc)
        assert _kind_of(exc) == "output_limit"
    else:
        raise AssertionError("the run did not fail")


def test_a_cyclic_cause_chain_terminates():
    a, b = UnexpectedModelBehavior("a"), RuntimeError("b")
    a.__cause__, b.__cause__ = b, a
    assert not is_output_retries_exhausted(a)


# ---------------------------------------------------------------------------
# One retry on the same model, then the backups; then the exhausted error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_retry_on_the_same_model_then_the_backup_answers():
    # Default budget (3 retries): this failure still spends only ONE retry.
    primary = _Script("primary", ["prose"])
    backup = _Script("backup", ["ok"])
    out, writes = await _run(primary, [backup.backup()])
    assert out == Pick(x=7)
    # pydantic-ai makes 1 + 2 output retries = 3 requests per run; two runs.
    assert (primary.requests, backup.requests) == (6, 1)
    assert [t for t, _ in writes].count(TraceEventType.LLM_RETRYING) == 1
    (hop,) = [p for t, p in writes if t == TraceEventType.LLM_FALLBACK]
    assert (hop["from_model"], hop["to_model"], hop["error_kind"]) == (
        "primary",
        "backup",
        FAILURE_KIND_OUTPUT_RETRIES,
    )
    (step,) = [p for t, p in writes if t == TraceEventType.LLM_STEP_MODELS]
    by_name = {m["identifier"]: m for m in step["models"]}
    assert by_name["primary"]["failed"] is True
    assert by_name["primary"]["failure_kind"] == FAILURE_KIND_OUTPUT_RETRIES


@pytest.mark.asyncio
async def test_no_backup_ends_on_the_output_retries_error_with_its_own_code():
    out, _ = await _run(_Script("primary", ["prose"]), [])
    assert isinstance(out, LLMTransientError)
    assert out.error_kind == FAILURE_KIND_OUTPUT_RETRIES
    assert ERROR_CODE_RETRYABLE["model_output_retries"] is True
    assert MODEL_OUTPUT_RETRIES_DETAIL == "The model did not give a usable answer. Try again."
    assert SECRET_PROSE not in MODEL_OUTPUT_RETRIES_DETAIL
    assert SECRET_PROSE not in str(out)


@pytest.mark.asyncio
async def test_the_one_retry_flag_is_shared_with_the_output_limit():
    # An output-limit stop used the call's one retry; the next run's prose
    # failure gets none and goes straight to the backup.
    primary = _Script("primary", ["length", "prose"])
    backup = _Script("backup", ["ok"])
    out, writes = await _run(primary, [backup.backup()])
    assert out == Pick(x=7)
    assert primary.requests == 1 + 3
    assert [t for t, _ in writes].count(TraceEventType.LLM_RETRYING) == 1


@pytest.mark.asyncio
async def test_a_model_with_retries_off_gets_no_retry_straight_to_backups():
    primary = _Script("primary", ["prose"])
    model = primary.model()
    tag_retry_policy(model, RetryPolicy(RetrySettings(max_retries=0)))

    class _Holder:
        def model(self) -> FunctionModel:
            return model

    out, writes = await _run(_Holder(), [_Script("backup", ["ok"]).backup()])  # type: ignore[arg-type]
    assert out == Pick(x=7)
    assert primary.requests == 3
    assert [t for t, _ in writes].count(TraceEventType.LLM_RETRYING) == 0


@pytest.mark.asyncio
async def test_the_failure_logs_one_warning_without_a_traceback(caplog):
    caplog.set_level(logging.DEBUG, logger="backend.agents.llm")
    out, _ = await _run(_Script("primary-m", ["prose"]), [], purpose="chat_policy")
    assert isinstance(out, LLMTransientError)
    lines = [r for r in caplog.records if "output retries" in r.getMessage()]
    # One line per occurrence: the first run (then retried) and the second.
    assert len(lines) == 2
    for record in lines:
        assert record.levelno == logging.WARNING
        assert record.exc_info is None
        text = record.getMessage()
        assert "primary-m" in text and "chat_policy" in text
        assert SECRET_PROSE not in text
    assert not [r for r in own_records(caplog, "backend") if r.levelno >= logging.ERROR]


# ---------------------------------------------------------------------------
# output_retries: the model's own setting, output budget only
# ---------------------------------------------------------------------------


def test_the_run_kwargs_carry_the_running_models_setting_and_respect_a_callers_own():
    model = FunctionModel(lambda m, i: ModelResponse(parts=[]), model_name="m")
    assert _output_retries_kwargs(model, {}) == {"retries": {"output": 2}}  # untagged: default
    tag_retry_policy(model, RetryPolicy(RetrySettings(output_retries=4)))
    assert _output_retries_kwargs(model, {}) == {"retries": {"output": 4}}
    assert _output_retries_kwargs(model, {"retries": 1}) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", [0, 3])
async def test_the_streaming_path_passes_the_models_output_retries(setting):
    from backend.agents.llm import run_agent_streaming

    seen: list[dict] = []

    class _Spy(Agent):
        def run_stream(self, *args: Any, **kwargs: Any):  # type: ignore[override]
            seen.append(kwargs)
            return super().run_stream(*args, **kwargs)

    model = _Script("m", ["ok"], output_retries=setting).model()
    agent = _Spy(model, output_type=str, retries=2)
    with patch("backend.agents.llm.write_trace_event"):
        try:
            await run_agent_streaming(agent, "hi", audit_event_id=uuid.uuid4(), seq=[0])
        except Exception:  # noqa: BLE001 - the scripted reply is not text; only the kwargs matter
            pass
    assert [k.get("retries") for k in seen][:1] == [{"output": setting}]


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", [0, 1, 4])
async def test_output_retries_reaches_the_agent_run(setting):
    primary = _Script("primary", ["prose"], output_retries=setting)
    out, _ = await _run(primary, [])
    assert isinstance(out, LLMTransientError)
    # 1 request + `setting` output retries, per run, over the engine's 2 runs.
    assert primary.requests == 2 * (1 + setting)


@pytest.mark.asyncio
async def test_a_backup_runs_under_its_own_output_retries():
    primary = _Script("primary", ["prose"], output_retries=1)
    backup = _Script("backup", ["prose"], output_retries=3)
    out, _ = await _run(primary, [backup.backup()])
    assert isinstance(out, LLMTransientError)
    assert primary.requests == 2 * (1 + 1)
    assert backup.requests == 2 * (1 + 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", [0, 5])
async def test_tool_retries_are_unchanged_by_the_output_setting(setting):
    """The agent's ``retries=2`` still governs a failing TOOL: the tool is run
    1 + 2 times whatever ``output_retries`` is."""
    tool_calls = {"n": 0}

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("flaky", {})])

    model = FunctionModel(fn, model_name="m")
    tag_retry_policy(model, RetryPolicy(RetrySettings(output_retries=setting)))
    agent = _agent(model)

    @agent.tool_plain
    def flaky() -> str:
        tool_calls["n"] += 1
        raise ModelRetry("try again")

    with (
        patch("backend.agents.llm.write_trace_event"),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
        pytest.raises(UnexpectedModelBehavior),
    ):
        from backend.agents.llm import run_agent_with_retry

        await run_agent_with_retry(agent, "hi", audit_event_id=uuid.uuid4(), seq=[0])
    assert tool_calls["n"] == 3


# ---------------------------------------------------------------------------
# The employee-facing mapping of a Continue
# ---------------------------------------------------------------------------


def test_a_continue_gets_the_same_code_and_detail():
    exc = LLMTransientError("m", None, 2, error_kind=FAILURE_KIND_OUTPUT_RETRIES)
    assert _continue_error(exc) == ("model_output_retries", MODEL_OUTPUT_RETRIES_DETAIL)
