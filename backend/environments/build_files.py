"""Pinned build-time files of an environment's image.

An environment may list files, each ``{url, sha256, path, unpack}``. The image build fetches
each over https, checks its sha256 and puts it under ``path`` (read-only, owned by root), or,
with ``unpack``, extracts the archive into the folder ``path``. **No command from a definition
ever runs**: this module's own code does the fetch and the extraction.

This one file is used in two places, which is why it imports nothing from the rest of CollHive
at module level:

- inside CollHive (the admin validation, the sandbox runner's request check, the image hash):
  ``check_files``, ``files_payload``, ``build_spec`` and the helpers around them;
- inside the build: the runner sends this very file into the build context and the first
  build stage runs it (``python3 -I fetch.py files.json /out``, ``run``). There it
  re-validates every entry it is handed, downloads with a streaming byte cap, checks the hash
  and unpacks. The caps arrive in ``files.json`` (``build_spec``), never from the definition.

Unpacking is safe by construction: the whole archive is checked, member by member, before
anything is written (absolute names, ``..``, links leaving the target, devices, FIFOs and
sockets, duplicates, the member and size caps), then extracted by this code (a file is created
exclusively and never through a link, links are made last, set-id and sticky bits are never
carried, modes are 0644 / 0755), then the finished tree is verified once more.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import lzma
import os
import posixpath
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
import zlib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import urljoin, urlsplit

_ENTRY_KEYS = frozenset({"url", "sha256", "path", "unpack", "strip_components"})
MAX_STRIP_COMPONENTS = 3
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_TOKEN_RE = re.compile(r"[0-9a-f]{16,64}")
_URL_CHARS_RE = re.compile(r"[\x21-\x7e]+")
_HOST_RE = re.compile(r"[a-z0-9_](?:[a-z0-9_.-]*[a-z0-9_])?")
# One path component: letters, digits and . _ + - only. Nothing a Dockerfile, a shell or a
# glob could read as more than a name.
_PATH_RE = re.compile(r"/[A-Za-z0-9._+-]+(?:/[A-Za-z0-9._+-]+)*")
_ARCHIVE_SUFFIXES: tuple[tuple[str, str], ...] = (
    (".tar.gz", "tar.gz"),
    (".tgz", "tar.gz"),
    (".tar.xz", "tar.xz"),
    (".txz", "tar.xz"),
    (".tar.bz2", "tar.bz2"),
    (".tar", "tar"),
    (".zip", "zip"),
)
_CHUNK = 1 << 20
_ZIP_LINK_MAX_BYTES = 4096
_MESSAGE_MAX_CHARS = 300


# --- the rules and caps (passed in, never read from a definition) -------------------------------


@dataclass(frozen=True)
class Rules:
    url_max_chars: int
    path_max_chars: int
    roots: tuple[str, ...]
    reserved_path: str


@dataclass(frozen=True)
class Limits:
    file_max_bytes: int
    total_max_bytes: int
    unpacked_max_bytes: int
    max_members: int
    read_timeout: float
    max_redirects: int
    #: The unpacked bytes of ALL the entries together.
    total_unpacked_max_bytes: int = 1 << 62


def default_rules() -> Rules:
    from backend.constants import (
        ENVIRONMENT_BUILD_FILE_PATH_MAX_CHARS,
        ENVIRONMENT_BUILD_FILE_RESERVED_PATH,
        ENVIRONMENT_BUILD_FILE_ROOTS,
        ENVIRONMENT_BUILD_FILE_URL_MAX_CHARS,
    )

    return Rules(
        ENVIRONMENT_BUILD_FILE_URL_MAX_CHARS,
        ENVIRONMENT_BUILD_FILE_PATH_MAX_CHARS,
        tuple(ENVIRONMENT_BUILD_FILE_ROOTS),
        ENVIRONMENT_BUILD_FILE_RESERVED_PATH,
    )


def default_limits() -> Limits:
    from backend.constants import (
        ENVIRONMENT_BUILD_FILE_MAX_BYTES,
        ENVIRONMENT_BUILD_FILE_MAX_MEMBERS,
        ENVIRONMENT_BUILD_FILE_MAX_REDIRECTS,
        ENVIRONMENT_BUILD_FILE_MAX_UNPACKED_BYTES,
        ENVIRONMENT_BUILD_FILE_READ_TIMEOUT_SECONDS,
        ENVIRONMENT_BUILD_FILES_MAX_TOTAL_BYTES,
        ENVIRONMENT_BUILD_FILES_MAX_UNPACKED_TOTAL_BYTES,
    )

    return Limits(
        ENVIRONMENT_BUILD_FILE_MAX_BYTES,
        ENVIRONMENT_BUILD_FILES_MAX_TOTAL_BYTES,
        ENVIRONMENT_BUILD_FILE_MAX_UNPACKED_BYTES,
        ENVIRONMENT_BUILD_FILE_MAX_MEMBERS,
        ENVIRONMENT_BUILD_FILE_READ_TIMEOUT_SECONDS,
        ENVIRONMENT_BUILD_FILE_MAX_REDIRECTS,
        ENVIRONMENT_BUILD_FILES_MAX_UNPACKED_TOTAL_BYTES,
    )


# --- the rules of an entry ----------------------------------------------------------------------


class FileError(ValueError):
    """An entry is refused. ``code`` is the refusal code, ``index`` the entry's position and
    ``subfield`` the field of the entry (``url``, ``sha256`` or ``path``; empty for the list)."""

    def __init__(self, code: str, index: int, subfield: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.index = index
        self.subfield = subfield


def _ip_problem(text: str) -> str | None:
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return "Write the address as a host name or a plain IP address."
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if not ip.is_global:
        return "That is a private or local address."
    return None


def _host_problem(host: str) -> str | None:
    if ":" in host:  # an IPv6 literal
        return _ip_problem(host)
    name = host.rstrip(".")
    if name == "localhost" or name.endswith(".localhost"):
        return "That is a local address."
    if not _HOST_RE.fullmatch(name):
        return "That is not a host name."
    last = name.rsplit(".", 1)[-1]
    if last.isdigit() or last.startswith("0x"):
        # An IP address, in whatever form the resolver would read it (2130706433, 0x7f.1).
        return _ip_problem(name)
    return None


def check_url(url: Any, rules: Rules | None = None) -> str | None:
    """Why *url* is refused, or None. https only, no credentials, no private or local address
    literal, printable ASCII only."""
    rules = rules or default_rules()
    if not isinstance(url, str) or not url:
        return "Enter an https:// address."
    if len(url) > rules.url_max_chars:
        return f"At most {rules.url_max_chars} characters."
    if not _URL_CHARS_RE.fullmatch(url) or "\\" in url:
        return (
            "Spaces, control characters and other characters outside plain ASCII are not allowed."
        )
    if not url.startswith("https://"):
        return "Only https:// addresses."
    if "#" in url:
        return "Leave out the #fragment."
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        return "That address is not valid."
    if "@" in parts.netloc:
        return "Leave out the user name and password: the address must be public."
    if not parts.hostname:
        return "The address has no host."
    return _host_problem(parts.hostname)


def archive_kind(url: str) -> str | None:
    """``zip``, ``tar``, ``tar.gz``, ``tar.xz`` or ``tar.bz2`` by the suffix of the URL's path,
    or None."""
    path = urlsplit(url).path.lower()
    for suffix, kind in _ARCHIVE_SUFFIXES:
        if path.endswith(suffix):
            return kind
    return None


def path_problem(path: Any, rules: Rules | None = None) -> str | None:
    """Why *path* is refused as the place of a file, or None."""
    rules = rules or default_rules()
    if not isinstance(path, str) or not path:
        return "Enter an absolute path."
    if len(path) > rules.path_max_chars:
        return f"At most {rules.path_max_chars} characters."
    if not path.startswith("/") or posixpath.normpath(path) != path or not _PATH_RE.fullmatch(path):
        return (
            "Use an absolute path of plain names (letters, digits and . _ + -), without "
            "'..', '.', '//' or a trailing '/'."
        )
    if path == rules.reserved_path or path.startswith(rules.reserved_path + "/"):
        return f"{rules.reserved_path}/ belongs to CollHive."
    if not any(path.startswith(root) and len(path) > len(root) for root in rules.roots):
        return "Put files under " + " or ".join(rules.roots) + "."
    return None


def check_files(files: Sequence[Any], *, max_files: int, rules: Rules | None = None) -> None:
    """Raise ``FileError`` for the first refused entry of the list. Entry by entry (url,
    sha256, path, unpack), then across the list: no path used twice, none inside another's
    folder."""
    rules = rules or default_rules()
    if len(files) > max_files:
        raise FileError(
            "too_many_files", max_files, "", f"At most {max_files} files, got {len(files)}."
        )
    for index, entry in enumerate(files):
        if not isinstance(entry, Mapping):
            raise FileError("file_url_invalid", index, "url", "Each file is an object.")
        unknown = sorted(set(entry) - _ENTRY_KEYS)
        if unknown:
            raise FileError(
                "file_path_invalid", index, "path", f"Unknown field {clean(str(unknown[0]))!r}."
            )
        problem = check_url(entry.get("url"), rules)
        if problem:
            raise FileError("file_url_invalid", index, "url", problem)
        sha = entry.get("sha256")
        if not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha):
            raise FileError(
                "file_sha256_invalid",
                index,
                "sha256",
                "A SHA-256 is 64 lower-case hex characters (sha256sum <file> prints it).",
            )
        problem = path_problem(entry.get("path"), rules)
        if problem:
            raise FileError("file_path_invalid", index, "path", problem)
        unpack = entry.get("unpack", False)
        if not isinstance(unpack, bool):
            raise FileError("file_unpack_invalid", index, "unpack", "unpack is true or false.")
        strip = entry.get("strip_components", 0)
        if (
            isinstance(strip, bool)
            or not isinstance(strip, int)
            or not (0 <= strip <= MAX_STRIP_COMPONENTS)
        ):
            raise FileError(
                "file_strip_invalid",
                index,
                "strip_components",
                f"strip_components is a whole number from 0 to {MAX_STRIP_COMPONENTS}.",
            )
        if strip and not unpack:
            raise FileError(
                "file_strip_invalid",
                index,
                "strip_components",
                "strip_components needs unpack.",
            )
        if unpack and archive_kind(entry["url"]) is None:
            raise FileError(
                "file_url_invalid",
                index,
                "url",
                "Unpack needs an address ending in .zip, .tar, .tar.gz, .tgz, .tar.xz, .txz "
                "or .tar.bz2.",
            )
    # Entries are applied in order. A later entry may sit inside an EARLIER archive's unpacked
    # folder (the build refuses it if that path already exists); an earlier entry may never sit
    # inside a later one, and a plain file holds nothing.
    seen: list[tuple[str, bool]] = []
    for index, entry in enumerate(files):
        path = entry["path"]
        for other, other_unpacks in seen:
            if path == other:
                raise FileError(
                    "file_path_duplicate", index, "path", "Another file uses this path."
                )
            if path.startswith(other + "/") and not other_unpacks:
                raise FileError(
                    "file_path_duplicate", index, "path", "This path is inside another file."
                )
            if other.startswith(path + "/"):
                raise FileError(
                    "file_path_duplicate",
                    index,
                    "path",
                    "An earlier file is inside this path: list this one first.",
                )
        seen.append((path, bool(entry.get("unpack", False))))
    # The same download twice is a mistake (and a way to blow the caps): refuse it by address
    # and by content.
    urls: set[str] = set()
    hashes: set[str] = set()
    for index, entry in enumerate(files):
        if entry["url"] in urls:
            raise FileError(
                "file_url_duplicate", index, "url", "Another file already uses this address."
            )
        if entry["sha256"] in hashes:
            raise FileError(
                "file_url_duplicate", index, "url", "Another file already has this SHA-256."
            )
        urls.add(entry["url"])
        hashes.add(entry["sha256"])


def normalise_file(entry: Mapping[str, Any]) -> dict[str, Any]:
    """An entry as stored and hashed: the four fields, ``unpack`` defaulted."""
    return {
        "url": entry["url"],
        "sha256": entry["sha256"],
        "path": entry["path"],
        "unpack": bool(entry.get("unpack", False)),
        "strip_components": int(entry.get("strip_components", 0)),
    }


def files_payload(files: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """What the image hash holds of the files: each normalised, in the order they are applied
    (a later entry may sit inside an earlier archive, so the order is part of the image)."""
    return [normalise_file(f) for f in files]


def file_name(url: str) -> str:
    """The file's name for display: the last segment of the URL's path, else its host."""
    parts = urlsplit(url)
    last = posixpath.basename(parts.path.rstrip("/"))
    return last or parts.hostname or url


def file_host(url: str) -> str:
    return urlsplit(url).hostname or ""


# --- what the build context carries -------------------------------------------------------------


def build_spec(files: Sequence[Mapping[str, Any]], token: str) -> bytes:
    """``files.json`` of the build context: the files in the admin's order, the caps, and the
    random token the script prints in front of its machine-readable lines."""
    from backend.constants import ENVIRONMENT_MAX_FILES

    rules, limits = default_rules(), default_limits()
    return json.dumps(
        {
            "token": token,
            "max_files": ENVIRONMENT_MAX_FILES,
            "rules": {
                "url_max_chars": rules.url_max_chars,
                "path_max_chars": rules.path_max_chars,
                "roots": list(rules.roots),
                "reserved_path": rules.reserved_path,
            },
            "limits": {
                "file_max_bytes": limits.file_max_bytes,
                "total_max_bytes": limits.total_max_bytes,
                "unpacked_max_bytes": limits.unpacked_max_bytes,
                "max_members": limits.max_members,
                "read_timeout": limits.read_timeout,
                "max_redirects": limits.max_redirects,
                "total_unpacked_max_bytes": limits.total_unpacked_max_bytes,
            },
            "files": [normalise_file(f) for f in files],
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def script_bytes() -> bytes:
    """This module's own source: the script the first build stage runs."""
    return Path(__file__).read_bytes()


