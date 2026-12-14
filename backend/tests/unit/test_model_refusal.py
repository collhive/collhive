"""Classifying a permanent provider refusal.

``classify_model_refusal`` sorts the ``ModelHTTPError`` that survives the
retry engine and the backup walk: a permanent refusal gets a status, the
provider's own code, a category and the provider's bounded message; anything
temporary (or not a provider reply at all) is left to the existing handling.
"""

import logging

import pytest
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError

from backend.agents.llm import ProviderStreamError
from backend.constants import MODEL_REFUSAL_MESSAGE_MAX_CHARS
from backend.providers.refusal import (
    RefusalCategory,
    classify_model_refusal,
    log_model_refusal,
)

# The two refusals, exactly as the providers' SDKs hand them to
# pydantic-ai: Gemini's keeps its `error` envelope, Vercel's AI Gateway reaches
# us UNWRAPPED (the OpenAI SDK strips the envelope).
GEMINI_402 = {
    "error": {
        "code": 402,
        "message": (
            "Your prepayment credits are depleted. Please go to AI Studio at "
            "https://ai.studio/projects to manage your project and billing. "
            "Learn more at https://ai.google.dev/gemini-api/docs/billing#prepay. "
        ),
        "status": "RESOURCE_EXHAUSTED",
    }
}
VERCEL_403 = {
    "message": (
        "AI Gateway requires a valid credit card on file to service requests. "
        "Please visit https://vercel.com/d?to=%2F%5Bteam%5D%2F%7E%2Fai%3Fmodal%3Dadd-credit-card "
        "to add a card and unlock your free credits."
    ),
    "type": "customer_verification_required",
}


def _unwrapped(body: dict) -> dict:
    """The same error object without the `{"error": …}` envelope."""
    return body["error"] if "error" in body else body


def _http(status: int, body: object) -> ModelHTTPError:
    return ModelHTTPError(status_code=status, model_name="m", body=body)


def test_gemini_402_resource_exhausted_is_billing():
    refusal = classify_model_refusal(_http(402, GEMINI_402))
    assert refusal is not None
    assert refusal.status == 402
    assert refusal.provider_code == "RESOURCE_EXHAUSTED"
    assert refusal.category is RefusalCategory.BILLING
    assert refusal.message.startswith("Your prepayment credits are depleted.")


def test_vercel_403_customer_verification_required_is_billing_not_forbidden():
    refusal = classify_model_refusal(_http(403, VERCEL_403))
    assert refusal is not None
    assert (refusal.status, refusal.provider_code) == (403, "customer_verification_required")
    assert refusal.category is RefusalCategory.BILLING


def test_the_real_bodies_classify_the_same_wrapped_or_unwrapped():
    for status, body in ((402, GEMINI_402), (403, VERCEL_403)):
        for variant in (body, {"error": _unwrapped(body)}):
            refusal = classify_model_refusal(_http(status, variant))
            assert refusal is not None and refusal.category is RefusalCategory.BILLING
            assert refusal.message.startswith(
                "Your prepayment" if status == 402 else "AI Gateway requires"
            )


def test_resource_exhausted_needs_billing_wording_or_a_402_to_be_billing():
    body = {"error": {"status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded for this model."}}
    refusal = classify_model_refusal(_http(403, body))
    assert refusal is not None and refusal.category is RefusalCategory.FORBIDDEN
    body["error"]["message"] = "Please add credits to your account."
    refusal = classify_model_refusal(_http(403, body))
    assert refusal is not None and refusal.category is RefusalCategory.BILLING


def test_openai_insufficient_quota_402_is_billing_but_the_429_stays_temporary():
    body = {"error": {"message": "You exceeded your quota", "type": "insufficient_quota"}}
    refusal = classify_model_refusal(_http(402, body))
    assert refusal is not None and refusal.category is RefusalCategory.BILLING
    assert refusal.provider_code == "insufficient_quota"
    # OpenAI's own quota error is a 429: temporary, left to the retry engine.
    assert classify_model_refusal(_http(429, body)) is None


def test_openai_cases_read_unwrapped_too():
    quota = {"message": "You exceeded your quota", "type": "insufficient_quota"}
    refusal = classify_model_refusal(_http(402, quota))
    assert refusal is not None and refusal.category is RefusalCategory.BILLING
    assert refusal.provider_code == "insufficient_quota"
    assert classify_model_refusal(_http(429, quota)) is None
    key = {
        "message": "Incorrect API key",
        "type": "invalid_request_error",
        "code": "invalid_api_key",
    }
    refusal = classify_model_refusal(_http(401, key))
    assert refusal is not None
    assert (refusal.provider_code, refusal.category) == ("invalid_api_key", RefusalCategory.AUTH)
    model = {"message": "no such model", "type": "invalid_request_error", "code": "model_not_found"}
    refusal = classify_model_refusal(_http(404, model))
    assert refusal is not None and refusal.category is RefusalCategory.NOT_FOUND


