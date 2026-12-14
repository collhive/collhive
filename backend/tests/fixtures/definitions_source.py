"""A fake definitions source for tests.

Serves the layout the ``collhive/definitions`` repository has - ``index.json`` and
``<kind>s/<id>/<version>/<files>`` - from an ``httpx.MockTransport`` handler, built from the
example folders of ``fixtures/services`` and ``fixtures/workspaces`` (as ``1.0.0``) and from
versions a test adds. ``install`` replaces the two seams of ``backend.definitions.fetch`` (the
resolver and the transport), so a test goes through the real guarded fetcher with no network.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import httpx
import yaml

from backend.definitions import fetch
from backend.tests.fixtures.definitions import (
    SERVICE_FIXTURES,
    WORKSPACE_FIXTURES,
    fixture_files,
)

BASE_URL = "https://defs.example.test/pub"
TOKEN = "src-token-SECRET-9f2"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class SourceFixture:
    def __init__(self, base_url: str = BASE_URL) -> None:
        self.base_url = base_url
        self.prefix = "/" + base_url.split("/", 3)[3] if base_url.count("/") >= 3 else ""
        # (kind, id) -> {"name", "summary", "versions": {version: entry}}
        self.catalog: dict[tuple[str, str], dict[str, Any]] = {}
        self.blobs: dict[str, bytes] = {}  # path under the base -> bytes
        self.requests: list[httpx.Request] = []
        self.required_token: str | None = None
        self.index_override: bytes | None = None
        self.overrides: dict[str, httpx.Response] = {}

    # --- building -----------------------------------------------------------------------------

    def add_version(
        self,
        files: dict[str, bytes],
        *,
        requires: dict[str, Any] | None = None,
        listed_hashes: dict[str, str] | None = None,
        listed_sizes: dict[str, int] | None = None,
    ) -> str:
        """Add a version from its folder's files (``definition.yaml`` names kind, id, version).
        *listed_hashes* / *listed_sizes* make the index lie about a file, for the mismatch tests.
        Returns the version's path under the base URL."""
        document = yaml.safe_load(files["definition.yaml"])
        kind, definition_id, version = document["kind"], document["id"], document["version"]
        path = f"{kind}s/{definition_id}/{version}"
        entry = self.catalog.setdefault(
            (kind, definition_id),
            {"name": document["name"], "summary": document.get("description", ""), "versions": {}},
        )
        entry["name"] = document["name"]
        entry["versions"][version] = {
            "version": version,
            "requires": requires or document["requires"],
            "path": path,
            "files": [
                {
                    "path": name,
                    "sha256": (listed_hashes or {}).get(name, sha(data)),
                    "size": (listed_sizes or {}).get(name, len(data)),
                }
                for name, data in files.items()
            ],
        }
        for name, data in files.items():
            self.blobs[f"{path}/{name}"] = data
        return path

    def add_fixture(self, name: str) -> str:
        return self.add_version(fixture_files(name))

    @classmethod
    def standard(cls, base_url: str = BASE_URL) -> SourceFixture:
        source = cls(base_url)
        for name in (*SERVICE_FIXTURES, *WORKSPACE_FIXTURES):
            source.add_fixture(name)
        return source

    def index(self) -> dict[str, Any]:
        return {
            "index_schema": 1,
            "definitions": [
                {
                    "id": definition_id,
                    "kind": kind,
                    "name": entry["name"],
                    "summary": entry["summary"],
                    "versions": list(entry["versions"].values()),
                }
                for (kind, definition_id), entry in sorted(self.catalog.items())
            ],
        }

    def index_bytes(self) -> bytes:
        if self.index_override is not None:
            return self.index_override
        return json.dumps(self.index(), sort_keys=True).encode()

    # --- serving ------------------------------------------------------------------------------

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.required_token is not None and (
            request.headers.get("authorization") != f"Bearer {self.required_token}"
        ):
            return httpx.Response(401)
        path = request.url.path
        if path in self.overrides:
            return self.overrides[path]
        relative = path.removeprefix(self.prefix).lstrip("/")
        if relative == "index.json":
            return httpx.Response(200, content=self.index_bytes())
        if relative in self.blobs:
            return httpx.Response(200, content=self.blobs[relative])
        return httpx.Response(404)

    def fetched_paths(self) -> list[str]:
        return [r.url.path.removeprefix(self.prefix).lstrip("/") for r in self.requests]

    def install(self, monkeypatch, address: str = "10.20.30.40") -> None:
        async def resolve(host: str, port: int) -> list[str]:
            return [address]

        monkeypatch.setattr(fetch, "_resolve", resolve)
        monkeypatch.setattr(fetch, "_transport_factory", lambda: httpx.MockTransport(self))


def bump(files: dict[str, bytes], version: str, /, **changes: Any) -> dict[str, bytes]:
    """The folder's files as a new *version* (both positional-only, so a definition field may be
    called ``files``): *changes* set top-level yaml fields, and the entry
    file (``changes.pop('_code')``) is replaced when given."""
    changes = dict(changes)
    code = changes.pop("_code", None)
    document = yaml.safe_load(files["definition.yaml"])
    document["version"] = version
    document.update(changes)
    out = dict(files)
    out["definition.yaml"] = yaml.safe_dump(document, sort_keys=False).encode()
    if code is not None:
        out[document["entry"]] = code.encode() if isinstance(code, str) else code
    return out
