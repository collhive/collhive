"""The settings a definition declares, and the rules for their values.

A definition (a workspace or a service) may declare ``settings``: named values an admin sets in
Studio, which every call gets (decision 2026-12-29). This module is the ONE place the rules live;
it is pure (no database):

* the **declaration**: one entry per setting, a pydantic model per ``type`` (``boolean``,
  ``integer``, ``number``, ``choice``, ``text``, ``list``, ``secret``) with its own limits, a
  ``default`` that must satisfy them (none for a ``secret``), and ``required`` only where it makes
  sense. ``SettingsList`` adds the list rules: unique names, at most
  ``DEFINITION_SETTINGS_MAX`` entries of which at most ``DEFINITION_SECRET_SETTINGS_MAX`` secrets;
* the **value** an admin sets: ``check_value`` validates it against the declaration and raises
  ``SettingValueError`` naming the setting and the limit (the API turns it into a 422);
* its **delivery**: ``env_text`` is the text a workspace gets in ``COLLHIVE_SETTING_<NAME>``, and
  ``typed`` the value a code service reads in ``context.settings``;
* what **needs setup**: a required setting that has no value (a secret that is not set, a text
  whose value is still empty).

The declaration is stored as the canonical JSON ``dump_declaration`` writes, so the same
definition always has the same bytes (and the same hash).
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    TypeAdapter,
    model_validator,
)

from backend.constants import (
    DEFINITION_SECRET_SETTINGS_MAX,
    DEFINITION_SETTING_CHOICE_MAX_CHARS,
    DEFINITION_SETTING_CHOICES_MAX,
    DEFINITION_SETTING_CHOICES_MIN,
    DEFINITION_SETTING_ENV_PREFIX,
    DEFINITION_SETTING_HELP_MAX_CHARS,
    DEFINITION_SETTING_LABEL_MAX_CHARS,
    DEFINITION_SETTING_LIST_ITEM_MAX_CHARS,
    DEFINITION_SETTING_LIST_ITEMS_MAX,
    DEFINITION_SETTING_MISSING_MESSAGE,
    DEFINITION_SETTING_TEXT_MAX_CHARS,
    DEFINITION_SETTINGS_ENV_BUDGET_BYTES,
    DEFINITION_SETTINGS_MAX,
    SERVICE_SECRET_NAME_PATTERN,
)

SettingName = Annotated[str, Field(pattern=f"^{SERVICE_SECRET_NAME_PATTERN}$")]
_NAME_RE = re.compile(f"^{SERVICE_SECRET_NAME_PATTERN}$")

#: Every type a setting may have, in the order Studio offers them.
SETTING_TYPES = ("boolean", "integer", "number", "choice", "text", "list", "secret")


class SettingValueError(ValueError):
    """A value that does not fit its setting: ``str(error)`` names the setting and the limit."""

    def __init__(self, name: str, message: str) -> None:
        super().__init__(f"{name}: {message}")
        self.name = name
        self.message = message


class _Base(BaseModel):
    # extra="forbid": a typo (``maxlength``) or a field this version does not know is a refusal.
    model_config = ConfigDict(extra="forbid")

    name: SettingName = Field(
        description="The setting's name: upper-case letters, digits and underscores, starting "
        "with a letter (a workspace tool gets COLLHIVE_SETTING_<NAME>, a service reads "
        "context.settings['<NAME>'])."
    )
    label: str = Field(
        min_length=1, max_length=DEFINITION_SETTING_LABEL_MAX_CHARS, description="Shown in Studio."
    )
    help: str | None = Field(
        default=None,
        max_length=DEFINITION_SETTING_HELP_MAX_CHARS,
        description="Plain text under the field in Studio.",
    )


class BooleanSetting(_Base):
    type: Literal["boolean"]
    default: StrictBool


#: An ``integer`` setting (its value, default, ``min`` and ``max``) is a signed 64-bit whole number:
#: at most 20 characters, which the environment budget counts on.
_Int64 = Annotated[StrictInt, Field(ge=-(2**63), le=2**63 - 1)]


class IntegerSetting(_Base):
    type: Literal["integer"]
    default: _Int64
    min: _Int64 | None = None
    max: _Int64 | None = None

    @model_validator(mode="after")
    def _limits(self) -> IntegerSetting:
        _check_range(self.name, self.min, self.max, self.default)
        return self


class NumberSetting(_Base):
    type: Literal["number"]
    default: StrictInt | StrictFloat
    min: StrictInt | StrictFloat | None = None
    max: StrictInt | StrictFloat | None = None

    @model_validator(mode="after")
    def _limits(self) -> NumberSetting:
        for value in (self.default, self.min, self.max):
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError(f"{self.name}: a number must be finite")
        _check_range(self.name, self.min, self.max, self.default)
        return self


class ChoiceSetting(_Base):
    type: Literal["choice"]
    choices: list[
        Annotated[StrictStr, Field(min_length=1, max_length=DEFINITION_SETTING_CHOICE_MAX_CHARS)]
    ] = Field(min_length=DEFINITION_SETTING_CHOICES_MIN, max_length=DEFINITION_SETTING_CHOICES_MAX)
    default: StrictStr

    @model_validator(mode="after")
    def _limits(self) -> ChoiceSetting:
        if len(set(self.choices)) != len(self.choices):
            raise ValueError(f"{self.name}: the choices must be distinct")
        if self.default not in self.choices:
            raise ValueError(f"{self.name}: the default must be one of the choices")
        return self


class TextSetting(_Base):
    type: Literal["text"]
    default: StrictStr
    max_length: int = Field(
        default=DEFINITION_SETTING_TEXT_MAX_CHARS, ge=1, le=DEFINITION_SETTING_TEXT_MAX_CHARS
    )
    required: bool = Field(
        default=False,
        description="The tool cannot work until an admin sets a value (the default is empty).",
    )

    @model_validator(mode="after")
    def _limits(self) -> TextSetting:
        if "\x00" in self.default:
            raise ValueError(f"{self.name}: the default cannot contain a NUL character")
        if len(self.default) > self.max_length:
            raise ValueError(f"{self.name}: the default is longer than max_length")
        if self.required and self.default != "":
            raise ValueError(f"{self.name}: a required text has an empty default")
        return self


class ListSetting(_Base):
    type: Literal["list"]
    default: list[StrictStr]
    max_items: int = Field(
        default=DEFINITION_SETTING_LIST_ITEMS_MAX, ge=1, le=DEFINITION_SETTING_LIST_ITEMS_MAX
    )
    max_length: int = Field(
        default=DEFINITION_SETTING_LIST_ITEM_MAX_CHARS,
        ge=1,
        le=DEFINITION_SETTING_LIST_ITEM_MAX_CHARS,
        description="The most characters one item may have.",
    )

    @model_validator(mode="after")
    def _limits(self) -> ListSetting:
        _check_list(self.name, self.default, self.max_items, self.max_length)
        return self


class SecretSetting(_Base):
    type: Literal["secret"]
    required: bool = Field(
        default=False, description="The tool cannot work until an admin sets the secret."
    )


SettingDeclaration = Annotated[
    BooleanSetting
    | IntegerSetting
    | NumberSetting
    | ChoiceSetting
    | TextSetting
    | ListSetting
    | SecretSetting,
    Field(discriminator="type"),
]
_DECLARATION_ADAPTER: TypeAdapter[Any] = TypeAdapter(SettingDeclaration)


def _check_range(name: str, low: Any, high: Any, default: Any) -> None:
    if low is not None and high is not None and low > high:
        raise ValueError(f"{name}: min is greater than max")
    if low is not None and default < low:
        raise ValueError(f"{name}: the default is below min")
    if high is not None and default > high:
        raise ValueError(f"{name}: the default is above max")


def _has_control(text: str) -> bool:
    """A control character (a list item is one line of text; and JSON writes one of them as six
    bytes, which the size budget does not count)."""
    return any(ord(c) < 0x20 or ord(c) == 0x7F for c in text)


def _check_list(name: str, items: Sequence[str], max_items: int, max_length: int) -> None:
    if len(items) > max_items:
        raise ValueError(f"{name}: at most {max_items} items")
    for item in items:
        if len(item) > max_length:
            raise ValueError(f"{name}: an item is longer than {max_length} characters")
        if _has_control(item):
            raise ValueError(f"{name}: an item cannot contain a control character")


def _check_list_rules(items: list[Any]) -> list[Any]:
    names = [item.name for item in items]
    if len(set(names)) != len(names):
        duplicate = next(n for n in names if names.count(n) > 1)
        raise ValueError(f"the setting {duplicate} is declared twice")
    if sum(1 for item in items if item.type == "secret") > DEFINITION_SECRET_SETTINGS_MAX:
        raise ValueError(f"at most {DEFINITION_SECRET_SETTINGS_MAX} settings may be secrets")
    total = worst_case_env_bytes(items)
    if total > DEFINITION_SETTINGS_ENV_BUDGET_BYTES:
        raise ValueError(
            f"the ordinary settings could take {total} bytes of a call's environment at their "
            f"largest values, over the limit of {DEFINITION_SETTINGS_ENV_BUDGET_BYTES}: "
            "lower the largest text or list settings' max_length or max_items"
        )
    return items


def _worst_case_value_bytes(setting: Any) -> int:
    """The most bytes ``env_text`` can make of any value *setting* accepts."""
    kind = setting.type
    if kind == "boolean":
        return 5
    if kind == "integer":
        return 20  # a signed 64-bit whole number: "-9223372036854775808"
    if kind == "number":
        return 32
    if kind == "choice":
        return max(len(c.encode()) for c in setting.choices)
    if kind == "text":
        return setting.max_length * 4  # UTF-8: up to four bytes a character
    if kind == "list":
        # A JSON array: an item's characters take up to four bytes (UTF-8; an item holds no
        # control character), plus its quotes and comma.
        return 2 + setting.max_items * (setting.max_length * 4 + 3)
    return 0  # a secret is not in the environment


def worst_case_env_bytes(items: Sequence[Any]) -> int:
    """The bytes the ordinary settings of a declaration take in a call's environment when every
    one holds the largest value it accepts (``NAME=value``, each with the prefix)."""
    return sum(
        len(DEFINITION_SETTING_ENV_PREFIX) + len(item.name) + 1 + _worst_case_value_bytes(item)
        for item in items
        if item.type != "secret"
    )


#: The list a definition holds: at most ``DEFINITION_SETTINGS_MAX`` entries, unique names, at most
#: ``DEFINITION_SECRET_SETTINGS_MAX`` of them secrets.
SettingsList = Annotated[
    list[SettingDeclaration],
    Field(max_length=DEFINITION_SETTINGS_MAX),
]


class SettingsBlock(BaseModel):
    """The list on its own, validated by ``parse_declaration`` (a definition field uses the same
    rules through ``check_settings``)."""

    model_config = ConfigDict(extra="forbid")

    settings: SettingsList

    @model_validator(mode="after")
    def _rules(self) -> SettingsBlock:
        _check_list_rules(self.settings)
        return self


def check_settings(items: list[Any] | None) -> list[Any] | None:
    """The list rules for a definition's ``settings`` field (a field validator calls this)."""
    if items:
        _check_list_rules(items)
    return items


