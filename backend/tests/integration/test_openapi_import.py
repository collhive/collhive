"""Tests for the OpenAPI 3.x import/diff module.

Target: backend/api_wrappers/openapi.py — pure parsing/extraction logic, no
network and no LLM involved for the byte/JSON/YAML paths (the one exception,
`import_openapi_spec` given a URL string, does make an HTTP GET — that single
branch is covered with a MOCKED httpx transport, same patch-where-imported
technique as test_http_wrapper_dispatch.py, to keep the whole file network-free).

No database needed — this module touches no DB/ORM at all.
"""

import json
import types

import httpx
import pytest

import backend.api_wrappers.openapi as openapi_mod
from backend.api_wrappers.openapi import (
    _build_operation,
    _op_signature,
    _parse_raw,
    _validate_version,
    diff_operations,
    import_openapi_spec,
)

# ---------------------------------------------------------------------------
# A small, valid OpenAPI 3.x spec exercising path/query/header/body params,
# a path with no operationId (name-fallback path), and both "example" and
# "schema"-only response shapes.
# ---------------------------------------------------------------------------

SAMPLE_SPEC: dict = {
    "openapi": "3.0.3",
    "info": {"title": "Test API", "version": "1.0"},
    "servers": [{"url": "https://api.example.com/v1"}],
    "paths": {
        "/items": {
            "get": {
                "operationId": "list-items",
                "summary": "List items",
                "parameters": [
                    {
                        "name": "limit",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "integer"},
                    },
                ],
                "responses": {
                    "200": {
                        "content": {
                            "application/json": {"example": {"items": []}},
                        }
                    }
                },
            },
            "post": {
                "operationId": "create-item",
                "summary": "Create an item",
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string", "description": "item name"},
                                    "qty": {"type": "integer"},
                                },
                                "required": ["name"],
                            }
                        }
                    }
                },
                "responses": {
                    "201": {
                        "content": {
                            "application/json": {"schema": {"type": "object"}},
                        }
                    }
                },
            },
        },
        "/items/{itemId}": {
            "get": {
                # No operationId — exercises the name-fallback path.
                "summary": "Get one item",
                "parameters": [
                    {
                        "name": "itemId",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                    },
                    {
                        "name": "X-Trace-Id",
                        "in": "header",
                        "schema": {"type": "string"},
                    },
                ],
                "responses": {"200": {}},
            }
        },
    },
}


def _sample_bytes() -> bytes:
    return json.dumps(SAMPLE_SPEC).encode("utf-8")