@lru_cache(maxsize=1)
def script_digest() -> str:
    return hashlib.sha256(script_bytes()).hexdigest()


# --- the fetch (runs inside the build) ----------------------------------------------------------


class FetchError(Exception):
    """A file fails the build. The message already names the file (``files[2]: ...``)."""


def clean(text: str) -> str:
    """One printable line: control characters become spaces, whitespace collapses, at most
    300 characters. Nothing a server or an archive sends reaches the build log with a newline."""
    flat = "".join(" " if ord(c) < 32 or ord(c) == 127 else c for c in text)
    flat = " ".join(flat.split())
    return flat if len(flat) <= _MESSAGE_MAX_CHARS else flat[: _MESSAGE_MAX_CHARS - 1] + "…"


def human_bytes(count: int) -> str:
    for unit, size in (("GiB", 1024**3), ("MiB", 1024**2), ("KiB", 1024)):
        if count >= size:
            return f"{count / size:.4g} {unit}"
    return f"{count} B"


class RedirectGuard(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to an address the entry rules would accept (https, public)."""

    def __init__(self, max_redirects: int, rules: Rules | None = None) -> None:
        self.max_redirections = max_redirects
        self._rules = rules

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        target = urljoin(req.full_url, newurl)
        problem = check_url(target, self._rules)
        if problem:
            raise urllib.error.HTTPError(
                req.full_url, code, f"redirect refused: {clean(problem)}", headers, fp
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(
    url: str, dest: Path, label: str, limits: Limits, total_so_far: int, rules: Rules | None
) -> tuple[str, int]:
    """Stream *url* into *dest*, stopping the moment a cap is crossed. Returns the sha256 and
    the byte count."""
    per_file = limits.file_max_bytes
    left = limits.total_max_bytes - total_so_far
    cap = min(per_file, left)
    over = (
        f"{label}: the download is larger than {human_bytes(per_file)}"
        if per_file <= left
        else f"{label}: the downloads of all the files are larger than "
        f"{human_bytes(limits.total_max_bytes)}"
    )
    opener = urllib.request.build_opener(RedirectGuard(limits.max_redirects, rules))
    request = urllib.request.Request(
        url, headers={"User-Agent": "collhive-build-files/1", "Accept-Encoding": "identity"}
    )
    digest = hashlib.sha256()
    size = 0
    try:
        with opener.open(request, timeout=limits.read_timeout) as response:
            if getattr(response, "status", 200) != 200:
                raise FetchError(f"{label}: the download failed: HTTP {response.status}")
            declared = response.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > cap:
                raise FetchError(over)
            with open(dest, "xb") as out:
                while True:
                    chunk = response.read(_CHUNK)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > cap:
                        raise FetchError(over)
                    digest.update(chunk)
                    out.write(chunk)
    except FetchError:
        raise
    except urllib.error.HTTPError as exc:
        reason = clean(str(exc.reason)) if exc.reason else ""
        raise FetchError(
            f"{label}: the download failed: HTTP {exc.code}" + (f" ({reason})" if reason else "")
        ) from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        detail = getattr(exc, "reason", None) or exc
        raise FetchError(f"{label}: the download failed ({clean(str(detail))})") from exc
    return digest.hexdigest(), size


# --- the unpack (runs inside the build) ---------------------------------------------------------


@dataclass
class _Member:
    name: str
    kind: str  # file | dir | symlink | hardlink
    size: int = 0
    executable: bool = False
    target: str | None = None


def _member_name(raw: str, label: str, strip: int = 0) -> str:
    """A member's name as a path below the target ('' for the target itself), after dropping
    *strip* leading folders as ``tar --strip-components`` does ('' when nothing is left: the
    member is skipped). Refuses what could leave the target."""
    shown = clean(raw)
    escape = FetchError(f"{label}: the archive has a member outside its folder ({shown})")
    if "\x00" in raw or "\\" in raw or raw.startswith("/"):
        raise escape
    parts = []
    for part in raw.split("/"):
        if part == "..":
            raise escape
        if part not in ("", "."):
            parts.append(part)
    return "/".join(parts[strip:])


def _link_target(name: str, target: str, label: str) -> str:
    """A symlink's target, kept relative; refused when it names a place outside the target.
    (This is the lexical check; the finished tree is checked again after resolving links.)"""
    bad = FetchError(
        f"{label}: the archive has a link that points outside its folder "
        f"({clean(name)} -> {clean(target)})"
    )
    if not target or "\x00" in target or "\\" in target or target.startswith("/"):
        raise bad
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
    if resolved == ".." or resolved.startswith("../"):
        raise bad
    return target


class _Layout:
    """Which names are files and which folders, so a name cannot be both."""

    def __init__(self, label: str) -> None:
        self.label = label
        self.files: set[str] = set()
        self.dirs: set[str] = set()

    def add(self, name: str, *, is_dir: bool) -> None:
        conflict = FetchError(
            f"{self.label}: the archive uses {clean(name)} as a file and a folder"
        )
        parts = name.split("/")
        for i in range(1, len(parts)):
            parent = "/".join(parts[:i])
            if parent in self.files:
                raise conflict
            self.dirs.add(parent)
        if is_dir:
            if name in self.files:
                raise conflict
            self.dirs.add(name)
        else:
            if name in self.files or name in self.dirs:
                raise FetchError(f"{self.label}: the archive lists {clean(name)} twice")
            self.files.add(name)


class _Plan:
    def __init__(self, label: str, limits: Limits, strip: int = 0, used: int = 0) -> None:
        self.label = label
        self.strip = strip
        per, left = limits.unpacked_max_bytes, limits.total_unpacked_max_bytes - used
        #: What this archive may unpack to: its own cap, or what is left of the total.
        self.cap = min(per, left)
        self.total_bound = left < per
        self.limits = limits
        self.members: list[_Member] = []
        self.layout = _Layout(label)
        self.sizes: dict[str, int] = {}
        self.total = 0

    def count_check(self, seen: int) -> None:
        if seen > self.limits.max_members:
            raise FetchError(
                f"{self.label}: the archive has more than {self.limits.max_members} members"
            )

    def add(self, member: _Member) -> None:
        if member.kind == "dir":
            self.layout.add(member.name, is_dir=True)
        else:
            self.layout.add(member.name, is_dir=False)
        if member.kind == "file":
            self.sizes[member.name] = member.size
            self._grow(member.size)
        elif member.kind == "hardlink":
            self._grow(self.sizes[member.target or ""])
        self.members.append(member)

    def _grow(self, size: int) -> None:
        self.total += size
        if self.total > self.cap:
            raise FetchError(_unpacked_over(self.label, self.limits, self.total_bound))


def _unpacked_over(label: str, limits: Limits, total_bound: bool) -> str:
    if total_bound:
        return (
            f"{label}: the unpacked files of all the entries are larger than "
            f"{human_bytes(limits.total_unpacked_max_bytes)}"
        )
    return f"{label}: the archive is larger than {human_bytes(limits.unpacked_max_bytes)} unpacked"


def _hard_target(raw: str, plan: _Plan) -> str:
    target = _member_name(raw, plan.label, plan.strip)
    if target not in plan.sizes:
        raise FetchError(
            f"{plan.label}: the archive has a hard link to something that is not an earlier "
            f"file of the archive ({clean(raw)})"
        )
    return target


_TAR_MODES = {"tar": "r:", "tar.gz": "r:gz", "tar.xz": "r:xz", "tar.bz2": "r:bz2"}
_READ_ERRORS = (tarfile.TarError, EOFError, OSError, ValueError, lzma.LZMAError, zlib.error)


def _tar_member(info: tarfile.TarInfo, plan: _Plan) -> _Member | None:
    label = plan.label
    name = _member_name(info.name, label, plan.strip)
    if info.isdir():
        return _Member(name, "dir") if name else None
    if not name and plan.strip:
        return None  # nothing left after stripping: skipped, as tar does
    if not name:
        raise FetchError(f"{label}: the archive has a member that is not a folder at its top")
    if info.isreg():
        return _Member(name, "file", size=info.size, executable=bool(info.mode & 0o111))
    if info.issym():
        return _Member(name, "symlink", target=_link_target(name, info.linkname, label))
    if info.islnk():
        return _Member(name, "hardlink", target=_hard_target(info.linkname, plan))
    kind = {
        tarfile.CHRTYPE: "device",
        tarfile.BLKTYPE: "device",
        tarfile.FIFOTYPE: "FIFO",
    }.get(info.type, "special")
    raise FetchError(
        f"{label}: the archive has a {kind} member ({clean(info.name)}); only files, folders "
        "and links are allowed"
    )


def _plan_tar(archive: Path, kind: str, label: str, limits: Limits, strip: int, used: int) -> _Plan:
    plan = _Plan(label, limits, strip, used)
    seen = 0
    try:
        with tarfile.open(archive, _TAR_MODES[kind]) as tf:
            for info in tf:
                seen += 1
                plan.count_check(seen)
                member = _tar_member(info, plan)
                if member is not None:
                    plan.add(member)
    except FetchError:
        raise
    except _READ_ERRORS as exc:
        raise FetchError(f"{label}: the file is not a valid {kind} archive") from exc
    return plan


def _plan_zip(archive: Path, label: str, limits: Limits, strip: int, used: int) -> _Plan:
    plan = _Plan(label, limits, strip, used)
    try:
        with zipfile.ZipFile(archive) as zf:
            infos = zf.infolist()
            plan.count_check(len(infos))
            for info in infos:
                member = _zip_member(zf, info, plan)
                if member is not None:
                    plan.add(member)
    except FetchError:
        raise
    except (zipfile.BadZipFile, *_READ_ERRORS) as exc:
        raise FetchError(f"{label}: the file is not a valid zip archive") from exc
    return plan


def _zip_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo, plan: _Plan) -> _Member | None:
    label = plan.label
    name = _member_name(info.filename, label, plan.strip)
    if info.flag_bits & 0x1:
        raise FetchError(f"{label}: the archive is encrypted")
    unix = info.external_attr >> 16
    fmt = stat.S_IFMT(unix)
    if info.is_dir() or fmt == stat.S_IFDIR:
        return _Member(name, "dir") if name else None
    if not name and plan.strip:
        return None
    if not name:
        raise FetchError(f"{label}: the archive has a member that is not a folder at its top")
    if fmt == stat.S_IFLNK:
        if info.file_size > _ZIP_LINK_MAX_BYTES:
            raise FetchError(f"{label}: the archive has a link that points outside its folder")
        with zf.open(info) as handle:
            target = handle.read(_ZIP_LINK_MAX_BYTES + 1).decode("utf-8", "replace")
        return _Member(name, "symlink", target=_link_target(name, target, label))
    if fmt in (0, stat.S_IFREG):
        return _Member(name, "file", size=info.file_size, executable=bool(unix & 0o111))
    raise FetchError(
        f"{label}: the archive has a special file member ({clean(info.filename)}); only files, "
        "folders and links are allowed"
    )


class _Written:
    """The bytes actually written: the declared sizes are checked first, this counts what
    really comes out."""

    def __init__(self, limit: int, label: str, message: str | None = None) -> None:
        self.limit = limit
        self.label = label
        self.message = message
        self.total = 0


def _write_file(path: Path, source: BinaryIO, written: _Written, executable: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as out:
        while True:
            chunk = source.read(_CHUNK)
            if not chunk:
                break
            written.total += len(chunk)
            if written.total > written.limit:
                raise FetchError(
                    written.message
                    or f"{written.label}: the archive is larger than "
                    f"{human_bytes(written.limit)} unpacked"
                )
            out.write(chunk)
    os.chmod(path, 0o755 if executable else 0o644)


def _extract_members(dest: Path, plan: _Plan, opened: Iterable[tuple[_Member, Any]]) -> None:
    written = _Written(
        plan.cap, plan.label, _unpacked_over(plan.label, plan.limits, plan.total_bound)
    )
    links: list[_Member] = []
    for member, source in opened:
        path = dest / member.name
        if member.kind == "dir":
            path.mkdir(parents=True, exist_ok=True, mode=0o755)
        elif member.kind == "file":
            _write_file(path, source, written, member.executable)
        elif member.kind == "hardlink":
            # A copy of the earlier file (never a link to anything but what this archive wrote).
            with open(dest / (member.target or ""), "rb") as original:
                _write_file(
                    path,
                    original,
                    written,
                    bool(os.stat(dest / (member.target or "")).st_mode & 0o111),
                )
        else:
            links.append(member)
    root = os.path.realpath(dest)
    for member in links:
        path = dest / member.name
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        os.symlink(member.target or "", path)
        real = os.path.realpath(path)
        if real != root and not real.startswith(root + os.sep):
            raise FetchError(
                f"{plan.label}: the archive has a link that points outside its folder "
                f"({clean(member.name)} -> {clean(member.target or '')})"
            )


def _each_tar_member(archive: Path, kind: str, plan: _Plan):  # type: ignore[no-untyped-def]
    """The archive's members again, paired with the plan's, as (member, readable)."""
    with tarfile.open(archive, _TAR_MODES[kind]) as tf:
        members = iter(plan.members)
        for info in tf:
            name = _member_name(info.name, plan.label, plan.strip)
            if not name:
                continue
            member = next(members)
            source = tf.extractfile(info) if member.kind == "file" else None
            yield member, source


def _each_zip_member(zf: zipfile.ZipFile, plan: _Plan) -> Iterator[tuple[_Member, Any]]:
    """The zip's members paired with the plan's, each opened ONLY while it is being written
    (a decompressor per member held open at once cost gigabytes for a zip of 100 000 members)."""
    infos = [i for i in zf.infolist() if _member_name(i.filename, plan.label, plan.strip)]
    for member, info in zip(plan.members, infos, strict=True):
        if member.kind == "file":
            with zf.open(info) as source:
                yield member, source
        else:
            yield member, None


def extract_archive(
    kind: str,
    archive: Path,
    dest: Path,
    limits: Limits,
    *,
    label: str,
    strip: int = 0,
    stats: dict[str, int] | None = None,
) -> int:
    """Unpack *archive* (``zip``, ``tar``, ``tar.gz``, ``tar.xz`` or ``tar.bz2``) into the new
    folder *dest*. The whole archive is checked first; nothing is written when any member is
    refused. *strip* leading folders are dropped from every member (``tar
    --strip-components``; links are checked after it). *stats* carries the unpacked bytes of
    the entries before this one in ``stats["bytes"]`` (the total cap across entries) and gets
    this archive's added. Returns the member count. Raises ``FetchError``."""
    dest = Path(dest)
    if dest.exists() or dest.is_symlink():
        raise FetchError(f"{label}: the folder to unpack into already exists")
    used = (stats or {}).get("bytes", 0)
    plan = (
        _plan_zip(archive, label, limits, strip, used)
        if kind == "zip"
        else _plan_tar(archive, kind, label, limits, strip, used)
    )
    if not plan.members:
        raise FetchError(f"{label}: the archive is empty")
    dest.mkdir(parents=True, mode=0o755)
    try:
        if kind == "zip":
            with zipfile.ZipFile(archive) as zf:
                _extract_members(dest, plan, _each_zip_member(zf, plan))
        else:
            _extract_members(dest, plan, _each_tar_member(archive, kind, plan))
    except FetchError:
        raise
    except (zipfile.BadZipFile, *_READ_ERRORS) as exc:
        raise FetchError(f"{label}: the archive could not be unpacked ({clean(str(exc))})") from exc
    _normalise_dirs(dest)
    verify_tree(dest, label=label)
    if stats is not None:
        stats["bytes"] = used + plan.total
    return len(plan.members)


def _normalise_dirs(dest: Path) -> None:
    for root, dirs, _ in os.walk(dest, followlinks=False):
        for name in dirs:
            path = os.path.join(root, name)
            if not os.path.islink(path):
                os.chmod(path, 0o755)
    os.chmod(dest, 0o755)


def verify_tree(root: Path, *, label: str) -> None:
    """The finished tree holds only files, folders and links that resolve inside it, and no
    set-id or sticky bit. A second look at what extraction produced."""
    root = Path(root)
    real_root = os.path.realpath(root)
    for current, dirs, files in os.walk(root, followlinks=False):
        for name in [*dirs, *files]:
            path = os.path.join(current, name)
            shown = clean(os.path.relpath(path, root))
            mode = os.lstat(path).st_mode
            if stat.S_ISLNK(mode):
                real = os.path.realpath(path)
                if real != real_root and not real.startswith(real_root + os.sep):
                    raise FetchError(
                        f"{label}: the unpacked folder has a link outside it ({shown})"
                    )
            elif stat.S_ISREG(mode):
                if mode & 0o7000:
                    raise FetchError(f"{label}: the unpacked folder has a set-id file ({shown})")
            elif not stat.S_ISDIR(mode):
                raise FetchError(f"{label}: the unpacked folder has a special file ({shown})")
            elif mode & 0o7000:
                raise FetchError(f"{label}: the unpacked folder has a set-id folder ({shown})")


# --- one staging tree ----------------------------------------------------------------------------

EXISTS_TEXT = "already exists in the image (a file never replaces or merges into what is there)"
STAGING_DIR = "root"


def _stage_destination(root: Path, path: str, label: str) -> Path:
    """Where *path* goes inside the staging *root*, its parent folders made (0755). Refuses a
    parent that is a link or a file, and a path that is there already: an entry never replaces
    or merges into an earlier one."""
    parts = path.strip("/").split("/")
    current = root
    for depth, part in enumerate(parts[:-1], start=1):
        current = current / part
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            current.mkdir(mode=0o755)
            os.chmod(current, 0o755)
            continue
        shown = "/" + "/".join(parts[:depth])
        if stat.S_ISLNK(mode):
            raise FetchError(
                f"{label}: {shown} is a symbolic link; a file is never placed through one"
            )
        if not stat.S_ISDIR(mode):
            raise FetchError(f"{label}: {path} is inside the file {shown}")
    dest = current / parts[-1]
    if os.path.lexists(dest):
        raise FetchError(f"{label}: {path} {EXISTS_TEXT}")
    return dest


_MAX_LINK_HOPS = 40


def _resolve_in_root(root: str, folder: str, target: str) -> str:
    """Where the link *target*, written in the in-image folder *folder*, leads, resolving every
    link on the way with the staging *root* as ``/``: a ``..`` at the top stays at the top, as
    in the image, so staging and image resolve a link identically (``os.path.realpath`` would
    climb out of the staging tree and come back down). Returns the in-image absolute path;
    raises ``FileNotFoundError`` for a component that is not there, ``OSError`` for a loop."""
    stack = [] if target.startswith("/") else [p for p in folder.split("/") if p]
    pending = target.split("/")
    hops = 0
    while pending:
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            if stack:
                stack.pop()
            continue
        candidate = os.path.join(root, *stack, part)
        mode = os.lstat(candidate).st_mode  # FileNotFoundError: dangling
        if stat.S_ISLNK(mode):
            hops += 1
            if hops > _MAX_LINK_HOPS:
                raise OSError("too many links")
            link = os.readlink(candidate)
            if link.startswith("/"):
                stack = []
            pending = link.split("/") + pending
        else:
            stack.append(part)
    return "/" + "/".join(stack)


def verify_staging(root: Path, files: Sequence[Mapping[str, Any]]) -> None:
    """Look at the whole assembled tree once every entry is placed: no parent folder of an
    entry's path is a link, and every link resolves (no dangling one), through the tree as it
    now is, to a place inside the folder of the entry that holds it. A link that looked inside
    its own archive can lead out through what another entry put there."""
    root = Path(root)
    for index, entry in enumerate(files):
        parts = entry["path"].strip("/").split("/")
        current = root
        for depth, part in enumerate(parts[:-1], start=1):
            current = current / part
            if os.path.islink(current):
                raise FetchError(
                    f"files[{index}]: /{'/'.join(parts[:depth])} is a symbolic link; a file is "
                    "never placed through one"
                )
    folders = sorted(
        ((e["path"], i) for i, e in enumerate(files) if e.get("unpack")),
        key=lambda item: len(item[0]),
        reverse=True,
    )
    for current_dir, dirs, names in os.walk(root, followlinks=False):
        for name in [*dirs, *names]:
            path = os.path.join(current_dir, name)
            if not os.path.islink(path):
                continue
            inside = "/" + os.path.relpath(path, root)
            owner = next((f for f in folders if inside.startswith(f[0] + "/")), None)
            if owner is None:
                raise FetchError(f"{clean(inside)} is a link that no entry owns")
            label = f"files[{owner[1]}]"
            raw_target = os.readlink(path)
            target = clean(raw_target)
            folder = posixpath.dirname(inside)
            try:
                resolved = _resolve_in_root(str(root), folder, raw_target)
            except OSError as exc:
                raise FetchError(
                    f"{label}: the link {clean(inside)} -> {target} points to nothing"
                ) from exc
            if resolved != owner[0] and not resolved.startswith(owner[0] + "/"):
                raise FetchError(
                    f"{label}: the link {clean(inside)} -> {target} leads outside its folder "
                    f"{owner[0]} once every entry is in place"
                )


# --- the script ---------------------------------------------------------------------------------


def _fail(token: str, message: str) -> int:
    message = clean(message)
    print(f"ERROR: {message}", flush=True)
    print(f"{token} fileserror {message}", flush=True)
    return 1


def run(spec_path: str | os.PathLike[str], out_dir: str | os.PathLike[str]) -> int:
    """The first build stage's one job. Fetches, verifies and places every file of the spec
    into ONE staging tree, *out_dir*/root, at their final absolute positions and in order, then
    verifies the whole tree (``verify_staging``). Returns the exit code: 0, or 1 after printing
    ``ERROR: <reason>`` and a token-prefixed ``fileserror`` line."""
    try:
        spec = json.loads(Path(spec_path).read_text())
        token = spec["token"]
        if not isinstance(token, str) or not _TOKEN_RE.fullmatch(token):
            raise ValueError("bad token")
        rules = Rules(
            int(spec["rules"]["url_max_chars"]),
            int(spec["rules"]["path_max_chars"]),
            tuple(str(r) for r in spec["rules"]["roots"]),
            str(spec["rules"]["reserved_path"]),
        )
        raw = spec["limits"]
        limits = Limits(
            int(raw["file_max_bytes"]),
            int(raw["total_max_bytes"]),
            int(raw["unpacked_max_bytes"]),
            int(raw["max_members"]),
            float(raw["read_timeout"]),
            int(raw["max_redirects"]),
            int(raw["total_unpacked_max_bytes"]),
        )
        files = spec["files"]
        max_files = int(spec["max_files"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return _fail("0" * 16, f"the files list could not be read ({type(exc).__name__})")
    try:
        check_files(files, max_files=max_files, rules=rules)
    except FileError as exc:
        return _fail(token, f"files[{exc.index}]: {exc}")
    out = Path(out_dir)
    staging = out / STAGING_DIR
    scratch = Path(tempfile.mkdtemp(prefix="collhive-files-"))
    total = 0
    stats = {"bytes": 0}
    try:
        staging.mkdir(parents=True, exist_ok=True, mode=0o755)
        os.chmod(staging, 0o755)
        for index, entry in enumerate(files):
            label = f"files[{index}]"
            download = scratch / str(index)
            try:
                got, size = _download(entry["url"], download, label, limits, total, rules)
                total += size
                if got != entry["sha256"]:
                    raise FetchError(
                        f"{label}: the download's sha256 is {got}, expected {entry['sha256']}"
                    )
                place = _stage_destination(staging, entry["path"], label)
                if entry.get("unpack"):
                    kind = archive_kind(entry["url"]) or ""
                    members = extract_archive(
                        kind,
                        download,
                        place,
                        limits,
                        label=label,
                        strip=int(entry.get("strip_components", 0)),
                        stats=stats,
                    )
                    note = f"unpacked {members} members into {entry['path']}"
                else:
                    shutil.move(str(download), place)
                    os.chmod(place, 0o644)
                    note = f"placed at {entry['path']}"
            except FetchError as exc:
                return _fail(token, str(exc))
            except Exception as exc:  # noqa: BLE001 - one named failure, never a traceback
                return _fail(token, f"{label}: {type(exc).__name__}: {exc}")
            finally:
                download.unlink(missing_ok=True)
            print(
                f"{label}: {file_name(entry['url'])} from {file_host(entry['url'])}, "
                f"{human_bytes(size)}, sha256 verified, {note}",
                flush=True,
            )
            print(f"{token} file {index} {size}", flush=True)
        try:
            verify_staging(staging, files)
        except FetchError as exc:
            return _fail(token, str(exc))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: fetch.py <files.json> <out dir>")
    sys.exit(run(sys.argv[1], sys.argv[2]))
