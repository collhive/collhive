"""``TrackedModel``: counts a model's calls while they run.

``resolve_model`` wraps every model it builds in this. It is a pydantic-ai
``WrapperModel`` that overrides only ``request`` and ``request_stream`` (tracked
for the whole stream, i.e. the async context manager's lifetime) and delegates
everything else - including unknown attributes - to the wrapped model. On a DEBUG turn it
also emits the stream-only ``llm_request_payload`` of each request, built from the exact
messages and parameters it passes on (``backend.agents.debug_payload``).
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models import Model, ModelRequestParameters, StreamedResponse
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.settings import ModelSettings
from pydantic_ai.tools import RunContext

from backend.activity.inflight import track_model_call
from backend.agents.debug_payload import emit_request_payload
from backend.providers.labels import model_label


class TrackedModel(WrapperModel):
    def __init__(self, wrapped: Model, model_id: UUID | None = None) -> None:
        super().__init__(wrapped)
        self.model_id_in_db = model_id

    def _track(self):
        # The label is tagged on the wrapper by `resolve_model` (after it is
        # built); an untagged model is named by its identifier.
        label = model_label(self)
        return track_model_call(
            model_id=self.model_id_in_db,
            model_display_name=label.display_name,
            provider_name=label.provider,
        )

    def _record(self, messages: list[ModelMessage], params: ModelRequestParameters) -> None:
        # A DEBUG turn only (a run helper opened a capture): the payload is built from the
        # messages and parameters this model is about to be sent.
        emit_request_payload(messages, params, model=self.wrapped, label=model_label(self))

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        self._record(messages, model_request_parameters)
        async with self._track():
            return await self.wrapped.request(messages, model_settings, model_request_parameters)

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncGenerator[StreamedResponse]:
        self._record(messages, model_request_parameters)
        async with (
            self._track(),
            self.wrapped.request_stream(
                messages, model_settings, model_request_parameters, run_context
            ) as response_stream,
        ):
            yield response_stream
