"""The rules an execution environment's definition must satisfy.

Pure (no database): ``backend/services/execution_environments.py`` runs
these before every write and turns an ``EnvironmentDefinitionError`` into a
structured 422 (``ExecutionEnvironmentRefusal``: ``code``, ``field``,
``message``). Every bound is a ``backend/constants.py`` constant that a
CHECK constraint (migration 0130) mirrors as the backstop.

Declared tools follow the CLI wrapper's discipline (``backend/api_wrappers/
cli_transport.py``): argv only, never a shell. Its parameter-list model
(``CliOperation.parameters`` with flags) does not fit an environment tool, so
the template here is a list of argv items with ``{param}`` placeholders
(groups since migration 0134):

- an item is a **token** (a string) or a **group**
  ``{"when": "<param>", "tokens": ["<token>", ...]}``: one or more tokens
  included only when its condition holds. Groups do not nest;
- a token is a literal, or carries one or more ``{name}`` placeholders
  (``--out={path}``); ``{{`` and ``}}`` stand for literal braces; any other
  brace is refused;
- every placeholder names a property of the tool's ``input_schema``, and
  every property is used, as a placeholder or as a group's ``when`` (a
  declared parameter the command never sees is a typo, not a feature);
- a group's ``when`` names an **optional** parameter (the group is included
  when the parameter is given) or a **boolean** one (included when it is
  true). A required non-boolean parameter would always include the group,
  so it is refused;
- a **boolean** parameter is only ever a group's condition: a boolean
  ``{placeholder}`` is refused (it would render the word ``true``);
- the first item (the program) is a literal token, never a group, and does
  not start with ``-`` — the model never chooses what runs, and the program
  is never mistaken for an option;
- at most ``ENVIRONMENT_ARGV_MAX_TOKENS`` tokens, counting every group's
  tokens;
- no NUL byte (argv cannot carry one). Shell metacharacters are allowed:
  no shell ever reads the tokens, so ``|`` or ``;`` reach the program as
  plain characters (unlike the CLI wrapper's subcommand tokens, which run
  on the CollHive host).

A string property may carry ``"x-collhive-allow-leading-dash": true``: the
renderer (``backend/environments/render.py``) otherwise refuses a value
starting with ``-``.

``parse_argv_token`` is the one parser of the token syntax; the renderer
uses it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from backend.constants import (
    DEFAULT_ENVIRONMENT_HELPER_MAX_BYTES,
    DEFAULT_ENVIRONMENT_HELPER_MAX_COUNT,
    DEFAULT_STREAM_MAX_FPS,
    DEFAULT_STREAM_MAX_FRAME_BYTES,
    ENVIRONMENT_ARGV_MAX_TOKENS,
    ENVIRONMENT_HELPER_MAX_BYTES_MAX,
    ENVIRONMENT_HELPER_MAX_BYTES_MIN,
    ENVIRONMENT_HELPER_MAX_COUNT_MAX,
    ENVIRONMENT_HELPER_MAX_COUNT_MIN,
    ENVIRONMENT_IDLE_TIMEOUT_MAX_SECONDS,
    ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS,
    ENVIRONMENT_MAX_FILES,
    ENVIRONMENT_MAX_INSTANCES_MAX,
    ENVIRONMENT_MAX_INSTANCES_MIN,
    ENVIRONMENT_MAX_LIFETIME_MAX_SECONDS,
    ENVIRONMENT_MAX_LIFETIME_MIN_SECONDS,
    ENVIRONMENT_MAX_NPM_PACKAGES,
    ENVIRONMENT_MAX_PACKAGES,
    ENVIRONMENT_MAX_PIP_PACKAGES,
    ENVIRONMENT_MAX_TOOLS,
    ENVIRONMENT_TOOL_SECRET_INPUTS_MAX,
    ENVIRONMENT_TOOL_TIMEOUT_MAX_SECONDS,
    ENVIRONMENT_TOOL_TIMEOUT_MIN_SECONDS,
    STREAM_MAX_FPS_MAX,
    STREAM_MAX_FPS_MIN,
    STREAM_MAX_FRAME_BYTES_MAX,
    STREAM_MAX_FRAME_BYTES_MIN,
    WORKSPACE_TAKES_SECRETS_EXEC_MESSAGE,
)
from backend.environments.build_files import FileError, check_files
from backend.environments.helper_files import (
    HelperFileError,
    check_helpers,
    refusal_code,
    refusal_field,
)
from backend.environments.image import (
    IMAGE_REFERENCE_RE,
    PACKAGE_NAME_RE,
    SpecError,
    check_npm_specs,
    check_pip_specs,
)
from backend.environments.manifest import (
    RESERVED_TOOL_NAMES,
    SECRET_FORBIDDEN_KEYWORDS,
    SECRET_KEYWORD,
    takes_secrets,
)
from backend.environments.manifest import (
    declared_secret_inputs as secret_inputs,
)

#: Why a definition was refused — the admin UI maps on the code, never on
#: the message.
EnvironmentRefusalCode = Literal[
    "display_name_blank",
    "name_blank",
    "base_image_invalid",
    "package_name_invalid",
    "package_duplicate",
    "too_many_packages",
    "pip_package_invalid",
    "pip_package_duplicate",
    "too_many_pip_packages",
    "npm_package_invalid",
    "npm_package_duplicate",
    "too_many_npm_packages",
    "python_disabled_with_packages",
    "node_disabled_with_packages",
    "file_url_invalid",
    "file_url_duplicate",
    "file_unpack_invalid",
    "file_strip_invalid",
    "file_sha256_invalid",
    "file_path_invalid",
    "file_path_duplicate",
    "too_many_files",
    "helper_path_invalid",
    "helper_path_reserved",
    "helper_not_text",
    "helper_file_too_large",
    "helper_total_too_large",
    "helper_too_many",
    "helper_duplicate",
    "helper_folder_conflict",
    "helper_executable_invalid",
    "idle_timeout_out_of_range",
    "max_lifetime_out_of_range",
    "idle_timeout_exceeds_lifetime",
    "max_instances_out_of_range",
    "helper_max_count_out_of_range",
    "helper_max_bytes_out_of_range",
    "stream_max_fps_out_of_range",
    "stream_max_frame_bytes_out_of_range",
    "network_allowlist_invalid",
    "network_allowlist_empty",
    "network_allowlist_without_internet",
    "too_many_network_allowlist_entries",
    "too_many_tools",
    "tool_name_invalid",
    "tool_name_reserved",
    "tool_name_duplicate",
    "input_schema_invalid",
    "input_schema_property_invalid",
    "secret_input_invalid",
    "secret_input_in_argv",
    "too_many_secret_inputs",
    "workspace_takes_secrets",
    "secret_name_invalid",
    "secret_value_required",
    "secret_value_invalid",
    "secret_value_too_large",
    "too_many_secrets",
    "setting_value_invalid",
    "setting_unknown",
    "setting_is_secret",
    "setting_not_secret",
    "settings_declaration_invalid",
    "argv_template_invalid",
    "argv_program_templated",
    "argv_placeholder_unknown",
    "argv_parameter_unused",
    "argv_group_invalid",
    "argv_group_condition_unknown",
    "argv_group_condition_required",
    "argv_boolean_placeholder",
    "input_schema_value_leading_dash",
    "tool_timeout_out_of_range",
    "tool_hints_conflict",
]

# Every pattern below is applied with ``fullmatch`` — never ``match`` with
# ``$``, which in Python also matches before a trailing newline, so
# "curl\n" would pass here and then fail Postgres's CHECK (whose ``$`` does
# not) with a 500 instead of a structured 422.

# The package-name and image-reference patterns live in
# `backend/environments/image.py` (`PACKAGE_NAME_RE`, `IMAGE_REFERENCE_RE`),
# shared with the sandbox runner, which re-checks a build request with them.
_PACKAGE_RE = PACKAGE_NAME_RE
# A declared tool's name — the same pattern as ck_environment_tools_name.
_TOOL_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
# An input-schema property name, hence a placeholder name.
_PARAM_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_IMAGE_RE = IMAGE_REFERENCE_RE

#: The per-property keyword that lets a string value start with ``-``
#: (boolean; strings only). The renderer refuses such a value otherwise.
ALLOW_LEADING_DASH_KEYWORD = "x-collhive-allow-leading-dash"
#: The per-property keyword that marks a string as an ``<attachment:N>`` token
#: of a file in the conversation (a service tool's file parameter;
#: boolean, strings only). It only informs the admin UI (a file input); the
#: dispatch resolves a token whether or not it is set.
ATTACHMENT_KEYWORD = "x-collhive-attachment"
#: A group's keys: exactly these two.
ARGV_GROUP_KEYS = frozenset({"when", "tokens"})

#: The JSON types a parameter may have: one argv token's worth of value.
SIMPLE_PARAM_TYPES = frozenset({"string", "integer", "number", "boolean"})
_SCHEMA_KEYS = frozenset(
    {"type", "properties", "required", "additionalProperties", "title", "description"}
)
_PROPERTY_KEYS = frozenset(
    {
        "type",
        "description",
        "title",
        "enum",
        "default",
        "minimum",
        "maximum",
        "minLength",
        "maxLength",
        "pattern",
        ALLOW_LEADING_DASH_KEYWORD,
        ATTACHMENT_KEYWORD,
        SECRET_KEYWORD,
    }
)


@dataclass
class EnvironmentDefinitionError(Exception):
    """A refused definition: ``code`` (closed set), ``field`` (where —
    ``packages[2]``, ``tools[0].argv_template[1]`` — or None) and the
    sentence for a human."""

    code: EnvironmentRefusalCode
    field: str | None
    message: str

    def __str__(self) -> str:
        return self.message


@dataclass(frozen=True)
class Placeholder:
    """A ``{name}`` inside an argv token."""

    name: str


def parse_argv_token(token: str) -> list[str | Placeholder]:
    """Split *token* into literal text and ``Placeholder``s.

    ``{{`` / ``}}`` are literal braces; ``{name}`` is a placeholder whose
    name matches a property-name pattern. Raises ``ValueError`` on any other
    brace (unbalanced, empty, or a non-name inside)."""
    parts: list[str | Placeholder] = []
    literal: list[str] = []
    i = 0
    while i < len(token):
        char = token[i]
        if char == "{" and token.startswith("{{", i):
            literal.append("{")
            i += 2
        elif char == "}" and token.startswith("}}", i):
            literal.append("}")
            i += 2
        elif char == "{":
            end = token.find("}", i + 1)
            name = token[i + 1 : end] if end != -1 else ""
            if end == -1 or not _PARAM_RE.fullmatch(name):
                raise ValueError(
                    f"{token!r} has a '{{' that does not open a {{parameter}} "
                    "placeholder (write '{{' for a literal brace)"
                )
            if literal:
                parts.append("".join(literal))
                literal = []
            parts.append(Placeholder(name))
            i = end + 1
        elif char == "}":
            raise ValueError(f"{token!r} has an unmatched '}}' (write '}}}}' for a literal brace)")
        else:
            literal.append(char)
            i += 1
    if literal:
        parts.append("".join(literal))
    return parts


def _check_range(
    value: int, low: int, high: int, code: EnvironmentRefusalCode, field: str, label: str
) -> None:
    if not low <= value <= high:
        raise EnvironmentDefinitionError(
            code, field, f"{label} must be between {low} and {high}, got {value}."
        )


def _validate_spec_list(
    kind: Literal["pip", "npm"],
    specs: list[str],
    *,
    enabled: bool,
    limit: int,
    check: Any,
    box: str,
) -> None:
    """A pip / npm list: a non-empty list needs its box on,
    at most *limit* entries, each a strict spec, none twice.
    The refusal names the offending entry (``pip_packages[2]``)."""
    field = f"{kind}_packages"
    if specs and not enabled:
        raise EnvironmentDefinitionError(
            "python_disabled_with_packages" if kind == "pip" else "node_disabled_with_packages",
            field,
            f"The {kind} package list must be empty while {box} is off: check {box} first.",
        )
    if len(specs) > limit:
        raise EnvironmentDefinitionError(
            "too_many_pip_packages" if kind == "pip" else "too_many_npm_packages",
            field,
            f"At most {limit} {kind} packages, got {len(specs)}.",
        )
    try:
        check(specs)
    except SpecError as exc:
        raise EnvironmentDefinitionError(
            f"{kind}_package_{exc.kind}",  # type: ignore[arg-type]
            f"{field}[{exc.index}]",
            str(exc),
        ) from exc


def _validate_files(files: list[dict[str, Any]]) -> None:
    """The pinned build-time files: at most ``ENVIRONMENT_MAX_FILES``, each entry
    well formed, no path twice or inside another's folder. The refusal names the entry and
    the field (``files[2].path``)."""
    try:
        check_files(files, max_files=ENVIRONMENT_MAX_FILES)
    except FileError as exc:
        field = f"files[{exc.index}].{exc.subfield}" if exc.subfield else "files"
        raise EnvironmentDefinitionError(exc.code, field, str(exc)) from exc  # type: ignore[arg-type]


def _validate_helper_files(helpers: list[dict[str, Any]]) -> None:
    """The helper files, by the one validator (``helper_files.check_helpers``): the refusal
    names the file and the rule (``helper_files[1]``)."""
    try:
        check_helpers(helpers)
    except HelperFileError as exc:
        raise EnvironmentDefinitionError(
            refusal_code(exc),  # type: ignore[arg-type]
            refusal_field(exc, helpers),
            str(exc),
        ) from exc


def validate_secret_workspace(
    *,
    exec_tool_enabled: bool,
    input_schemas: Iterable[dict[str, Any]],
    settings: Iterable[dict[str, Any]] | None = None,
) -> None:
    """A workspace that takes secrets (``takes_secrets``: a tool with a secret input or a secret
    setting) keeps the command tool off: no code written by the assistant may run where a secret
    is delivered."""
    if exec_tool_enabled and takes_secrets(input_schemas, settings):
        raise EnvironmentDefinitionError(
            "workspace_takes_secrets", "exec_tool_enabled", WORKSPACE_TAKES_SECRETS_EXEC_MESSAGE
        )


def validate_settings(
    *,
    display_name: str,
    base_image: str,
    packages: list[str],
    idle_timeout_seconds: int,
    max_lifetime_seconds: int,
    max_instances: int,
    helper_max_count: int = DEFAULT_ENVIRONMENT_HELPER_MAX_COUNT,
    helper_max_bytes: int = DEFAULT_ENVIRONMENT_HELPER_MAX_BYTES,
    python_enabled: bool = False,
    node_enabled: bool = False,
    pip_packages: list[str] | None = None,
    npm_packages: list[str] | None = None,
    files: list[dict[str, Any]] | None = None,
    helper_files: list[dict[str, Any]] | None = None,
    stream_max_fps: int = DEFAULT_STREAM_MAX_FPS,
    stream_max_frame_bytes: int = DEFAULT_STREAM_MAX_FRAME_BYTES,
) -> None:
    """The environment-level rules, on the EFFECTIVE values (after a patch)."""
    if not display_name.strip():
        raise EnvironmentDefinitionError(
            "display_name_blank", "display_name", "The display name must not be blank."
        )
    if not _IMAGE_RE.fullmatch(base_image):
        raise EnvironmentDefinitionError(
            "base_image_invalid",
            "base_image",
            f"{base_image!r} is not a container image reference (like 'debian:trixie-slim').",
        )
    if len(packages) > ENVIRONMENT_MAX_PACKAGES:
        raise EnvironmentDefinitionError(
            "too_many_packages",
            "packages",
            f"At most {ENVIRONMENT_MAX_PACKAGES} packages, got {len(packages)}.",
        )
    seen: set[str] = set()
    for index, package in enumerate(packages):
        field = f"packages[{index}]"
        if not isinstance(package, str) or not _PACKAGE_RE.fullmatch(package):
            raise EnvironmentDefinitionError(
                "package_name_invalid",
                field,
                f"{package!r} is not a Debian package name (lower-case letters, digits, "
                "'+', '-' and '.', at least two characters, starting with a letter or digit "
                "and never ending in '-').",
            )
        if package in seen:
            raise EnvironmentDefinitionError(
                "package_duplicate", field, f"The package {package!r} is listed twice."
            )
        seen.add(package)
    _validate_spec_list(
        "pip",
        pip_packages or [],
        enabled=python_enabled,
        limit=ENVIRONMENT_MAX_PIP_PACKAGES,
        check=check_pip_specs,
        box="Python",
    )
    _validate_spec_list(
        "npm",
        npm_packages or [],
        enabled=node_enabled,
        limit=ENVIRONMENT_MAX_NPM_PACKAGES,
        check=check_npm_specs,
        box="Node.js",
    )
    _validate_files(files or [])
    _validate_helper_files(helper_files or [])
    _check_range(
        idle_timeout_seconds,
        ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS,
        ENVIRONMENT_IDLE_TIMEOUT_MAX_SECONDS,
        "idle_timeout_out_of_range",
        "idle_timeout_seconds",
        "The idle timeout (seconds)",
    )
    _check_range(
        max_lifetime_seconds,
        ENVIRONMENT_MAX_LIFETIME_MIN_SECONDS,
        ENVIRONMENT_MAX_LIFETIME_MAX_SECONDS,
        "max_lifetime_out_of_range",
        "max_lifetime_seconds",
        "The maximum lifetime (seconds)",
    )
    if idle_timeout_seconds > max_lifetime_seconds:
        raise EnvironmentDefinitionError(
            "idle_timeout_exceeds_lifetime",
            "idle_timeout_seconds",
            f"The idle timeout ({idle_timeout_seconds}s) must not exceed the maximum "
            f"lifetime ({max_lifetime_seconds}s).",
        )
    _check_range(
        max_instances,
        ENVIRONMENT_MAX_INSTANCES_MIN,
        ENVIRONMENT_MAX_INSTANCES_MAX,
        "max_instances_out_of_range",
        "max_instances",
        "The instance ceiling",
    )
    _check_range(
        helper_max_count,
        ENVIRONMENT_HELPER_MAX_COUNT_MIN,
        ENVIRONMENT_HELPER_MAX_COUNT_MAX,
        "helper_max_count_out_of_range",
        "helper_max_count",
        "The helpers per user",
    )
    _check_range(
        helper_max_bytes,
        ENVIRONMENT_HELPER_MAX_BYTES_MIN,
        ENVIRONMENT_HELPER_MAX_BYTES_MAX,
        "helper_max_bytes_out_of_range",
        "helper_max_bytes",
        "The helper size (bytes)",
    )
    check_stream_limits(stream_max_fps, stream_max_frame_bytes, EnvironmentDefinitionError)


def check_stream_limits(max_fps: int, max_frame_bytes: int, error: type[Exception]) -> None:
    """The live view's rate and frame size are within CollHive's ceilings: one rule for an
    environment and a service (*error* is that layer's own refusal, taking ``(code, field,
    message)``)."""
    for value, low, high, field, label in (
        (max_fps, STREAM_MAX_FPS_MIN, STREAM_MAX_FPS_MAX, "stream_max_fps", "frames per second"),
        (
            max_frame_bytes,
            STREAM_MAX_FRAME_BYTES_MIN,
            STREAM_MAX_FRAME_BYTES_MAX,
            "stream_max_frame_bytes",
            "bytes per frame",
        ),
    ):
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise error(
                f"{field}_out_of_range",
                field,
                f"The live view's {label} must be a whole number from {low} to {high}.",
            )


def _is_number(value: Any) -> bool:
    # bool is an int subclass in Python, never a number in JSON.
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_of_type(value: Any, json_type: str) -> bool:
    if json_type == "string":
        return isinstance(value, str)
    if json_type == "boolean":
        return isinstance(value, bool)
    if json_type == "integer":
        # JSON Schema counts 1.0 as an integer.
        return _is_number(value) and float(value).is_integer()
    return _is_number(value)  # number


#: Which property types each type-specific keyword applies to.
_STRING_KEYWORDS = ("minLength", "maxLength", "pattern")
_NUMERIC_KEYWORDS = ("minimum", "maximum")


def _check_property_values(name: str, prop: dict[str, Any], prop_type: str, at: str) -> None:
    """The property's keywords are well-typed and fit its type: ``enum`` /
    ``default`` values of that type; ``description`` / ``title`` strings;
    ``minLength`` / ``maxLength`` non-negative integers and ``pattern`` a
    string, on a string only; ``minimum`` / ``maximum`` numbers, on an
    integer or number only. ``pattern`` is NOT compiled: JSON Schema
    patterns are ECMA-262, which Python's ``re`` neither accepts in full
    (``\\p{L}``, ``(?<y>…)``) nor limits itself to (``(?P<y>…)``, ``\\Z``);
    the runtime validates values against the schema."""

    def refuse(message: str) -> EnvironmentDefinitionError:
        return EnvironmentDefinitionError("input_schema_property_invalid", at, message)

    for value in prop.get("enum") or []:
        if not _is_of_type(value, prop_type):
            raise refuse(
                f"The parameter {name!r} has an 'enum' value {value!r} that is not a {prop_type}."
            )
    if "default" in prop and not _is_of_type(prop["default"], prop_type):
        raise refuse(
            f"The parameter {name!r} has a 'default' {prop['default']!r} that is not a {prop_type}."
        )
    for keyword in ("description", "title"):
        if keyword in prop and not isinstance(prop[keyword], str):
            raise refuse(f"The parameter {name!r} has a '{keyword}' that is not a string.")
    for keyword in _STRING_KEYWORDS:
        if keyword in prop and prop_type != "string":
            raise refuse(
                f"The parameter {name!r} is a {prop_type}: '{keyword}' applies to strings only."
            )
    for keyword in ("minLength", "maxLength"):
        if keyword in prop:
            value = prop[keyword]
            if not (_is_of_type(value, "integer") and value >= 0):
                raise refuse(
                    f"The parameter {name!r} has a '{keyword}' that is not a non-negative integer."
                )
    if "pattern" in prop and not isinstance(prop["pattern"], str):
        raise refuse(f"The parameter {name!r} has a 'pattern' that is not a string.")
    if ALLOW_LEADING_DASH_KEYWORD in prop:
        if prop_type != "string":
            raise refuse(
                f"The parameter {name!r} is a {prop_type}: "
                f"'{ALLOW_LEADING_DASH_KEYWORD}' applies to strings only."
            )
        if not isinstance(prop[ALLOW_LEADING_DASH_KEYWORD], bool):
            raise refuse(
                f"The parameter {name!r} has a '{ALLOW_LEADING_DASH_KEYWORD}' that is not "
                "true or false."
            )
    if ATTACHMENT_KEYWORD in prop:
        if prop_type != "string":
            raise refuse(
                f"The parameter {name!r} is a {prop_type}: "
                f"'{ATTACHMENT_KEYWORD}' applies to strings only."
            )
        if not isinstance(prop[ATTACHMENT_KEYWORD], bool):
            raise refuse(
                f"The parameter {name!r} has a '{ATTACHMENT_KEYWORD}' that is not true or false."
            )
    if SECRET_KEYWORD in prop:
        _check_secret_property(name, prop, prop_type, at)
    if prop_type == "string" and prop.get(ALLOW_LEADING_DASH_KEYWORD) is not True:
        # The renderer refuses such a value at call time: a default or an
        # allowed value it would always refuse is a definition error.
        values = [*(prop.get("enum") or []), *([prop["default"]] if "default" in prop else [])]
        dashed = [value for value in values if value.startswith("-")]
        if dashed:
            raise EnvironmentDefinitionError(
                "input_schema_value_leading_dash",
                at,
                f"The parameter {name!r} has a default or allowed value starting with '-' "
                f"({dashed[0]!r}); set '{ALLOW_LEADING_DASH_KEYWORD}': true on it to allow "
                "values starting with '-'.",
            )
    for keyword in _NUMERIC_KEYWORDS:
        if keyword in prop:
            if prop_type not in ("integer", "number"):
                raise refuse(
                    f"The parameter {name!r} is a {prop_type}: '{keyword}' applies to "
                    "integers and numbers only."
                )
            if not _is_number(prop[keyword]):
                raise refuse(f"The parameter {name!r} has a '{keyword}' that is not a number.")


def _check_secret_property(name: str, prop: dict[str, Any], prop_type: str, at: str) -> None:
    """A secret input: a string the employee types, never a literal the model could write, so it
    takes no default, no allowed values and no file token."""

    def refuse(message: str) -> EnvironmentDefinitionError:
        return EnvironmentDefinitionError("secret_input_invalid", at, message)

    if prop_type != "string":
        raise refuse(
            f"The parameter {name!r} is a {prop_type}: '{SECRET_KEYWORD}' applies to strings only."
        )
    if not isinstance(prop[SECRET_KEYWORD], bool):
        raise refuse(f"The parameter {name!r} has a '{SECRET_KEYWORD}' that is not true or false.")
    if prop[SECRET_KEYWORD]:
        for keyword in ("default", "enum", ATTACHMENT_KEYWORD):
            if keyword in prop:
                raise refuse(
                    f"The secret parameter {name!r} cannot have '{keyword}': its value is "
                    "only ever what the employee types."
                )
        for keyword in SECRET_FORBIDDEN_KEYWORDS:
            if keyword in prop:
                raise refuse(
                    f"The secret parameter {name!r} cannot have '{keyword}': a refusal of the "
                    "value would hint at it. The tool checks what it gets itself."
                )


def validate_input_schema(schema: Any, field: str) -> list[str]:
    """Check *schema* is a JSON-Schema object whose properties are simple
    types; return its property names."""

    def refuse(message: str, *, at: str = field) -> EnvironmentDefinitionError:
        return EnvironmentDefinitionError("input_schema_invalid", at, message)

    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise refuse('The input schema must be a JSON-Schema object ({"type": "object", ...}).')
    unknown = sorted(set(schema) - _SCHEMA_KEYS)
    if unknown:
        raise refuse(f"The input schema has unsupported keyword(s): {', '.join(unknown)}.")
    properties = schema.get("properties", {})
    if not isinstance(properties, dict):
        raise refuse("The input schema's 'properties' must be an object.")
    if not isinstance(schema.get("additionalProperties", False), bool):
        raise refuse("The input schema's 'additionalProperties' must be true or false.")
    for name, prop in properties.items():
        at = f"{field}.properties.{name}"
        if not _PARAM_RE.fullmatch(name):
            raise EnvironmentDefinitionError(
                "input_schema_property_invalid",
                at,
                f"{name!r} is not a valid parameter name (letters, digits and '_', "
                "starting with a letter or '_').",
            )
        prop_type = prop.get("type") if isinstance(prop, dict) else None
        if not isinstance(prop_type, str) or prop_type not in SIMPLE_PARAM_TYPES:
            raise EnvironmentDefinitionError(
                "input_schema_property_invalid",
                at,
                f"The parameter {name!r} must have a simple type: "
                f"{', '.join(sorted(SIMPLE_PARAM_TYPES))}.",
            )
        unsupported = sorted(set(prop) - _PROPERTY_KEYS)
        if unsupported:
            raise EnvironmentDefinitionError(
                "input_schema_property_invalid",
                at,
                f"The parameter {name!r} has unsupported keyword(s): {', '.join(unsupported)}.",
            )
        enum = prop.get("enum")
        if enum is not None and (
            not isinstance(enum, list) or not enum or any(isinstance(v, (dict, list)) for v in enum)
        ):
            raise EnvironmentDefinitionError(
                "input_schema_property_invalid",
                at,
                f"The parameter {name!r} has an 'enum' that is not a non-empty list of values.",
            )
        _check_property_values(name, prop, prop_type, at)
    required = schema.get("required", [])
    if not isinstance(required, list) or any(r not in properties for r in required):
        raise refuse("The input schema's 'required' must list only its own properties.")
    secrets = secret_inputs(schema)
    if len(secrets) > ENVIRONMENT_TOOL_SECRET_INPUTS_MAX:
        raise EnvironmentDefinitionError(
            "too_many_secret_inputs",
            field,
            f"A tool declares at most {ENVIRONMENT_TOOL_SECRET_INPUTS_MAX} secret inputs, "
            f"got {len(secrets)}.",
        )
    return list(properties)


def is_argv_group(item: Any) -> bool:
    """Whether a template item is a group (a dict); its shape is checked by
    ``validate_argv_template``."""
    return isinstance(item, dict)


def is_well_formed_argv_group(item: Any) -> bool:
    """Whether *item* is exactly ``{"when": str, "tokens": [str, ...]}``
    with at least one token. The one shape check, shared by save-time
    validation and the renderer (the DB CHECK does not look inside a
    group, so a stored row is re-checked, never trusted)."""
    return (
        isinstance(item, dict)
        and set(item) == ARGV_GROUP_KEYS
        and isinstance(item["when"], str)
        and isinstance(item["tokens"], list)
        and bool(item["tokens"])
        and all(isinstance(token, str) for token in item["tokens"])
    )


def argv_token_count(template: list[Any]) -> int:
    """The tokens a template holds, counting every group's tokens — what
    ``ENVIRONMENT_ARGV_MAX_TOKENS`` bounds."""
    return sum(len(item.get("tokens") or []) if is_argv_group(item) else 1 for item in template)


def argv_program(template: list[Any]) -> str:
    """The program a (valid) template runs: its first item, always a
    literal token. Raises ``ValueError`` on a template that breaks that
    rule (a stored row is re-checked here, never trusted blindly)."""
    if not template or not isinstance(template[0], str):
        raise ValueError("the argv template's first item is not a literal program token")
    return template[0]


def _properties_of(input_schema: Any) -> tuple[dict[str, Any], set[str]]:
    """The (validated) schema's properties and required names."""
    schema = input_schema if isinstance(input_schema, dict) else {}
    properties = schema.get("properties") or {}
    required = schema.get("required") or []
    return properties, set(required)


