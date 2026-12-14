"""All MCP protocol traffic goes through ``backend/mcp_client/transport.py``.

Three guards, static (no network, no database):

- the import-linter contract in ``.importlinter`` exists, forbids ``mcp`` to
  everything under ``backend`` but ``backend.mcp_client.transport``, and FIRES for a
  probe module that imports the SDK (run against a throwaway tree, so the
  real one is never touched);
- no module outside ``transport.py`` names the SDK's session or transport
  openers (``ClientSession``, ``streamable_http_client``,
  ``streamablehttp_client``, ``sse_client``) — which the contract cannot see
  if a module reached them without importing ``mcp`` directly;
- no module outside ``transport.py`` builds a JSON-RPC message (a dict
  literal with a ``"jsonrpc"`` key), except the one documented exception:
  ``backend/oauth/discovery.py``'s unauthenticated ``initialize`` probe
 which stays plain ``httpx`` because it reads only a 401 and
  its ``WWW-Authenticate`` header — exactly what an SDK session hides.
"""

from __future__ import annotations

import ast
import configparser
import os
import subprocess
import sys
import textwrap
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
BACKEND = REPO / "backend"
TRANSPORT = BACKEND / "mcp_client" / "transport.py"
# The modules besides transport.py that may build a JSON-RPC message: the OAuth discovery
# probe, and the stdio MCP bridge's client, which runs INSIDE a service
# sandbox, imports nothing from ``backend`` (the SDK is not there) and speaks the stdio
# transport's newline-delimited JSON-RPC to a server it starts itself.
JSONRPC_EXCEPTIONS = {
    BACKEND / "oauth" / "discovery.py",
    BACKEND / "service_runtime" / "mcp" / "_mcp_client.py",
}
SDK_OPENERS = {"ClientSession", "streamable_http_client", "streamablehttp_client", "sse_client"}


def _runtime_modules() -> list[Path]:
    return [
        path
        for path in sorted(BACKEND.rglob("*.py"))
        if "tests" not in path.relative_to(BACKEND).parts and path != TRANSPORT
    ]


def _names(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.alias):
            found.add(node.name.rsplit(".", 1)[-1])
            if node.asname:
                found.add(node.asname)
    return found


def _imports_mcp(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(
            alias.name == "mcp" or alias.name.startswith("mcp.") for alias in node.names
        ):
            return True
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module == "mcp" or node.module.startswith("mcp."):
                return True
    return False


def _builds_jsonrpc(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Dict)
        and any(isinstance(k, ast.Constant) and k.value == "jsonrpc" for k in node.keys)
        for node in ast.walk(tree)
    )


def test_transport_is_the_only_runtime_module_importing_the_sdk():
    assert _imports_mcp(ast.parse(TRANSPORT.read_text()))  # the scan sees a real import
    offenders = [
        str(path.relative_to(REPO))
        for path in _runtime_modules()
        if _imports_mcp(ast.parse(path.read_text()))
    ]
    assert offenders == []


def test_no_module_outside_transport_names_an_sdk_session_opener():
    assert SDK_OPENERS & _names(ast.parse(TRANSPORT.read_text()))
    offenders = {
        str(path.relative_to(REPO)): sorted(SDK_OPENERS & _names(ast.parse(path.read_text())))
        for path in _runtime_modules()
    }
    assert {path: names for path, names in offenders.items() if names} == {}


def test_only_the_documented_discovery_probe_builds_json_rpc_outside_transport():
    builders = {path for path in _runtime_modules() if _builds_jsonrpc(ast.parse(path.read_text()))}
    assert builders == JSONRPC_EXCEPTIONS


# ---------------------------------------------------------------------------
# The import-linter contract
# ---------------------------------------------------------------------------


def _contract() -> dict[str, str]:
    config = configparser.ConfigParser()
    config.read(REPO / ".importlinter")
    matches = [
        dict(config[section])
        for section in config.sections()
        if section.startswith("importlinter:contract:")
        and config[section].get("forbidden_modules", "").split() == ["mcp"]
    ]
    assert len(matches) == 1, "exactly one contract forbids the mcp SDK"
    return matches[0]


def test_the_contract_forbids_the_sdk_to_all_of_backend_but_transport():
    contract = _contract()
    assert contract["type"] == "forbidden"
    assert contract["source_modules"].split() == ["backend"]
    ignored = [line.strip() for line in contract["ignore_imports"].splitlines() if line.strip()]
    assert ignored == ["backend.mcp_client.transport -> mcp"]
    root = configparser.ConfigParser()
    root.read(REPO / ".importlinter")
    assert root["importlinter"]["include_external_packages"] == "True"


def _lint_probe_tree(tmp_path: Path, probe_source: str | None) -> subprocess.CompletedProcess:
    """Run import-linter with the REAL contract on a throwaway ``backend``
    package: ``backend.mcp_client.transport`` imports the SDK (allowed) and, when
    *probe_source* is given, ``backend.probe`` holds it."""
    pkg = tmp_path / "backend"
    (pkg / "mcp_client").mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "mcp_client" / "__init__.py").write_text("")
    (pkg / "mcp_client" / "transport.py").write_text(
        "from mcp.client.session import ClientSession\n"
    )
    if probe_source is not None:
        (pkg / "probe.py").write_text(textwrap.dedent(probe_source))
    contract = _contract()
    config = configparser.ConfigParser()
    config["importlinter"] = {"root_package": "backend", "include_external_packages": "True"}
    config["importlinter:contract:mcp"] = contract
    with (tmp_path / ".importlinter").open("w") as fh:
        config.write(fh)
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from importlinter.cli import lint_imports_command; "
            "sys.exit(lint_imports_command())",
            "--config",
            str(tmp_path / ".importlinter"),
            "--no-cache",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_the_contract_is_kept_when_only_transport_imports_the_sdk(tmp_path):
    run = _lint_probe_tree(tmp_path, None)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "KEPT" in run.stdout


def test_the_contract_fires_for_a_probe_module_importing_the_sdk(tmp_path):
    run = _lint_probe_tree(
        tmp_path,
        """
        from mcp.client.streamable_http import streamable_http_client
        """,
    )
    assert run.returncode != 0, run.stdout + run.stderr
    assert "BROKEN" in run.stdout
    assert "backend.probe -> mcp" in run.stdout