#: ``SettingsList`` with the list rules (unique names, at most 16 secrets, the size budget) applied
#: wherever a request carries it, not only in an import.
CheckedSettingsList = Annotated[SettingsList, AfterValidator(check_settings)]


def parse_declaration(raw: Iterable[Mapping[str, Any]] | None) -> list[Any]:
    """The stored declaration (a list of dicts) as models; ``[]`` for none. A stored list was
    validated when it was saved, so a failure here is a corrupt row."""
    if not raw:
        return []
    return [_DECLARATION_ADAPTER.validate_python(dict(item)) for item in raw]


def dump_declaration(items: Sequence[Any] | None) -> list[dict[str, Any]] | None:
    """The canonical JSON of a declaration, or None for none: what is stored, frozen on a build
    or a version and hashed. Absent optional fields (``help``, ``min``, ``max``) are left out."""
    if not items:
        return None
    return [item.model_dump(mode="json", exclude_none=True) for item in items]


def declaration_hash_part(declaration: Sequence[Mapping[str, Any]] | None) -> str | None:
    """The text a hash takes for a declaration: None when there is none (nothing without settings
    changes a hash), else its canonical JSON."""
    if not declaration:
        return None
    return json.dumps(list(declaration), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


# --- the value an admin sets -----------------------------------------------------------------


def _fail(name: str, message: str) -> SettingValueError:
    return SettingValueError(name, message)


def check_value(setting: Any, value: Any) -> Any:
    """*value* as a value of *setting* (a declaration model), or ``SettingValueError`` naming the
    setting and the limit it breaks. Returns the value in its stored form (a whole number kept
    an ``int``; a ``number`` with no fraction too). A ``secret`` is never
    checked here (its value is a string kept by the secret store)."""
    name = setting.name
    kind = setting.type
    if kind == "boolean":
        if not isinstance(value, bool):
            raise _fail(name, "must be true or false")
        return value
    if kind in ("integer", "number"):
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise _fail(name, "must be a number" if kind == "number" else "must be a whole number")
        if kind == "integer" and not isinstance(value, int):
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            else:
                raise _fail(name, "must be a whole number")
        if isinstance(value, float) and not math.isfinite(value):
            raise _fail(name, "must be a finite number")
        value = _whole_as_int(value)
        if kind == "integer" and not -(2**63) <= value <= 2**63 - 1:
            raise _fail(name, "must be between -9223372036854775808 and 9223372036854775807")
        if setting.min is not None and value < setting.min:
            raise _fail(name, f"must be at least {setting.min}")
        if setting.max is not None and value > setting.max:
            raise _fail(name, f"must be at most {setting.max}")
        return value
    if kind == "choice":
        if not isinstance(value, str) or value not in setting.choices:
            raise _fail(name, "must be one of: " + ", ".join(setting.choices))
        return value
    if kind == "text":
        if not isinstance(value, str):
            raise _fail(name, "must be text")
        if "\x00" in value:
            raise _fail(name, "cannot contain a NUL character")
        if len(value) > setting.max_length:
            raise _fail(name, f"must be at most {setting.max_length} characters")
        return value
    if kind == "list":
        if not isinstance(value, list) or not all(isinstance(i, str) for i in value):
            raise _fail(name, "must be a list of texts")
        if len(value) > setting.max_items:
            raise _fail(name, f"must have at most {setting.max_items} items")
        for item in value:
            if len(item) > setting.max_length:
                raise _fail(name, f"each item must be at most {setting.max_length} characters")
            if _has_control(item):
                raise _fail(name, "an item cannot contain a control character")
        return list(value)
    raise _fail(name, "a secret is set through the secret store, not as a value")


def _whole_as_int(value: Any) -> Any:
    """A number with no fraction as an ``int``: ``5.0`` and ``5`` are one value, and a workspace
    or service reads it the same way whichever the admin typed."""
    # Only below 2**53, where a float is exact: a huge float stays a float (its text is short).
    if isinstance(value, float) and value.is_integer() and abs(value) < 2**53:
        return int(value)
    return value


def default_of(setting: Any) -> Any:
    """The value a setting has while no admin has set one (None for a secret)."""
    return None if setting.type == "secret" else setting.default


def effective_values(declaration: Sequence[Any], stored: Mapping[str, Any]) -> dict[str, Any]:
    """Every ordinary setting's value now: the stored one while it still fits the declaration,
    else the default. A stored value that no longer fits is read as the default (the update that
    narrowed the declaration deletes the row; this keeps a call safe whatever is in the table)."""
    values: dict[str, Any] = {}
    for setting in declaration:
        if setting.type == "secret":
            continue
        if setting.name in stored:
            try:
                values[setting.name] = check_value(setting, stored[setting.name])
                continue
            except SettingValueError:
                pass
        values[setting.name] = default_of(setting)
    return values


def env_text(setting: Any, value: Any) -> str:
    """The text a workspace gets for an ordinary setting in ``COLLHIVE_SETTING_<NAME>``: ``true``
    or ``false`` for a boolean, a decimal for a number, the text for a text or a choice, a JSON
    array for a list."""
    if setting.type == "boolean":
        return "true" if value else "false"
    if setting.type in ("integer", "number"):
        value = _whole_as_int(value)
        return repr(value) if isinstance(value, float) else str(value)
    if setting.type == "list":
        return json.dumps(list(value), ensure_ascii=False, separators=(",", ":"))
    return str(value)


def env_variable(name: str) -> str:
    return f"{DEFINITION_SETTING_ENV_PREFIX}{name}"


def environment_for(declaration: Sequence[Any], values: Mapping[str, Any]) -> dict[str, str]:
    """``{COLLHIVE_SETTING_<NAME>: text}`` for every ordinary setting of *declaration*."""
    return {
        env_variable(s.name): env_text(s, values[s.name])
        for s in declaration
        if s.type != "secret" and s.name in values
    }


def typed_values(declaration: Sequence[Any], values: Mapping[str, Any]) -> dict[str, Any]:
    """What a code service reads in ``context.settings``: each ordinary setting, typed."""
    return {
        s.name: _whole_as_int(values[s.name]) if s.type == "number" else values[s.name]
        for s in declaration
        if s.type != "secret" and s.name in values
    }


def secret_names(declaration: Sequence[Any]) -> list[str]:
    return [s.name for s in declaration if s.type == "secret"]


def has_secrets(declaration: Sequence[Any] | None) -> bool:
    return any(s.type == "secret" for s in declaration or ())


def declared_secret_names(raw: Iterable[Mapping[str, Any]] | None) -> list[str]:
    """The names of the secret settings of a STORED declaration (the dicts, not models)."""
    return [str(s["name"]) for s in raw or () if s.get("type") == "secret"]


def has_secret_settings(raw: Iterable[Mapping[str, Any]] | None) -> bool:
    """Whether a stored declaration holds a secret setting: what makes a workspace take secrets
    (``backend.environments.manifest.takes_secrets``)."""
    return any(s.get("type") == "secret" for s in raw or ())


def needs_setup(
    declaration: Sequence[Any], stored: Mapping[str, Any], secrets_set: Iterable[str]
) -> list[Any]:
    """The declared settings that are required and still not set: a ``secret`` with no stored
    value, a ``text`` whose value is empty."""
    set_names = set(secrets_set)
    missing: list[Any] = []
    for setting in declaration:
        if not getattr(setting, "required", False):
            continue
        if setting.type == "secret":
            if setting.name not in set_names:
                missing.append(setting)
        elif setting.type == "text":
            current = effective_values([setting], stored)[setting.name]
            if not isinstance(current, str) or current == "":
                missing.append(setting)
    return missing


def missing_message(missing: Sequence[Any]) -> str:
    """What the model is told when a call is refused for a required setting."""
    labels = ", ".join(f"«{s.label}»" for s in missing)
    return DEFINITION_SETTING_MISSING_MESSAGE.format(labels=labels)


def is_valid_name(name: str) -> bool:
    return bool(_NAME_RE.fullmatch(name))