def _check_group_shape(item: dict[str, Any], at: str) -> None:
    def refuse(message: str) -> EnvironmentDefinitionError:
        return EnvironmentDefinitionError("argv_group_invalid", at, message)

    shape = (
        'A group is {"when": "<parameter>", "tokens": ["<token>", ...]} '
        "with one or more tokens; groups do not nest."
    )
    if not is_well_formed_argv_group(item):
        raise refuse(shape)


def _token_placeholders(token: str, at: str) -> list[str]:
    """The placeholder names in one token, refusing a NUL or a bad brace."""
    if "\x00" in token:
        raise EnvironmentDefinitionError(
            "argv_template_invalid", at, "An argv token cannot contain a NUL byte."
        )
    try:
        parts = parse_argv_token(token)
    except ValueError as exc:
        raise EnvironmentDefinitionError("argv_template_invalid", at, str(exc)) from exc
    return [p.name for p in parts if isinstance(p, Placeholder)]


def validate_argv_template(template: Any, input_schema: Any, field: str) -> None:
    """Check *template* against the argv rules in the module docstring.
    *input_schema* has already passed ``validate_input_schema``."""
    properties, required = _properties_of(input_schema)
    params = list(properties)
    if (
        not isinstance(template, list)
        or not template
        or not all(isinstance(item, (str, dict)) for item in template)
    ):
        raise EnvironmentDefinitionError(
            "argv_template_invalid",
            field,
            "The argv template must be a non-empty list of tokens (strings) and groups.",
        )
    for index, item in enumerate(template):
        if is_argv_group(item):
            _check_group_shape(item, f"{field}[{index}]")
    count = argv_token_count(template)
    if count > ENVIRONMENT_ARGV_MAX_TOKENS:
        raise EnvironmentDefinitionError(
            "argv_template_invalid",
            field,
            f"At most {ENVIRONMENT_ARGV_MAX_TOKENS} argv tokens (counting the tokens "
            f"inside groups), got {count}.",
        )

    def is_boolean(name: str) -> bool:
        return properties[name].get("type") == "boolean"

    secrets = set(secret_inputs(input_schema))
    # A secret never goes into argv, where every process in the sandbox could read it: it
    # reaches the tool on its stdin, so it is the one parameter no token uses.
    used: set[str] = set(secrets)

    def check_token(token: str, at: str) -> None:
        for name in _token_placeholders(token, at):
            if name in secrets:
                raise EnvironmentDefinitionError(
                    "secret_input_in_argv",
                    at,
                    f"The parameter {name!r} is a secret: the tool reads it on stdin, "
                    "never as an argv {placeholder}.",
                )
            if name not in properties:
                raise EnvironmentDefinitionError(
                    "argv_placeholder_unknown",
                    at,
                    f"The placeholder {{{name}}} names no parameter of the input schema"
                    + (f" (parameters: {', '.join(params)})." if params else " (it has none)."),
                )
            if is_boolean(name):
                raise EnvironmentDefinitionError(
                    "argv_boolean_placeholder",
                    at,
                    f"The parameter {name!r} is a boolean: use it as a group's condition "
                    "(include these tokens only when it is true), never as a {placeholder}.",
                )
            used.add(name)

    for index, item in enumerate(template):
        at = f"{field}[{index}]"
        if index == 0:
            program = item if isinstance(item, str) else None
            if (
                program is None
                or not program
                or program.startswith("-")
                or _token_placeholders(program, at)
            ):
                raise EnvironmentDefinitionError(
                    "argv_program_templated",
                    at,
                    "The first argv item is the program to run: it must be a fixed, "
                    "non-empty name that does not start with '-', never a {parameter} "
                    "or a group.",
                )
            continue
        if isinstance(item, str):
            check_token(item, at)
            continue
        when = item["when"]
        if when in secrets:
            raise EnvironmentDefinitionError(
                "secret_input_in_argv",
                f"{at}.when",
                f"The parameter {when!r} is a secret: the tool reads it on stdin, "
                "never used in argv, a group's condition included.",
            )
        if when not in properties:
            raise EnvironmentDefinitionError(
                "argv_group_condition_unknown",
                f"{at}.when",
                f"The group's condition {when!r} names no parameter of the input schema"
                + (f" (parameters: {', '.join(params)})." if params else " (it has none)."),
            )
        if when in required and not is_boolean(when):
            raise EnvironmentDefinitionError(
                "argv_group_condition_required",
                f"{at}.when",
                f"The parameter {when!r} is required, so a group on it would always be "
                "included: make it optional, or put its tokens outside the group.",
            )
        used.add(when)
        for k, token in enumerate(item["tokens"]):
            check_token(token, f"{at}.tokens[{k}]")
    unused = [p for p in params if p not in used]
    if unused:
        raise EnvironmentDefinitionError(
            "argv_parameter_unused",
            field,
            f"The parameter(s) {', '.join(unused)} appear in no argv token or group "
            "condition; use each as a {placeholder} or a group's condition, or remove "
            "it from the input schema.",
        )


