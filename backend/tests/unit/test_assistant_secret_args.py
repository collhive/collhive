"""Every Admin Assistant tool field that takes a secret value declares it.

A field in ``AdminTool.secret_args`` is kept out of the trace (only its length), the confirm frame
and the card, and its value is scrubbed from the turn's debug payloads, the answer and the stored
prompt once the turn is over. A secret-shaped field a tool forgot to declare would leak into all
of them, so this walks every registered tool's input schema."""

from __future__ import annotations

import re

import backend.admin_agent.tools as admin_tools  # noqa: F401  (registers every tool)
from backend.admin_agent.tools.registry import get_admin_tool, list_admin_tools

SECRET_SHAPED = re.compile(
    r"secret|password|passphrase|api_?key|private_?key|signing_?key|client_secret|"
    r"credential$|(^|_)token$|^value$",
    re.I,
)

#: The tools that take a secret value, and the field.
DECLARED = {
    "set_service_secret": ("value",),
    "set_definition_secret": ("value",),
    "set_definition_source_token": ("token",),
    "create_definition_source": ("token",),
    "update_definition_source": ("token",),
    "set_sandbox_runner_token": ("token",),
    "create_sandbox_runner": ("token",),
    "update_sandbox_runner": ("token",),
    "create_service": ("oauth_client_secret",),
    "update_service": ("oauth_client_secret",),
    "set_my_service_credential": ("credential",),
    # Existing tools outside the Services pages that took a secret from the chat undeclared
    # (found by the walk below): their values were in the trace.
    "create_mcp_server": ("oauth_client_secret",),
    "update_mcp_server": ("static_api_key", "oauth_client_secret"),
}


def _only_null(schema: dict) -> bool:
    """A field typed ``null`` only, or a switch (true / false, maybe or not): the Assistant
    cannot send a secret value through it."""
    types = [schema.get("type"), *(m.get("type") for m in schema.get("anyOf", []))]
    return all(t in ("null", "boolean", None) for t in types) and any(types)


def test_the_tools_that_take_a_secret_value_declare_exactly_it():
    for name, fields in DECLARED.items():
        tool = get_admin_tool(name)
        assert tool is not None and tool.secret_args == fields, name
    for tool in list_admin_tools():
        if tool.name not in DECLARED:
            assert tool.secret_args == (), f"{tool.name} declares a secret it has no field for"


def _fields(schema: dict, defs: dict, path: str = ""):
    """Every (dotted path, field name, schema) of an input schema, nested models included."""
    for name, sub in schema.get("properties", {}).items():
        yield f"{path}{name}", name, sub
        stack = [sub]
        while stack:
            node = stack.pop()
            if "$ref" in node:
                node = defs.get(node["$ref"].split("/")[-1], {})
            stack.extend(node.get("anyOf", []) + node.get("allOf", []))
            if "items" in node:
                stack.append(node["items"])
            # dict[str, Model]: the values' schema is `additionalProperties`.
            if isinstance(node.get("additionalProperties"), dict):
                stack.append(node["additionalProperties"])
            if "properties" in node:
                yield from _fields(node, defs, f"{path}{name}.")


def test_no_secret_shaped_field_goes_undeclared():
    """``secret_args`` names TOP-LEVEL fields only. A secret-shaped field anywhere else (inside a
    nested model) is not redacted: move it to a top-level field and declare it."""
    undeclared, nested = [], []
    for tool in list_admin_tools():
        schema = tool.input_model.model_json_schema()
        for dotted, name, sub in _fields(schema, schema.get("$defs", {})):
            if not SECRET_SHAPED.search(name):
                continue
            if "." in dotted:
                nested.append(f"{tool.name}.{dotted}")
            elif name not in tool.secret_args and not _only_null(sub):
                undeclared.append(f"{tool.name}.{name}")
    assert not undeclared, (
        "these fields look like secret values but are not in secret_args (and are not typed "
        f"null only): {undeclared}"
    )
    assert not nested, (
        "secret_args supports top-level field names only; these nested fields look like secret "
        f"values and would reach the trace, the card and the debug payloads: {nested}"
    )


def test_a_declared_field_is_a_real_field_of_its_tool():
    for tool in list_admin_tools():
        properties = tool.input_model.model_json_schema().get("properties", {})
        for field in tool.secret_args:
            assert field in properties, f"{tool.name}: secret_args names a field it lacks"


def test_the_walk_finds_a_secret_field_inside_a_nested_model():
    from pydantic import BaseModel

    class Inner(BaseModel):
        client_secret: str

    class Outer(BaseModel):
        name: str
        auth: Inner | None = None
        many: list[Inner] = []
        by_name: dict[str, Inner] = {}

    schema = Outer.model_json_schema()
    found = sorted(d for d, n, _ in _fields(schema, schema["$defs"]) if SECRET_SHAPED.search(n))
    assert found == ["auth.client_secret", "by_name.client_secret", "many.client_secret"]
