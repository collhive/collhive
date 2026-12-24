"""The answer detail level has three spellings that must agree: the ``DetailLevel`` StrEnum (builds
``ck_users_detail_level`` / ``ck_groups_detail_level``, see ``test_enum_check_parity.py``), the
``DetailLevelLiteral`` the API schemas use so OpenAPI/TypeScript get a closed enum, and the
instruction table that gives each level its prompt sentence."""

from typing import get_args

import pytest
from pydantic import ValidationError as PydanticValidationError

from backend.constants import (
    DETAIL_LEVEL_INSTRUCTIONS,
    MARKDOWN_FORMAT_INSTRUCTION,
    detail_level_instruction,
)
from backend.db.constants import DetailLevel
from backend.schemas.detail_level import DetailLevelLiteral, DetailLevelRequest
from backend.services.detail_level import check_detail_level
from backend.services.errors import ValidationError


def test_literal_enum_and_instruction_table_agree() -> None:
    values = {level.value for level in DetailLevel}
    assert values == {"plain", "balanced", "technical"}
    assert set(get_args(DetailLevelLiteral)) == values
    assert set(DETAIL_LEVEL_INSTRUCTIONS) == values


def test_each_level_has_its_own_fixed_sentence() -> None:
    assert detail_level_instruction(None) == ""
    assert DETAIL_LEVEL_INSTRUCTIONS["plain"] == (
        "Write for a reader who is not technical: use everyday words, summarise tool results "
        "instead of quoting raw data, field names, codes or command output, and explain any "
        "term you must use. Still say plainly when something failed or could not be done."
    )
    assert DETAIL_LEVEL_INSTRUCTIONS["balanced"] == (
        "Write for a reader who is comfortable with some technical detail: lead with the "
        "answer in plain words, then include the key technical specifics (names, values, "
        "short output) where they help."
    )
    assert DETAIL_LEVEL_INSTRUCTIONS["technical"] == (
        "Write for a technical reader: include exact names, values, identifiers, error "
        "messages and relevant command output, and skip basic explanations."
    )
    assert all(MARKDOWN_FORMAT_INSTRUCTION not in t for t in DETAIL_LEVEL_INSTRUCTIONS.values())


def test_the_request_body_takes_a_level_or_null_and_nothing_else() -> None:
    assert DetailLevelRequest(detail_level=None).detail_level is None
    assert DetailLevelRequest(detail_level="plain").detail_level == "plain"
    with pytest.raises(PydanticValidationError):
        DetailLevelRequest(detail_level="loud")
    with pytest.raises(PydanticValidationError):
        DetailLevelRequest()  # the field is required: clearing is an explicit null


def test_the_service_validator_refuses_anything_else() -> None:
    assert check_detail_level(None) is None
    assert check_detail_level("balanced") == "balanced"
    assert check_detail_level(DetailLevel.TECHNICAL) == "technical"
    for bad in ("", "Plain", "loud"):
        with pytest.raises(ValidationError):
            check_detail_level(bad)
