"""Writing a service's helper files into a started sandbox, beside its entry file.

A service's code is written to ``/work/<entry file>`` when a container (or an extraction sandbox)
starts. Its helper files (``backend/environments/helper_files.py``) go to ``/work/<path>`` right
after it, so a Python service can ``import helper_module`` (the shims put the entry file's folder
at the END of the module path) and a Node service can ``import "./helper.mjs"``. A file is
written read-only (0444), or 0555 when declared executable; the calls run as other users than the
one that wrote it, so a call cannot change a helper.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from backend.constants import ENVIRONMENT_WORK_DIR

#: Read-only, and read-only plus executable (the modes a helper is written with).
READ_ONLY_MODE = 0o444
EXECUTABLE_MODE = 0o555


class _Writer(Protocol):
    async def write_file(
        self, sandbox_id: str, path: str, data: bytes, *, mode: int | None = None
    ) -> None: ...


def sandbox_path(path: str) -> str:
    return f"{ENVIRONMENT_WORK_DIR}/{path}"


async def write_helper_files(
    client: _Writer, sandbox_id: str, helpers: Sequence[Mapping[str, Any]]
) -> None:
    """Write every helper beside the entry file. Raises what the runner client raises."""
    for helper in helpers:
        await client.write_file(
            sandbox_id,
            sandbox_path(helper["path"]),
            str(helper["content"]).encode("utf-8"),
            mode=EXECUTABLE_MODE if helper.get("executable") else READ_ONLY_MODE,
        )
