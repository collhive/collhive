"""Reading a pip / npm image build's output.

Pure, so the sandbox runner (which has no database) and the services share it:

- ``InstalledCollector`` picks the build's last step's lines out of the
  streamed build output: ``<token> pip|npm <name> <version>``, one per
  installed package (``backend.environments.image.listing_runs`` prints
  them). The token is random per build and printed only by that last step,
  so output of an earlier step (a package's install script) cannot carry it.
  The step itself reads package metadata with system tools by absolute path,
  before PATH changes; what a package's own metadata could still inject is
  bounded by the strict name / version patterns and the entry cap here, since
  they are what the model is later told is installed.
- ``describe_install_failure`` turns a failed build's log into one short
  line naming the package that broke it ("pandas==3.1.0: no matching
  version"), for the environment page; the full log stays one
  click away.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

from backend.constants import (
    ENVIRONMENT_INSTALLED_MAX_ENTRIES,
    ENVIRONMENT_MAX_FILES,
    SERVICE_MCP_PREFIX,
)

_NAME_RE = re.compile(r"(?:@[a-z0-9][a-z0-9._~-]*/)?[A-Za-z0-9][A-Za-z0-9._~-]{0,213}")
_VERSION_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+!_-]{0,63}")
_FAILURE_MAX_CHARS = 300
#: The program a stdio MCP build recorded: one plain file name directly under the MCP bin dir.
_MCP_BIN_RE = re.compile(re.escape(SERVICE_MCP_PREFIX) + r"/bin/[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}")


@dataclass(frozen=True)
class InstalledPackage:
    name: str
    version: str


@dataclass(frozen=True)
class InstalledPackages:
    """What a build installed, by ecosystem, each list sorted by name."""

    pip: tuple[InstalledPackage, ...] = ()
    npm: tuple[InstalledPackage, ...] = ()
    #: A stdio MCP service's image: the absolute path of the program
    #: the build checked against the installed package's own bins.
    mcp_bin: str | None = None
    #: the size in bytes of each pinned build-time file the build fetched, as
    #: (index of the file in the definition's list, size). The names and paths are the frozen
    #: definition's own.
    files: tuple[tuple[int, int], ...] = ()

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "pip": [[p.name, p.version] for p in self.pip],
            "npm": [[p.name, p.version] for p in self.npm],
        }
        if self.mcp_bin is not None:
            out["mcp_bin"] = self.mcp_bin
        if self.files:
            out["files"] = [[i, size] for i, size in self.files]
        return out

    @classmethod
    def from_json(cls, data: object) -> InstalledPackages:
        """Read the stored JSON back; anything malformed reads as empty."""
        if not isinstance(data, dict):
            return cls()

        def entries(key: str) -> tuple[InstalledPackage, ...]:
            raw = data.get(key)
            out = []
            for item in raw if isinstance(raw, list) else []:
                if (
                    isinstance(item, list)
                    and len(item) == 2
                    and isinstance(item[0], str)
                    and isinstance(item[1], str)
                ):
                    out.append(InstalledPackage(item[0], item[1]))
            return tuple(out)

        mcp_bin = data.get("mcp_bin")
        valid = isinstance(mcp_bin, str) and _MCP_BIN_RE.fullmatch(mcp_bin)
        sizes = []
        raw_files = data.get("files")
        for item in raw_files if isinstance(raw_files, list) else []:
            if (
                isinstance(item, list)
                and len(item) == 2
                and all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in item)
            ):
                sizes.append((item[0], item[1]))
        return cls(
            pip=entries("pip"),
            npm=entries("npm"),
            mcp_bin=mcp_bin if valid else None,  # type: ignore[arg-type]
            files=tuple(sizes),
        )

    def __bool__(self) -> bool:
        return bool(self.pip or self.npm or self.mcp_bin or self.files)


class InstalledCollector:
    """Feed it the build's streamed text (chunks may split a line); read the
    result with ``result()``."""

    def __init__(self, token: str) -> None:
        self._prefix = f"{token} "
        self._buffer = ""
        self._pip: dict[str, str] = {}
        self._npm: dict[str, str] = {}
        self._mcp_bin: str | None = None
        self._files: dict[int, int] = {}
        #: The fetch stage's own failure line, the reason a build failed on a
        #: pinned file: "files[2]: the download's sha256 is ..., expected ...".
        self.files_error: str | None = None

    def feed(self, text: str) -> None:
        self._buffer += text
        *lines, self._buffer = self._buffer.split("\n")
        for line in lines:
            self._line(line.rstrip("\r"))
        # An unterminated tail never grows without bound.
        if len(self._buffer) > 1024:
            self._buffer = ""

    def _line(self, line: str) -> None:
        if not line.startswith(self._prefix):
            return
        rest = line[len(self._prefix) :]
        if rest.startswith("fileserror "):
            self.files_error = _clip(rest[len("fileserror ") :])
            return
        parts = rest.split(" ")
        if len(parts) == 3 and parts[0] == "file":
            if (
                parts[1].isdigit()
                and parts[2].isdigit()
                and len(self._files) < ENVIRONMENT_MAX_FILES
            ):
                self._files[int(parts[1])] = int(parts[2])
            return
        if len(parts) == 2 and parts[0] == "mcpbin":
            if _MCP_BIN_RE.fullmatch(parts[1]):
                self._mcp_bin = parts[1]
            return
        if len(parts) != 3 or parts[0] not in ("pip", "npm"):
            return
        kind, name, version = parts
        if not _NAME_RE.fullmatch(name) or not _VERSION_RE.fullmatch(version):
            return
        target = self._pip if kind == "pip" else self._npm
        if len(target) < ENVIRONMENT_INSTALLED_MAX_ENTRIES:
            target[name] = version

    def result(self) -> InstalledPackages:
        if self._buffer:
            self._line(self._buffer)
            self._buffer = ""
        return InstalledPackages(
            pip=tuple(InstalledPackage(n, v) for n, v in sorted(self._pip.items())),
            npm=tuple(InstalledPackage(n, v) for n, v in sorted(self._npm.items())),
            mcp_bin=self._mcp_bin,
            files=tuple(sorted(self._files.items())),
        )


# --- failures ---------------------------------------------------------------------------

_MCP_BIN_ERROR = re.compile(r"^MCP_BIN_ERROR: (.+)$", re.M)
_PIP_NOT_FOUND = re.compile(
    r"^ERROR: Could not find a version that satisfies the requirement (\S+)", re.M
)
_PIP_NO_DIST = re.compile(r"^ERROR: No matching distribution found for (\S+)", re.M)
_PIP_CONFLICT = re.compile(r"^ERROR: Cannot install (.+?) because these package versions", re.M)
_PIP_ERROR = re.compile(r"^ERROR: (.+)$", re.M)
_NPM_PREFIX = r"^npm (?:error|ERR!) "
_NPM_NOTARGET = re.compile(_NPM_PREFIX + r"notarget No matching version found for (\S+?)\.?$", re.M)
_NPM_404 = re.compile(_NPM_PREFIX + r"404 +(?:Not Found - )?GET \S+/([^/\s]+) - Not found", re.M)
_NPM_404_SCOPED = re.compile(
    _NPM_PREFIX + r"404 +(?:Not Found - )?GET \S+/(@[^/\s]+%2[fF][^/\s]+) - Not found", re.M
)
_NPM_CODE = re.compile(_NPM_PREFIX + r"code (E[A-Z0-9_]+)", re.M)
_NPM_LINE = re.compile(_NPM_PREFIX + r"(?!A complete log)(?!code )(?!path )(?!errno )(.+)$", re.M)


def _clip(text: str) -> str:
    text = " ".join(text.split())
    if len(text) <= _FAILURE_MAX_CHARS:
        return text
    return text[: _FAILURE_MAX_CHARS - 1] + "…"


def _last(pattern: re.Pattern[str], text: str) -> re.Match[str] | None:
    found = None
    for found in pattern.finditer(text):  # noqa: B007 - the last match is wanted
        pass
    return found


def describe_install_failure(log: str, *, allow_install_scripts: bool = False) -> str | None:
    """One line naming what broke a pip / npm install, parsed from the build
    log; None when the log shows no pip / npm failure (an apt or base-image
    failure keeps its own message)."""
    if not log:
        return None
    bin_hit = _last(_MCP_BIN_ERROR, log)
    if bin_hit is not None:
        return _clip(f"MCP server: {bin_hit.group(1)}")
    pip_hit = _last(_PIP_ERROR, log)
    npm_hit = _last(re.compile(_NPM_PREFIX + r"code E", re.M), log)
    if pip_hit is None and npm_hit is None:
        return None
    # The failing step is the later one in the log.
    if npm_hit is not None and (pip_hit is None or npm_hit.start() > pip_hit.start()):
        return _describe_npm(log)
    return _describe_pip(log, allow_install_scripts)


def _describe_pip(log: str, allow_install_scripts: bool) -> str:
    wheels = " (wheels only: install scripts are off)" if not allow_install_scripts else ""
    not_found = _last(_PIP_NOT_FOUND, log) or _last(_PIP_NO_DIST, log)
    if not_found is not None:
        return _clip(f"pip: {not_found.group(1)}: no matching version{wheels}")
    conflict = _last(_PIP_CONFLICT, log)
    if conflict is not None:
        return _clip(f"pip: conflicting versions: {conflict.group(1)}")
    generic = _last(_PIP_ERROR, log)
    return _clip(f"pip: {generic.group(1)}") if generic else "pip: the install failed"


def _describe_npm(log: str) -> str:
    notarget = _last(_NPM_NOTARGET, log)
    if notarget is not None:
        return _clip(f"npm: {notarget.group(1)}: no matching version")
    scoped = _last(_NPM_404_SCOPED, log)
    if scoped is not None:
        return _clip(f"npm: {unquote(scoped.group(1))}: not found in the registry")
    missing = _last(_NPM_404, log)
    if missing is not None:
        return _clip(f"npm: {unquote(missing.group(1))}: not found in the registry")
    code = _last(_NPM_CODE, log)
    detail = _last(_NPM_LINE, log)
    parts = [p for p in (code.group(1) if code else None, detail.group(1) if detail else None) if p]
    return _clip("npm: " + ": ".join(parts)) if parts else "npm: the install failed"


def requested_first(
    installed: Iterable[InstalledPackage], requested_names: Iterable[str]
) -> list[InstalledPackage]:
    """The installed packages with the requested ones first (their dependencies
    after), each group in name order. *requested_names* are already normalised
    the way ``installed`` names are compared (lower-case, ``-``)."""
    wanted = set(requested_names)
    items = list(installed)
    first = [p for p in items if _norm(p.name) in wanted]
    rest = [p for p in items if _norm(p.name) not in wanted]
    return first + rest


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()
