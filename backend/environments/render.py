"""Render a declared tool's argv template into the argv one call runs
(the 2026-10-13 argv-rendering decision).

Pure: no database, no I/O. The runtime calls ``render_argv`` with the
tool's stored template and input schema (both already accepted by
``backend/environments/validation.py``) and the model's arguments, and runs
the result with ``docker exec`` — never through a shell.

The rules:

- **One item, one token.** A template token renders to exactly one argv
  token: its placeholders are replaced by their values and nothing is ever
  split, joined or quoted (no shell reads it).
- **Groups.** ``{"when": p, "tokens": [...]}`` contributes its tokens iff
  its condition holds: for a boolean ``p``, when its value is ``true``
  (the given value, else the schema's ``default``, else false); for any
  other ``p``, when the argument is given. A group's tokens follow the same
  rules as any other token.
- **Missing values.** An argument that is absent or ``null`` is omitted. A
  placeholder whose parameter is omitted takes the property's ``default``;
  with no default the call is refused (``missing_value``, naming the
  parameter) — never rendered with a hole. (A group on that parameter is
  simply left out, so this applies to placeholders outside it.)
- **Values.** A string renders as-is. An integer renders in plain decimal
  digits (``800``; JSON's ``800.0`` is the integer 800). A number renders
  as the shortest decimal that reads back as the same double (Python's
  ``repr`` digits), always in positional notation, never an exponent, and
  with no trailing ``.0`` (``1.5``, ``0.0000001``, ``100000000000000000000``,
  ``2``); ``-0.0`` renders as ``0``. A Python ``int`` is formatted as an
  integer before any float conversion, so a huge integer stays exact; one
  too large to format (beyond Python's integer-to-string digit limit), a
  non-finite number, or a value of the wrong JSON type for its property is
  refused (``wrong_type``) — never an untyped crash. A boolean value never
  reaches a placeholder (save time refuses one).
- **Leading dash.** A **string** value (given, or the property's
  ``default``) whose first character is ``-`` is refused (``leading_dash``)
  unless its property carries ``"x-collhive-allow-leading-dash": true``. That
  is all it covers: a negative integer or number is never refused (the rule
  is strings-only, decision 2026-10-13), and it looks at the value
  itself, not at the token it lands in — a token whose template puts
  literal text or another value first (``--out={p}``, ``{a}{p}``) can
  still end up starting with ``-`` (e.g. when ``{a}`` renders empty).
  Save time refuses a string ``default`` or ``enum`` value starting with
  ``-`` unless the property allows it, so a stored default never trips
  this.
- **Template shape.** The stored template is re-checked, never trusted: a
  first item that is not a literal token, an item that is neither a token
  nor a well-formed group (``{"when": str, "tokens": [str, ...]}``), a
  placeholder naming no property, or a boolean placeholder is refused
  (``template_invalid``) — the DB CHECK does not look inside a group.

Value constraints the schema states (``enum``, ``pattern``, ``minimum``…)
and unknown arguments are the caller's to check against the input schema;
the renderer only needs each value's JSON type.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from backend.environments.validation import (
    ALLOW_LEADING_DASH_KEYWORD,
    Placeholder,
    is_argv_group,
    is_well_formed_argv_group,
    parse_argv_token,
)

#: Why a call could not be rendered.
ArgvRenderRefusalCode = Literal[
    "missing_value",
    "leading_dash",
    "wrong_type",
    "template_invalid",
]


@dataclass
class ArgvRenderError(Exception):
    """A call that cannot be rendered: ``code`` (closed set), ``parameter``
    (the parameter at fault, or None) and the sentence for the model."""

    code: ArgvRenderRefusalCode
    parameter: str | None
    message: str

    def __str__(self) -> str:
        return self.message


def format_number(value: int | float) -> str:
    """The shortest exact decimal for *value*, in positional notation (the
    rule in the module docstring)."""
    if isinstance(value, int):
        return str(value)
    if not math.isfinite(value):
        raise ValueError(f"{value!r} is not a finite number")
    if value == 0:
        return "0"
    text = format(Decimal(repr(value)).normalize(), "f")
    return text


def _wrong_type(name: str, expected: str, value: Any) -> ArgvRenderError:
    try:
        shown = repr(value)
    except ValueError:  # an int past Python's int-to-str digit limit
        shown = "an integer too large to write out"
    else:
        if len(shown) > 80:
            shown = f"a {type(value).__name__} value of {len(shown)} characters"
    return ArgvRenderError(
        "wrong_type", name, f"The argument {name!r} must be {expected}, got {shown}."
    )


def _format_or_refuse(name: str, expected: str, value: Any, as_integer: bool) -> str:
    """Format a numeric value, mapping every formatting failure (a huge
    float conversion, Python's int-to-str digit limit) to ``wrong_type``."""
    try:
        if isinstance(value, int):
            return str(value)
        if as_integer:
            return str(int(value))
        return format_number(value)
    except (OverflowError, ValueError):
        raise _wrong_type(name, expected, value) from None


def _render_value(name: str, prop: dict[str, Any], value: Any) -> str:
    json_type = prop.get("type")
    if json_type == "string":
        if not isinstance(value, str):
            raise _wrong_type(name, "a string", value)
        if value.startswith("-") and prop.get(ALLOW_LEADING_DASH_KEYWORD) is not True:
            raise ArgvRenderError(
                "leading_dash",
                name,
                f"The argument {name!r} starts with '-', which this command does not "
                "accept for it; pass a value that does not start with '-'.",
            )
        return value
    if json_type == "integer":
        # An int is exact as it is; a float must be finite and whole.
        if isinstance(value, bool) or not (
            isinstance(value, int)
            or (isinstance(value, float) and math.isfinite(value) and value.is_integer())
        ):
            raise _wrong_type(name, "an integer", value)
        return _format_or_refuse(name, "an integer", value, as_integer=True)
    if json_type == "number":
        if isinstance(value, bool) or not (
            isinstance(value, int) or (isinstance(value, float) and math.isfinite(value))
        ):
            raise _wrong_type(name, "a number", value)
        return _format_or_refuse(name, "a number", value, as_integer=False)
    raise ArgvRenderError(
        "template_invalid",
        name,
        f"The parameter {name!r} ({json_type}) cannot be written into a command argument.",
    )


def render_argv(
    template: list[Any], input_schema: dict[str, Any], args: dict[str, Any]
) -> list[str]:
    """The argv for one call of a declared tool (rules: module docstring).
    Raises ``ArgvRenderError`` instead of ever returning a wrong argv."""
    properties: dict[str, Any] = (input_schema or {}).get("properties") or {}
    given = {k: v for k, v in (args or {}).items() if v is not None}

    def prop_of(name: str) -> dict[str, Any]:
        prop = properties.get(name)
        if not isinstance(prop, dict):
            raise ArgvRenderError(
                "template_invalid", name, f"The template names an undeclared parameter {name!r}."
            )
        return prop

    def render_token(token: str) -> str:
        try:
            parts = parse_argv_token(token)
        except ValueError as exc:
            raise ArgvRenderError("template_invalid", None, str(exc)) from exc
        out: list[str] = []
        for part in parts:
            if not isinstance(part, Placeholder):
                out.append(part)
                continue
            prop = prop_of(part.name)
            if part.name in given:
                value = given[part.name]
            elif "default" in prop:
                value = prop["default"]
            else:
                raise ArgvRenderError(
                    "missing_value",
                    part.name,
                    f"The argument {part.name!r} is needed to run this command and has "
                    "no default; pass a value for it.",
                )
            out.append(_render_value(part.name, prop, value))
        return "".join(out)

    def group_holds(when: str) -> bool:
        prop = prop_of(when)
        if prop.get("type") == "boolean":
            value = given.get(when, prop.get("default", False))
            if not isinstance(value, bool):
                raise ArgvRenderError(
                    "wrong_type", when, f"The argument {when!r} must be true or false."
                )
            return value
        return when in given

    if not isinstance(template, list) or not template or not isinstance(template[0], str):
        raise ArgvRenderError(
            "template_invalid", None, "The template's first item must be the program."
        )
    for item in template:
        if not isinstance(item, str) and not is_well_formed_argv_group(item):
            raise ArgvRenderError(
                "template_invalid",
                None,
                "The template holds an item that is neither a token nor a well-formed "
                'group {"when": "<parameter>", "tokens": ["<token>", ...]}.',
            )
    argv: list[str] = []
    for item in template:
        if is_argv_group(item):
            if group_holds(item["when"]):
                argv.extend(render_token(token) for token in item["tokens"])
        else:
            argv.append(render_token(item))
    return argv
