"""The prompt-history endpoint's wire contract."""

from backend.constants import PROMPT_HISTORY_MAX_LIMIT, PROMPT_HISTORY_MAX_PERSONAS
from backend.main import create_app


def _spec() -> dict:
    return create_app().openapi()


def test_route_shape():
    op = _spec()["paths"]["/api/conversations/prompt-history"]["get"]
    params = {p["name"]: p for p in op["parameters"]}
    assert set(params) == {"persona_ids", "q", "limit"}
    assert params["persona_ids"]["required"] is True
    assert params["persona_ids"]["schema"]["type"] == "array"
    assert params["persona_ids"]["schema"]["minItems"] == 1
    assert params["persona_ids"]["schema"]["maxItems"] == PROMPT_HISTORY_MAX_PERSONAS
    assert params["limit"]["schema"]["maximum"] == PROMPT_HISTORY_MAX_LIMIT
    ref = op["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    assert ref.endswith("/PromptHistoryOut")


def test_response_models():
    schemas = _spec()["components"]["schemas"]
    out = schemas["PromptHistoryOut"]
    assert set(out["properties"]) == {"items", "truncated"}
    assert out["required"] == ["items"]
    item = schemas["PromptHistoryItem"]
    assert set(item["properties"]) == {
        "message_id",
        "conversation_id",
        "text",
        "persona_id",
        "skill_id",
        "sent_at",
    }
    assert "skill_id" not in item["required"]