# ---------------------------------------------------------------------------
# import_openapi_spec — bytes/JSON source
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestImportOpenapiSpecFromBytes:
    async def test_base_url_extracted(self):
        result = await import_openapi_spec(_sample_bytes())
        assert result["base_url"] == "https://api.example.com/v1"

    async def test_all_operations_extracted(self):
        result = await import_openapi_spec(_sample_bytes())
        names = {op["name"] for op in result["operations"]}
        assert names == {"list-items", "create-item", "get-items-itemid"}

    async def test_get_operation_method_and_path_and_query_param(self):
        result = await import_openapi_spec(_sample_bytes())
        op = next(o for o in result["operations"] if o["name"] == "list-items")
        assert op["method"] == "GET"
        assert op["path"] == "/items"
        assert op["parameters"] == [
            {
                "name": "limit",
                "param_in": "query",
                "type": "integer",
                "description": "",
                "required": False,
            }
        ]
        assert op["response_shape"] == {"items": []}

    async def test_post_operation_body_params_from_request_body(self):
        result = await import_openapi_spec(_sample_bytes())
        op = next(o for o in result["operations"] if o["name"] == "create-item")
        assert op["method"] == "POST"
        assert op["path"] == "/items"
        by_name = {p["name"]: p for p in op["parameters"]}
        assert by_name["name"] == {
            "name": "name",
            "param_in": "body",
            "type": "string",
            "description": "item name",
            "required": True,
        }
        assert by_name["qty"]["required"] is False
        assert by_name["qty"]["param_in"] == "body"

    async def test_path_param_defaults_required_true(self):
        result = await import_openapi_spec(_sample_bytes())
        op = next(o for o in result["operations"] if o["name"] == "get-items-itemid")
        assert op["path"] == "/items/{itemId}"
        path_param = next(p for p in op["parameters"] if p["param_in"] == "path")
        assert path_param["name"] == "itemId"
        assert path_param["required"] is True

    async def test_header_param_extracted(self):
        result = await import_openapi_spec(_sample_bytes())
        op = next(o for o in result["operations"] if o["name"] == "get-items-itemid")
        header_param = next(p for p in op["parameters"] if p["param_in"] == "header")
        assert header_param["name"] == "X-Trace-Id"

    async def test_response_shape_falls_back_to_schema_when_no_example(self):
        result = await import_openapi_spec(_sample_bytes())
        op = next(o for o in result["operations"] if o["name"] == "create-item")
        assert op["response_shape"] == {"type": "object"}

    async def test_operation_missing_response_shape_is_none(self):
        result = await import_openapi_spec(_sample_bytes())
        op = next(o for o in result["operations"] if o["name"] == "get-items-itemid")
        assert op["response_shape"] is None

    async def test_all_operations_enabled_by_default(self):
        result = await import_openapi_spec(_sample_bytes())
        assert all(op["enabled"] is True for op in result["operations"])


@pytest.mark.asyncio
class TestImportOpenapiSpecYaml:
    async def test_yaml_source_parsed(self):
        yaml_src = b"""
openapi: "3.0.0"
info:
  title: YAML API
  version: "1.0"
servers:
  - url: https://yaml.example.com
paths:
  /ping:
    get:
      operationId: ping
      responses:
        "200":
          content:
            application/json:
              example: {"pong": true}
"""
        result = await import_openapi_spec(yaml_src)
        assert result["base_url"] == "https://yaml.example.com"
        assert len(result["operations"]) == 1
        op = result["operations"][0]
        assert op["name"] == "ping"
        assert op["method"] == "GET"
        assert op["response_shape"] == {"pong": True}


@pytest.mark.asyncio
class TestImportOpenapiSpecMalformed:
    async def test_invalid_json_raises_value_error_not_crash(self):
        with pytest.raises(ValueError, match="Invalid JSON"):
            await import_openapi_spec(b'{"openapi": "3.0.0", invalid}')

    async def test_invalid_yaml_raises_value_error_not_crash(self):
        with pytest.raises(ValueError, match="Invalid YAML"):
            await import_openapi_spec(b"paths:\n  - : : bad-yaml: [")

    async def test_non_mapping_spec_raises_value_error(self):
        with pytest.raises(ValueError, match="did not parse to a mapping"):
            await import_openapi_spec(b'["not", "a", "mapping"]')

    async def test_missing_openapi_version_raises(self):
        with pytest.raises(ValueError, match="Only OpenAPI 3.x"):
            await import_openapi_spec(json.dumps({"paths": {}}).encode())

    async def test_swagger_2_spec_raises_with_conversion_hint(self):
        with pytest.raises(ValueError, match="Swagger 2.0 detected"):
            await import_openapi_spec(json.dumps({"swagger": "2.0", "paths": {}}).encode())

    async def test_non_http_source_url_rejected(self):
        with pytest.raises(ValueError, match="must start with http"):
            await import_openapi_spec("ftp://not-allowed.example.com/spec.json")


