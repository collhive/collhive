"""Operation schema definitions and capability manifest synthesis."""

from typing import Any, Literal

from pydantic import BaseModel, field_validator, model_validator

_SHELL_METACHARS = set(";|&$`><\n\r")
_TIMEOUT_MIN = 1
_TIMEOUT_MAX = 300
_TIMEOUT_DEFAULT = 30


class OperationParameter(BaseModel):
    name: str
    param_in: Literal["path", "query", "header", "body"] = "query"
    type: Literal["string", "integer", "number", "boolean", "object", "array"] = "string"
    description: str = ""
    required: bool = False
    # CLI-specific: how this parameter maps to argv tokens.
    # flag: prepended as a separate token before the value (e.g., "--query").
    # argv_when_true / argv_when_false: for boolean params only.
    flag: str | None = None
    argv_when_true: list[str] | None = None
    argv_when_false: list[str] | None = None


class HttpOperation(BaseModel):
    name: str
    description: str = ""
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "GET"
    path: str
    parameters: list[OperationParameter] = []
    response_shape: dict[str, Any] | None = None


class CliOperation(BaseModel):
    name: str
    description: str = ""
    # Subcommand as an argv token list (e.g., ["drive", "list"]).
    # A bare string is accepted for backwards-compat and split on whitespace.
    subcommand: list[str] = []
    args_template: str = ""
    parameters: list[OperationParameter] = []
    response_shape: dict[str, Any] | None = None
    timeout_s: int = _TIMEOUT_DEFAULT

    @field_validator("subcommand", mode="before")
    @classmethod
    def normalise_subcommand(cls, v: Any) -> list[str]:
        if isinstance(v, str):
            return v.split() if v.strip() else []
        return list(v)

    @model_validator(mode="after")
    def validate_subcommand_tokens(self) -> "CliOperation":
        for token in self.subcommand:
            if any(c in token for c in _SHELL_METACHARS):
                raise ValueError(f"Subcommand token {token!r} contains shell metacharacters.")
        return self

    @field_validator("timeout_s")
    @classmethod
    def timeout_in_range(cls, v: int) -> int:
        if not (_TIMEOUT_MIN <= v <= _TIMEOUT_MAX):
            raise ValueError(
                f"timeout_s must be between {_TIMEOUT_MIN} and {_TIMEOUT_MAX}, got {v}"
            )
        return v


def _params_to_json_schema(params: list[dict]) -> dict:
    """Convert an operation's parameter list to a JSON Schema object."""
    properties: dict[str, Any] = {}
    required: list[str] = []

    for p in params:
        type_map = {
            "string": {"type": "string"},
            "integer": {"type": "integer"},
            "number": {"type": "number"},
            "boolean": {"type": "boolean"},
            "object": {"type": "object"},
            "array": {"type": "array", "items": {}},
        }
        prop: dict[str, Any] = dict(type_map.get(p.get("type", "string"), {"type": "string"}))
        if p.get("description"):
            prop["description"] = p["description"]
        properties[p["name"]] = prop
        if p.get("required"):
            required.append(p["name"])

    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def operations_to_capability_manifest(operations: list[dict]) -> dict:
    """Convert a wrapper's operations list to an MCP tools/list capability manifest.

    Operations with enabled=False are excluded from the manifest.
    """
    return {
        "tools": [
            {
                "name": op["name"],
                "description": op.get("description", ""),
                "inputSchema": _params_to_json_schema(op.get("parameters", [])),
            }
            for op in operations
            if op.get("enabled", True)
        ]
    }