@dataclass(frozen=True)
class ToolDefinition:
    """One declared tool as the service hands it to ``validate_tools``."""

    name: str
    description: str
    input_schema: Any
    argv_template: Any
    timeout_seconds: int
    read_only: bool
    destructive: bool


def validate_tools(tools: list[ToolDefinition]) -> None:
    """The declared-tool rules, for the whole list (names unique across it)."""
    if len(tools) > ENVIRONMENT_MAX_TOOLS:
        raise EnvironmentDefinitionError(
            "too_many_tools",
            "tools",
            f"At most {ENVIRONMENT_MAX_TOOLS} tools, got {len(tools)}.",
        )
    seen: set[str] = set()
    for index, tool in enumerate(tools):
        at = f"tools[{index}]"
        if tool.name in RESERVED_TOOL_NAMES:
            raise EnvironmentDefinitionError(
                "tool_name_reserved",
                f"{at}.name",
                f"{tool.name!r} is a built-in tool of every environment "
                f"({', '.join(sorted(RESERVED_TOOL_NAMES))}); choose another name.",
            )
        if not _TOOL_NAME_RE.fullmatch(tool.name):
            raise EnvironmentDefinitionError(
                "tool_name_invalid",
                f"{at}.name",
                f"{tool.name!r} is not a valid tool name (lower-case letters, digits and "
                "'_', starting with a letter, at most 64 characters).",
            )
        if tool.name in seen:
            raise EnvironmentDefinitionError(
                "tool_name_duplicate", f"{at}.name", f"Two tools are named {tool.name!r}."
            )
        seen.add(tool.name)
        validate_input_schema(tool.input_schema, f"{at}.input_schema")
        validate_argv_template(tool.argv_template, tool.input_schema, f"{at}.argv_template")
        _check_range(
            tool.timeout_seconds,
            ENVIRONMENT_TOOL_TIMEOUT_MIN_SECONDS,
            ENVIRONMENT_TOOL_TIMEOUT_MAX_SECONDS,
            "tool_timeout_out_of_range",
            f"{at}.timeout_seconds",
            f"The timeout of {tool.name!r} (seconds)",
        )
        if tool.read_only and tool.destructive:
            raise EnvironmentDefinitionError(
                "tool_hints_conflict",
                f"{at}.read_only",
                f"{tool.name!r} cannot be both read-only and destructive.",
            )