@pytest.mark.asyncio
class TestImportOpenapiSpecFromUrl:
    """The one branch that touches the network — driven against a MOCKED
    httpx transport (patch-where-imported: openapi.py does `import httpx`,
    so the module-level name is swapped, leaving the real httpx untouched)."""

    async def test_url_source_fetched_and_parsed(self, monkeypatch):
        requested_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested_urls.append(str(request.url))
            return httpx.Response(200, json=SAMPLE_SPEC)

        real_async_client = httpx.AsyncClient

        def _factory(*args, **kwargs):
            kwargs.pop("timeout", None)
            return real_async_client(transport=httpx.MockTransport(handler))

        monkeypatch.setattr(openapi_mod, "httpx", types.SimpleNamespace(AsyncClient=_factory))

        result = await import_openapi_spec("https://spec.example.com/openapi.json")

        assert requested_urls == ["https://spec.example.com/openapi.json"]
        assert result["base_url"] == "https://api.example.com/v1"
        assert len(result["operations"]) == 3

    async def test_url_fetch_non_2xx_raises(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="server error")

        real_async_client = httpx.AsyncClient

        def _factory(*args, **kwargs):
            kwargs.pop("timeout", None)
            return real_async_client(transport=httpx.MockTransport(handler))

        monkeypatch.setattr(openapi_mod, "httpx", types.SimpleNamespace(AsyncClient=_factory))

        with pytest.raises(httpx.HTTPStatusError):
            await import_openapi_spec("https://spec.example.com/openapi.json")


# ---------------------------------------------------------------------------
# _validate_version — pure function
# ---------------------------------------------------------------------------


class TestValidateVersion:
    def test_missing_version_raises(self):
        with pytest.raises(ValueError, match="Only OpenAPI 3.x"):
            _validate_version({})

    def test_openapi_2_raises(self):
        with pytest.raises(ValueError, match="Only OpenAPI 3.x"):
            _validate_version({"openapi": "2.0"})

    def test_swagger_key_adds_hint(self):
        with pytest.raises(ValueError, match="Swagger 2.0 detected"):
            _validate_version({"swagger": "2.0"})

    def test_openapi_3_0_accepted(self):
        _validate_version({"openapi": "3.0.3"})  # must not raise

    def test_openapi_3_1_accepted(self):
        _validate_version({"openapi": "3.1.0"})  # must not raise

    def test_non_string_version_raises(self):
        with pytest.raises(ValueError, match="Only OpenAPI 3.x"):
            _validate_version({"openapi": 3.0})


# ---------------------------------------------------------------------------
# _parse_raw — pure function
# ---------------------------------------------------------------------------


class TestParseRaw:
    def test_json_dict_parsed(self):
        assert _parse_raw(b'{"a": 1}') == {"a": 1}

    def test_yaml_dict_parsed(self):
        assert _parse_raw(b"a: 1\nb: 2\n") == {"a": 1, "b": 2}

    def test_invalid_json_raises_value_error(self):
        with pytest.raises(ValueError, match="Invalid JSON"):
            _parse_raw(b'{"a": bad}')

    def test_non_mapping_raises_value_error(self):
        with pytest.raises(ValueError, match="did not parse to a mapping"):
            _parse_raw(b"[1, 2, 3]")


# ---------------------------------------------------------------------------
# diff_operations + _op_signature — the refresh-spec diff
# ---------------------------------------------------------------------------


def _op(
    name: str,
    *,
    method: str = "GET",
    path: str = "/x",
    params: list[dict] | None = None,
    **extra,
) -> dict:
    return {
        "name": name,
        "description": extra.pop("description", ""),
        "method": method,
        "path": path,
        "parameters": params or [],
        "response_shape": extra.pop("response_shape", None),
        "enabled": True,
    }