def test_401_invalid_key_is_auth_with_the_code_over_the_type():
    body = {
        "error": {
            "message": "Incorrect API key provided",
            "type": "invalid_request_error",
            "code": "invalid_api_key",
        }
    }
    refusal = classify_model_refusal(_http(401, body))
    assert refusal is not None
    assert refusal.category is RefusalCategory.AUTH
    assert refusal.provider_code == "invalid_api_key"


def test_anthropic_authentication_error_type_is_auth():
    body = {
        "type": "error",
        "error": {"type": "authentication_error", "message": "invalid x-api-key"},
    }
    refusal = classify_model_refusal(_http(401, body))
    assert refusal is not None
    assert (refusal.provider_code, refusal.category) == (
        "authentication_error",
        RefusalCategory.AUTH,
    )


def test_a_gemini_400_for_a_bad_key_is_auth_by_its_message():
    body = {
        "error": {
            "code": 400,
            "message": "API key not valid. Please pass a valid API key.",
            "status": "INVALID_ARGUMENT",
        }
    }
    refusal = classify_model_refusal(_http(400, body))
    assert refusal is not None and refusal.category is RefusalCategory.AUTH


def test_404_unknown_model_is_not_found():
    body = {
        "error": {
            "message": "The model `x` does not exist",
            "type": "invalid_request_error",
            "code": "model_not_found",
        }
    }
    refusal = classify_model_refusal(_http(404, body))
    assert refusal is not None and refusal.category is RefusalCategory.NOT_FOUND


def test_a_plain_403_is_forbidden():
    refusal = classify_model_refusal(
        _http(403, {"error": {"message": "nope", "type": "permission_error"}})
    )
    assert refusal is not None and refusal.category is RefusalCategory.FORBIDDEN


@pytest.mark.parametrize(
    ("status", "category"),
    [
        (402, RefusalCategory.BILLING),
        (401, RefusalCategory.AUTH),
        (403, RefusalCategory.FORBIDDEN),
        (404, RefusalCategory.NOT_FOUND),
        (400, RefusalCategory.REJECTED),
        (422, RefusalCategory.REJECTED),
    ],
)
def test_the_status_alone_decides_when_the_provider_names_no_code(status, category):
    refusal = classify_model_refusal(_http(status, {"error": {"message": "unspecified"}}))
    assert refusal is not None
    assert (refusal.provider_code, refusal.category) == (None, category)


def test_a_generic_400_is_rejected():
    refusal = classify_model_refusal(_http(400, {"error": {"message": "bad request"}}))
    assert refusal is not None
    assert refusal.category is RefusalCategory.REJECTED
    assert refusal.provider_code is None


@pytest.mark.parametrize(
    "body", [None, "", "not json at all", "{broken", [1, 2], 42, {"error": "oops"}]
)
def test_a_malformed_body_still_classifies_by_status(body):
    refusal = classify_model_refusal(_http(400, body))
    assert refusal is not None
    assert refusal.category is RefusalCategory.REJECTED
    assert refusal.provider_code is None


def test_a_json_string_body_is_read():
    import json

    refusal = classify_model_refusal(_http(402, json.dumps(GEMINI_402)))
    assert refusal is not None and refusal.provider_code == "RESOURCE_EXHAUSTED"


def test_the_message_is_bounded_and_single_line():
    body = {"error": {"message": "credits\n" + "x" * 5000, "status": "RESOURCE_EXHAUSTED"}}
    refusal = classify_model_refusal(_http(402, body))
    assert refusal is not None
    assert len(refusal.message) == MODEL_REFUSAL_MESSAGE_MAX_CHARS
    assert refusal.message.endswith("…") and "\n" not in refusal.message


@pytest.mark.parametrize("status", [429, 502, 503, 504, 529, 500, 501])
def test_temporary_and_server_statuses_are_not_refusals(status):
    assert classify_model_refusal(_http(status, GEMINI_402)) is None


def test_other_exceptions_are_not_refusals():
    assert classify_model_refusal(RuntimeError("x")) is None
    assert classify_model_refusal(ModelAPIError(model_name="m", message="connection reset")) is None


def test_an_in_stream_error_follows_its_own_verdict():
    temporary = ProviderStreamError(
        model_name="m",
        status_code=None,
        error_kind="overloaded",
        transient=True,
        provider_message="busy",
    )
    assert classify_model_refusal(temporary) is None
    permanent = ProviderStreamError(
        model_name="m",
        status_code=None,
        error_kind="billing",
        transient=False,
        provider_message="Out of credits",
    )
    refusal = classify_model_refusal(permanent)
    assert refusal is not None
    assert (refusal.status, refusal.category) == (None, RefusalCategory.BILLING)
    assert refusal.message == "Out of credits"


def test_the_log_line_is_one_warning_with_no_traceback(caplog):
    exc = _http(402, GEMINI_402)
    exc.model_display_name = "Gemini Flash"  # type: ignore[attr-defined]
    refusal = classify_model_refusal(exc)
    assert refusal is not None
    with caplog.at_level(logging.INFO):
        log_model_refusal(logging.getLogger("test.refusal"), "Chat turn for user u1", exc, refusal)
    [record] = [r for r in caplog.records if r.name == "test.refusal"]
    assert record.levelno == logging.WARNING and not record.exc_info
    text = record.getMessage()
    for part in (
        "u1",
        "Gemini Flash",
        "402",
        "RESOURCE_EXHAUSTED",
        "billing",
        "prepayment credits",
    ):
        assert part in text
    assert refusal.summary().startswith(
        "billing or credits problem at the provider (402 RESOURCE_EXHAUSTED) — Your prepayment"
    )


