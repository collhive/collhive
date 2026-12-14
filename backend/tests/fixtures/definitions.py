"""Definition files for tests: the example folders under
``fixtures/services/<name>/`` and ``fixtures/workspaces/<name>/`` zipped the way an
admin's download is."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

FIXTURES_DIR = Path(__file__).parent
SERVICE_FIXTURES = ("smb_share_py", "intranet_docs_py", "intranet_docs_node")
WORKSPACE_FIXTURES = ("text_tools",)
#: A service that runs an existing stdio MCP server; not in
#: ``SERVICE_FIXTURES`` (those are the code examples the conformance tests run).
STDIO_FIXTURES = ("mcp_time_stdio",)

#: The files of a definition folder (the entry file is whichever the yaml names).
_KNOWN = {"definition.yaml", "README.md"}


def fixture_dir(name: str) -> Path:
    for parent in ("services", "workspaces"):
        candidate = FIXTURES_DIR / parent / name
        if candidate.is_dir():
            return candidate
    raise FileNotFoundError(name)


def fixture_files(name: str, replacements: dict[str, str] | None = None) -> dict[str, bytes]:
    """The definition folder's files (the yaml, the entry file, the README), with every
    ``old -> new`` of *replacements* applied to the text of the yaml and the entry
    (the examples carry placeholder addresses)."""
    files: dict[str, bytes] = {}
    for path in sorted(fixture_dir(name).iterdir()):
        if not path.is_file():
            continue
        text = path.read_text()
        if path.name != "README.md":
            for old, new in (replacements or {}).items():
                text = text.replace(old, new)
        files[path.name] = text.encode()
    return files


def zip_files(files: dict[str, bytes | str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
    return buffer.getvalue()


def fixture_zip(name: str, replacements: dict[str, str] | None = None) -> bytes:
    return zip_files(fixture_files(name, replacements))
