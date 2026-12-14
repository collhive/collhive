"""OpenAPI 3.x spec parser and operation extractor.

Accepts a URL (str) or raw bytes (file content); auto-detects JSON vs YAML.
Extracts operations, parameters, and response shapes from paths.
No deep $ref resolution in v1 — complex nested refs yield partial parameter lists.
"""

import json
import re
from typing import Any

import httpx
import yaml


async def import_openapi_spec(source: str | bytes) -> dict:
    """Parse an OpenAPI 3.x spec and return wrapper-ready config + operations.

    Args:
        source: Either a URL string (fetched over HTTP) or raw bytes (file content).

    Returns:
        {"base_url": str, "operations": list[dict]}

    Raises:
        ValueError: spec is not OpenAPI 3.x, can't be parsed, or URL is unsafe.
        httpx.HTTPStatusError: URL fetch returned a non-2xx status.
    """
    if isinstance(source, str):
        if not source.startswith(("http://", "https://")):
            raise ValueError("spec_url must start with http:// or https://")
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(source)
            resp.raise_for_status()
        raw = resp.content
    else:
        raw = source

    spec = _parse_raw(raw)
    _validate_version(spec)

    base_url = ((spec.get("servers") or [{}])[0].get("url") or "/").rstrip("/")
    operations: list[dict[str, Any]] = []

    for path, path_item in (spec.get("paths") or {}).items():
        if not isinstance(path_item, dict):
            continue
        for method in ("get", "post", "put", "patch", "delete"):
            op_spec = path_item.get(method)
            if not op_spec or not isinstance(op_spec, dict):
                continue
            operations.append(_build_operation(method.upper(), path, op_spec))

    return {"base_url": base_url, "operations": operations}


def diff_operations(old_ops: list[dict], new_ops: list[dict]) -> dict:
    """Compare two operation lists and return a structured diff.

    Returns:
        {"added": [...], "removed": [...], "changed": [{"name": ..., "old": ..., "new": ...}]}
    """
    old_by_name = {op["name"]: op for op in old_ops}
    new_by_name = {op["name"]: op for op in new_ops}

    added = [op for name, op in new_by_name.items() if name not in old_by_name]
    removed = [op for name, op in old_by_name.items() if name not in new_by_name]
    changed = [
        {"name": name, "old": old_by_name[name], "new": new_by_name[name]}
        for name in new_by_name
        if name in old_by_name
        and _op_signature(old_by_name[name]) != _op_signature(new_by_name[name])
    ]

    return {"added": added, "removed": removed, "changed": changed}


def _op_signature(op: dict) -> tuple:
    """Stable signature for change detection — ignores description, response_shape, enabled."""
    params = sorted(
        (
            (p["name"], p.get("param_in", ""), p.get("type", ""), p.get("required", False))
            for p in op.get("parameters", [])
        ),
        key=lambda x: x[0],
    )
    return (op.get("method", ""), op.get("path", ""), tuple(params))


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _parse_raw(raw: bytes) -> dict:
    text = raw.decode("utf-8", errors="replace").strip()
    if text.startswith("{"):
        try:
            result = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON: {exc}") from exc
    else:
        try:
            result = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ValueError(f"Invalid YAML: {exc}") from exc

    if not isinstance(result, dict):
        raise ValueError("Spec did not parse to a mapping")
    return result


def _validate_version(spec: dict) -> None:
    ver = spec.get("openapi", "")
    if not isinstance(ver, str) or not ver.startswith("3"):
        swagger = spec.get("swagger", "")
        hint = " (Swagger 2.0 detected — convert at editor.swagger.io)" if swagger else ""
        raise ValueError(f"Only OpenAPI 3.x is supported (got openapi={ver!r}){hint}")


def _slug(path: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", path.lower().strip("/"))
    return slug.strip("-") or "root"


_TYPE_MAP: dict[str, str] = {
    "string": "string",
    "integer": "integer",
    "number": "number",
    "boolean": "boolean",
    "object": "object",
    "array": "array",
}


def _build_operation(method: str, path: str, op_spec: dict) -> dict:
    name = op_spec.get("operationId") or f"{method.lower()}-{_slug(path)}"
    return {
        "name": name,
        "description": op_spec.get("summary") or op_spec.get("description") or "(no description)",
        "method": method,
        "path": path,
        "parameters": _extract_parameters(op_spec),
        "response_shape": _extract_response_shape(op_spec),
        "enabled": True,
    }


def _extract_parameters(op_spec: dict) -> list[dict]:
    params: list[dict[str, Any]] = []

    for p in op_spec.get("parameters") or []:
        if not isinstance(p, dict):
            continue
        in_ = p.get("in", "query")
        if in_ not in ("path", "query", "header"):
            continue
        schema = p.get("schema") or {}
        params.append(
            {
                "name": p.get("name", ""),
                "param_in": in_,
                "type": _TYPE_MAP.get((schema.get("type") or "string"), "string"),
                "description": p.get("description") or "",
                "required": bool(p.get("required", in_ == "path")),
            }
        )

    body = op_spec.get("requestBody")
    if body and isinstance(body, dict):
        content = (body.get("content") or {}).get("application/json") or {}
        schema = content.get("schema") or {}
        required_set = set(schema.get("required") or [])
        for prop_name, prop_schema in (schema.get("properties") or {}).items():
            ps = prop_schema or {}
            params.append(
                {
                    "name": prop_name,
                    "param_in": "body",
                    "type": _TYPE_MAP.get((ps.get("type") or "string"), "string"),
                    "description": ps.get("description") or "",
                    "required": prop_name in required_set,
                }
            )

    return params


def _extract_response_shape(op_spec: dict) -> dict | None:
    responses = op_spec.get("responses") or {}
    for status_code in ("200", "201"):
        entry = responses.get(status_code) or {}
        content = (entry.get("content") or {}).get("application/json") or {}
        if "example" in content:
            return content["example"]
        if "schema" in content:
            return content["schema"]
    return None