class TestOpSignature:
    def test_signature_ignores_description_and_response_shape(self):
        a = _op("x", description="old desc", response_shape={"a": 1})
        b = _op("x", description="new desc", response_shape={"b": 2})
        assert _op_signature(a) == _op_signature(b)

    def test_signature_changes_with_method(self):
        a = _op("x", method="GET")
        b = _op("x", method="POST")
        assert _op_signature(a) != _op_signature(b)

    def test_signature_changes_with_path(self):
        a = _op("x", path="/a")
        b = _op("x", path="/b")
        assert _op_signature(a) != _op_signature(b)

    def test_signature_changes_with_params(self):
        a = _op(
            "x", params=[{"name": "q", "param_in": "query", "type": "string", "required": False}]
        )
        b = _op(
            "x", params=[{"name": "q", "param_in": "query", "type": "string", "required": True}]
        )
        assert _op_signature(a) != _op_signature(b)

    def test_signature_stable_regardless_of_param_order(self):
        a = _op(
            "x",
            params=[
                {"name": "b", "param_in": "query", "type": "string", "required": False},
                {"name": "a", "param_in": "query", "type": "string", "required": False},
            ],
        )
        b = _op(
            "x",
            params=[
                {"name": "a", "param_in": "query", "type": "string", "required": False},
                {"name": "b", "param_in": "query", "type": "string", "required": False},
            ],
        )
        assert _op_signature(a) == _op_signature(b)


class TestDiffOperations:
    def test_added_operation_detected(self):
        old = [_op("keep")]
        new = [_op("keep"), _op("new-one")]
        diff = diff_operations(old, new)
        assert {o["name"] for o in diff["added"]} == {"new-one"}
        assert diff["removed"] == []
        assert diff["changed"] == []

    def test_removed_operation_detected(self):
        old = [_op("keep"), _op("gone")]
        new = [_op("keep")]
        diff = diff_operations(old, new)
        assert {o["name"] for o in diff["removed"]} == {"gone"}
        assert diff["added"] == []
        assert diff["changed"] == []

    def test_changed_operation_detected(self):
        old = [_op("same", method="GET")]
        new = [_op("same", method="POST")]
        diff = diff_operations(old, new)
        assert diff["added"] == []
        assert diff["removed"] == []
        assert len(diff["changed"]) == 1
        assert diff["changed"][0]["name"] == "same"
        assert diff["changed"][0]["old"]["method"] == "GET"
        assert diff["changed"][0]["new"]["method"] == "POST"

    def test_unchanged_operation_not_reported(self):
        old = [_op("stable")]
        new = [_op("stable")]
        diff = diff_operations(old, new)
        assert diff == {"added": [], "removed": [], "changed": []}

    def test_description_only_change_not_reported_as_changed(self):
        """_op_signature deliberately ignores description — a docs-only edit
        upstream should not show up as a breaking change in the diff."""
        old = [_op("x", description="old")]
        new = [_op("x", description="brand new description")]
        diff = diff_operations(old, new)
        assert diff["changed"] == []

    def test_mixed_added_removed_changed(self):
        old = [_op("a"), _op("b", method="GET"), _op("c")]
        new = [_op("b", method="POST"), _op("c"), _op("d")]
        diff = diff_operations(old, new)
        assert {o["name"] for o in diff["added"]} == {"d"}
        assert {o["name"] for o in diff["removed"]} == {"a"}
        assert {c["name"] for c in diff["changed"]} == {"b"}


# ---------------------------------------------------------------------------
# _build_operation — name fallback + defaults
# ---------------------------------------------------------------------------


class TestBuildOperation:
    def test_operation_id_used_as_name_when_present(self):
        op = _build_operation("GET", "/items", {"operationId": "list-items"})
        assert op["name"] == "list-items"

    def test_name_falls_back_to_method_and_slugified_path(self):
        op = _build_operation("GET", "/items/{itemId}/sub-path", {})
        assert op["name"] == "get-items-itemid-sub-path"

    def test_root_path_slug_is_root(self):
        op = _build_operation("GET", "/", {})
        assert op["name"] == "get-root"

    def test_description_falls_back_to_no_description_placeholder(self):
        op = _build_operation("GET", "/x", {})
        assert op["description"] == "(no description)"

    def test_summary_preferred_over_description(self):
        op = _build_operation(
            "GET", "/x", {"summary": "the summary", "description": "the description"}
        )
        assert op["description"] == "the summary"
