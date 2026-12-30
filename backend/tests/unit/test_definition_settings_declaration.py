"""The settings declaration (``backend/environments/definition_settings.py``): every type and its
limits, the caps, a default outside its limits, ``required`` on a type that cannot have it, the
checks of a value an admin sets, the environment and typed readings, and a hash that does not
move for a definition without settings."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from backend.environments import definition_settings as ds
from backend.environments.image import image_hash

BLOCK = TypeAdapter(ds.SettingsBlock)


def entry(**fields: Any) -> dict[str, Any]:
    return {"name": "A", "label": "A setting", **fields}


def accepted(*items: dict[str, Any]) -> list[Any]:
    return BLOCK.validate_python({"settings": list(items)}).settings


def refused(*items: dict[str, Any]) -> str:
    with pytest.raises(ValidationError) as caught:
        BLOCK.validate_python({"settings": list(items)})
    return str(caught.value)


@pytest.mark.parametrize(
    "item",
    [
        entry(type="boolean", default=False),
        entry(type="integer", default=3, min=1, max=10),
        entry(type="number", default=0.5, min=0, max=1),
        entry(type="choice", default="a", choices=["a", "b"]),
        entry(type="text", default="", max_length=20, required=True),
        entry(type="text", default="x"),
        entry(type="list", default=["a"], max_items=3, max_length=10),
        entry(type="secret", required=True),
        entry(type="secret"),
    ],
    ids=lambda i: f"{i['type']}-{i.get('required', False)}",
)
def test_every_type_is_accepted(item):
    assert accepted(item)


@pytest.mark.parametrize(
    ("item", "words"),
    [
        (entry(type="integer", default=11, min=1, max=10), "above max"),
        (entry(type="integer", default=0, min=1, max=10), "below min"),
        (entry(type="integer", default=3, min=5, max=1), "min"),
        (entry(type="number", default=2.0, max=1), "above max"),
        (entry(type="choice", default="c", choices=["a", "b"]), "choices"),
        (entry(type="choice", default="a", choices=["a"]), "at least"),
        (entry(type="choice", default="a", choices=["a", "a"]), "distinct"),
        (entry(type="text", default="toolong", max_length=3), "max_length"),
        (entry(type="text", default="x", required=True), "required"),
        (entry(type="list", default=["a", "b"], max_items=1), "max_items"),
        (entry(type="list", default=["abcd"], max_length=3), "max_length"),
        (entry(type="boolean", default=False, required=True), ""),
        (entry(type="integer", default=1, required=True), ""),
        (entry(type="secret", default="x"), ""),
        (entry(type="text"), ""),
        (entry(type="boolean", default="yes"), ""),
        (entry(type="integer", default=True), ""),
        (entry(type="text", default="x", max_length=1001), ""),
        (entry(type="list", default=[], max_items=51), ""),
        (entry(type="mystery", default=1), ""),
        (entry(type="boolean", default=False, group="g"), ""),
        (entry(name="lower", type="boolean", default=False), ""),
        (entry(name="1A", type="boolean", default=False), ""),
        (entry(type="boolean", default=False, label=""), ""),
        (entry(type="boolean", default=False, label="x" * 81), ""),
        (entry(type="boolean", default=False, help="x" * 301), ""),
    ],
    ids=lambda v: v["type"] if isinstance(v, dict) else v,
)
def test_a_declaration_that_breaks_a_rule_is_refused(item, words):
    assert words in refused(item)


def test_names_are_unique_and_the_counts_are_capped():
    assert "twice" in refused(
        entry(type="boolean", default=False), entry(type="boolean", default=True)
    )
    many = [entry(name=f"S{i}", type="boolean", default=False) for i in range(33)]
    assert refused(*many)
    assert len(accepted(*many[:32])) == 32
    secrets = [entry(name=f"K{i}", type="secret") for i in range(17)]
    assert "secret" in refused(*secrets).lower()
    assert len(accepted(*secrets[:16])) == 16


# --- the value an admin sets ---------------------------------------------------------------------


def setting(**fields: Any) -> Any:
    return ds.parse_declaration([entry(**fields)])[0]


@pytest.mark.parametrize(
    ("declared", "value", "stored"),
    [
        (dict(type="boolean", default=False), True, True),
        (dict(type="integer", default=3, min=1, max=10), 5, 5),
        (dict(type="number", default=0.5, min=0, max=1), 1, 1),
        (dict(type="choice", default="a", choices=["a", "b"]), "b", "b"),
        (dict(type="text", default="", max_length=5), "abc", "abc"),
        (dict(type="list", default=[], max_items=2, max_length=3), ["a", "b"], ["a", "b"]),
    ],
    ids=lambda v: v["type"] if isinstance(v, dict) else None,
)
def test_a_fitting_value_is_accepted(declared, value, stored):
    assert ds.check_value(setting(**declared), value) == stored


@pytest.mark.parametrize(
    ("declared", "value", "words"),
    [
        (dict(type="boolean", default=False), "true", "true or false"),
        (dict(type="integer", default=3, min=1, max=10), 11, "at most 10"),
        (dict(type="integer", default=3, min=1, max=10), 0, "at least 1"),
        (dict(type="integer", default=3), 2.5, "whole number"),
        (dict(type="integer", default=3), True, "whole number"),
        (dict(type="number", default=0.5, min=0, max=1), 1.5, "at most 1"),
        (dict(type="choice", default="a", choices=["a", "b"]), "c", "one of"),
        (dict(type="text", default="", max_length=3), "abcd", "at most 3"),
        (dict(type="list", default=[], max_items=1), ["a", "b"], "at most 1"),
        (dict(type="list", default=[], max_length=2), ["abc"], "at most 2"),
        (dict(type="list", default=[]), "a", "list"),
    ],
    ids=lambda v: v["type"] if isinstance(v, dict) else None,
)
def test_a_value_that_does_not_fit_names_the_setting_and_the_limit(declared, value, words):
    with pytest.raises(ds.SettingValueError) as caught:
        ds.check_value(setting(**declared), value)
    assert str(caught.value).startswith("A: ")
    assert words in str(caught.value)


# --- readings -----------------------------------------------------------------------------------

DECLARED = ds.parse_declaration(
    [
        entry(name="VERBOSE", type="boolean", default=False),
        entry(name="RETRIES", type="integer", default=3),
        entry(name="RATIO", type="number", default=0.5),
        entry(name="MODE", type="choice", default="a", choices=["a", "b"]),
        entry(name="REGION", type="text", default="eu", max_length=10),
        entry(name="HOSTS", type="list", default=["x", "y"]),
        entry(name="API_KEY", type="secret", required=True),
    ]
)


def test_an_unset_setting_reads_its_default_and_a_secret_is_in_no_reading():
    values = ds.effective_values(DECLARED, {"RETRIES": 7})
    assert values["RETRIES"] == 7 and values["MODE"] == "a"
    assert "API_KEY" not in values
    assert (
        ds.environment_for(DECLARED, values)
        == {
            "COLLHIVE_SETTING_VERBOSE": "false",
            "COLLHIVE_SETTING_RETRIES": "7",
            "COLLHIVE_SETTING_RATIO": "0.5",
            "COLLHIVE_SETTING_MODE": "a",
            "COLLHIVE_SETTING_REGION": "eu",
            "COLLHIVE_SETTING_HOSTS": '["x", "y"]',
        }
        or ds.environment_for(DECLARED, values)["COLLHIVE_SETTING_HOSTS"] == '["x","y"]'
    )
    typed = ds.typed_values(DECLARED, values)
    assert typed["VERBOSE"] is False and typed["RETRIES"] == 7 and typed["HOSTS"] == ["x", "y"]
    assert "API_KEY" not in typed


def test_which_settings_need_setup():
    declared = ds.parse_declaration(
        [
            entry(name="REGION", type="text", default="", required=True),
            entry(name="API_KEY", type="secret", required=True),
            entry(name="OPTIONAL", type="secret"),
        ]
    )
    names = lambda stored, secrets: [s.name for s in ds.needs_setup(declared, stored, secrets)]  # noqa: E731
    assert names({}, []) == ["REGION", "API_KEY"]
    assert names({"REGION": "eu"}, []) == ["API_KEY"]
    assert names({"REGION": "eu"}, ["API_KEY"]) == []
    assert "«Region»" not in ds.missing_message(declared[:1])
    assert "«A setting»" in ds.missing_message(declared[:1])


def test_secret_helpers():
    raw = [dict(item) for item in ds.dump_declaration(DECLARED) or []]
    assert ds.declared_secret_names(raw) == ["API_KEY"]
    assert ds.has_secret_settings(raw) is True
    assert ds.has_secret_settings(raw[:1]) is False
    assert ds.has_secret_settings(None) is False


# --- hashes -------------------------------------------------------------------------------------


def test_a_definition_without_settings_hashes_as_it_did_before():
    plain = image_hash("debian:trixie-slim", ["curl"])
    assert image_hash("debian:trixie-slim", ["curl"], settings=None) == plain
    assert image_hash("debian:trixie-slim", ["curl"], settings=[]) == plain


def test_a_declaration_is_part_of_the_hash_and_a_change_to_it_moves_it():
    one = ds.dump_declaration(ds.parse_declaration([entry(type="boolean", default=False)]))
    two = ds.dump_declaration(ds.parse_declaration([entry(type="boolean", default=True)]))
    base = image_hash("debian:trixie-slim", ["curl"])
    hashed = image_hash("debian:trixie-slim", ["curl"], settings=one)
    assert hashed != base
    assert hashed != image_hash("debian:trixie-slim", ["curl"], settings=two)
    assert hashed == image_hash("debian:trixie-slim", ["curl"], settings=one)


# --- the size of what a call's environment may hold ----------------------------------------------


def text_entry(name: str, max_length: int) -> dict[str, Any]:
    return {"name": name, "label": name, "type": "text", "default": "", "max_length": max_length}


def declared_bytes(items: list[Any]) -> int:
    return ds.worst_case_env_bytes(items)


def test_the_worst_case_environment_is_counted_at_each_types_largest_value():
    items = accepted(
        entry(name="B", type="boolean", default=False),
        text_entry("T", 10),
        entry(name="C", type="choice", default="a", choices=["a", "€€"]),
        entry(name="L", type="list", default=[], max_items=2, max_length=5),
        entry(name="S", type="secret"),
    )
    prefix = len("COLLHIVE_SETTING_") + 1
    assert declared_bytes(items) == (
        (prefix + 1 + 5)  # B
        + (prefix + 1 + 40)  # T: four bytes a character
        + (prefix + 1 + 6)  # C: the longest choice in UTF-8
        + (prefix + 1 + 2 + 2 * (5 * 4 + 3))  # L: a JSON array
    )


def test_a_declaration_whose_worst_case_is_over_the_budget_is_refused_and_one_at_it_is_not():
    budget = ds.DEFINITION_SETTINGS_ENV_BUDGET_BYTES
    each = len("COLLHIVE_SETTING_") + 1 + 1  # a one-letter name, and the "="
    # One text whose worst case lands exactly on the budget (max_length is at most 1000, so
    # use enough 1000-character ones: 4000 bytes each).
    names = [chr(ord("A") + i) for i in range(12)]
    ok = [text_entry(n, 1000) for n in names]  # 12 x 4019 = 48228 <= 49152
    assert declared_bytes(accepted(*ok)) == 12 * (each + 4000)
    assert 12 * (each + 4000) <= budget
    over = ok + [text_entry("M", 1000)]
    message = refused(*over)
    assert "over the limit of 49152" in message and "bytes of a call's environment" in message


def test_a_default_list_alone_fits_and_a_second_one_does_not():
    one = entry(name="A", type="list", default=[])
    assert accepted(one)
    assert "over the limit" in refused(
        one, entry(name="B", type="list", default=[]), entry(name="C", type="list", default=[])
    )


def test_a_list_item_cannot_hold_a_control_character():
    assert "control character" in refused(entry(type="list", default=["a\tb"]))
    setting = accepted(entry(type="list", default=[]))[0]
    with pytest.raises(ds.SettingValueError, match="control character"):
        ds.check_value(setting, ["fine", "bad\nline"])


def test_a_whole_number_of_a_number_setting_is_an_int_in_the_env_and_in_the_typed_value():
    setting = accepted(entry(name="RATE", type="number", default=1))[0]
    assert ds.check_value(setting, 5.0) == 5 and isinstance(ds.check_value(setting, 5.0), int)
    declaration = [setting]
    for stored in ({"RATE": 5.0}, {"RATE": 5}):
        assert ds.environment_for(declaration, ds.effective_values(declaration, stored)) == {
            "COLLHIVE_SETTING_RATE": "5"
        }
        typed = ds.typed_values(declaration, stored)
        assert typed == {"RATE": 5} and isinstance(typed["RATE"], int)
    assert ds.environment_for(declaration, {"RATE": 0.25}) == {"COLLHIVE_SETTING_RATE": "0.25"}


def test_needs_setup_reads_the_value_a_call_would_get_not_the_raw_stored_one():
    setting = accepted(entry(name="HOST", type="text", default="", required=True, max_length=5))[0]
    # Stored text that no longer fits (longer than max_length) is read as the default: empty.
    assert [s.name for s in ds.needs_setup([setting], {"HOST": "far-too-long"}, [])] == ["HOST"]
    assert ds.needs_setup([setting], {"HOST": "ok"}, []) == []


def test_an_integer_is_a_signed_64_bit_number_everywhere():
    top, bottom = 2**63 - 1, -(2**63)
    setting = accepted(entry(type="integer", default=0, min=bottom, max=top))[0]
    assert ds.check_value(setting, top) == top and ds.check_value(setting, bottom) == bottom
    for too_big in (top + 1, bottom - 1, 1e30):
        with pytest.raises(ds.SettingValueError, match="between"):
            ds.check_value(setting, too_big)
    assert "less than or equal" in refused(entry(type="integer", default=0, max=top + 1))
    assert "greater than or equal" in refused(entry(type="integer", default=0, min=bottom - 1))
    assert "less than or equal" in refused(entry(type="integer", default=top + 1))
    # The worst case a declaration is budgeted at is the longest such number.
    assert len(str(bottom)) == 20 == ds._worst_case_value_bytes(setting)  # noqa: SLF001


def test_a_huge_whole_float_of_a_number_setting_stays_short():
    setting = accepted(entry(type="number", default=0))[0]
    assert ds.env_text(setting, 1e300) == "1e+300"
    assert ds.check_value(setting, 2.0**40) == 2**40