@pytest.mark.parametrize(
    ("status", "body"),
    [
        # OpenAI
        (
            400,
            {
                "message": "This model's maximum context length is 128000 tokens.",
                "type": "invalid_request_error",
                "code": "context_length_exceeded",
            },
        ),
        # Anthropic
        (
            400,
            {
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": "prompt is too long: 250000 tokens > 200000 maximum",
                },
            },
        ),
        # Gemini
        (
            400,
            {
                "error": {
                    "code": 400,
                    "status": "INVALID_ARGUMENT",
                    "message": "The input token count (2000000) exceeds the maximum number "
                    "of tokens allowed (1048576).",
                }
            },
        ),
        (413, {"error": {"message": "Request Entity Too Large"}}),
    ],
    ids=["openai", "anthropic", "gemini", "413"],
)
def test_a_conversation_over_the_context_window_is_too_long(status, body):
    refusal = classify_model_refusal(_http(status, body))
    assert refusal is not None and refusal.category is RefusalCategory.TOO_LONG


def test_an_ordinary_invalid_request_is_not_too_long():
    body = {"error": {"type": "invalid_request_error", "message": "temperature out of range"}}
    refusal = classify_model_refusal(_http(400, body))
    assert refusal is not None and refusal.category is RefusalCategory.REJECTED


@pytest.mark.parametrize("code", ["author_field_missing", "oauth_flow", "authority_unknown"])
def test_code_words_match_whole_tokens_not_substrings(code):
    refusal = classify_model_refusal(_http(400, {"error": {"type": code, "message": "x"}}))
    assert refusal is not None and refusal.category is RefusalCategory.REJECTED


@pytest.mark.parametrize(
    ("code", "category"),
    [
        ("authentication_error", RefusalCategory.AUTH),
        ("billing_hard_limit_reached", RefusalCategory.BILLING),
        ("model_not_found", RefusalCategory.NOT_FOUND),
        ("permission_denied", RefusalCategory.FORBIDDEN),
        ("PERMISSION_DENIED", RefusalCategory.FORBIDDEN),
    ],
)
def test_whole_token_matching_still_catches_the_real_codes(code, category):
    refusal = classify_model_refusal(_http(400, {"error": {"type": code, "message": "x"}}))
    assert refusal is not None and refusal.category is category


def test_without_links_replaces_every_url_and_keeps_the_rest():
    from backend.providers.refusal import without_links

    assert without_links("Go to https://a.example/x?y=1 now, or http://b.example.") == (
        "Go to [link] now, or [link]."
    )
    assert without_links("No links here.") == "No links here."
    assert "http" not in without_links(GEMINI_402["error"]["message"])


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("See HTTPS://EXAMPLE.COM/upper now", "See [link] now"),
        ("See Https://Example.com/Mixed.", "See [link]."),
        ("Pay at www.example.com/billing please", "Pay at [link] please"),
        ("Pay at WWW.EXAMPLE.COM/billing, then", "Pay at [link], then"),
        ("Open <https://x.com/a> now", "Open <[link]> now"),
        ("Open [https://x.com/a] or {http://y.com/b}", "Open [[link]] or {[link]}"),
        (
            "Contact billing@example.com or example.com/billing",
            "Contact billing@example.com or example.com/billing",
        ),
    ],
    ids=["upper", "mixed", "www", "WWW", "angle", "brackets", "bare-domain-untouched"],
)
def test_link_redaction_covers_case_www_and_brackets(text, expected):
    from backend.providers.refusal import without_links

    assert without_links(text) == expected


def test_the_real_bodies_are_fully_redacted():
    from backend.providers.refusal import without_links

    gemini = classify_model_refusal(_http(402, GEMINI_402))
    vercel = classify_model_refusal(_http(403, VERCEL_403))
    assert gemini is not None and vercel is not None
    assert without_links(gemini.message) == (
        "Your prepayment credits are depleted. Please go to AI Studio at [link] to manage "
        "your project and billing. Learn more at [link]."
    )
    assert without_links(vercel.message) == (
        "AI Gateway requires a valid credit card on file to service requests. "
        "Please visit [link] to add a card and unlock your free credits."
    )


def test_openrouter_maximum_context_length_is_too_long():
    body = {
        "error": {
            "code": 400,
            "message": "This endpoint's maximum context length is 8192 tokens. "
            "However, you requested about 9000 tokens.",
        }
    }
    refusal = classify_model_refusal(_http(400, body))
    assert refusal is not None and refusal.category is RefusalCategory.TOO_LONG


def test_a_loose_context_window_mention_is_not_too_long():
    body = {
        "error": {
            "type": "invalid_request_error",
            "message": "Unsupported parameter: context window option",
        }
    }
    refusal = classify_model_refusal(_http(400, body))
    assert refusal is not None and refusal.category is RefusalCategory.REJECTED
