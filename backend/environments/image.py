"""An environment's image: its hash, tag and Dockerfile.

Pure and database-free, so the sandbox runner (which has no database and
must not import ``backend.db``) and the service layer share one definition:

- ``image_hash`` — a stable hash of the base image plus the SORTED
  packages and the Python / Node.js switches, the sorted
  pip and npm lists and the install-scripts switch. **Tools are excluded**:
  they never change the image, so editing a tool never forces a rebuild. An
  environment with none of the runtime-package fields set hashes exactly as it did
  before them, so no existing image is rebuilt by that change.
  the hash also holds the pinned build-time files (each url,
  sha256, path, unpack and strip_components, in the order they are applied) and the
  digest of the fetch stage; an environment with no files hashes exactly as before.
  It also holds the helper files (each path, the sha256 of its content and its executable flag)
  and the digest of the lines that copy them, only when there are some; a SERVICE image never
  holds them (a service's helpers travel with its code, not in its image).
- ``image_tag`` — ``collhive-env/<environment_id>:<image_hash>``.
- ``build_dockerfile`` — the Dockerfile, generated in memory (the runner
  sends it to Docker as a tar context; it is never written to disk).
- ``definition_fingerprint`` — what a test run tested: the image hash plus
  everything the test exercises (the declared tools and whether ``exec`` is
  on). A changed fingerprint makes the last test result stale.
- ``PACKAGE_NAME_RE`` / ``IMAGE_REFERENCE_RE`` / ``PIP_SPEC_RE`` /
  ``NPM_SPEC_RE`` - the definition rules the admin validation
  (``validation.py``) and the runner's build request both apply.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

from backend.constants import (
    ENVIRONMENT_BUILD_FILES_FETCH_IMAGE,
    ENVIRONMENT_IMAGE_REPOSITORY,
    ENVIRONMENT_LABEL_FILES_STAGE,
    ENVIRONMENT_MAX_FILES,
    SERVICE_MCP_PREFIX,
    WORKSPACE_HELPERS_CONTEXT_DIR,
    WORKSPACE_HELPERS_DIR,
)
from backend.environments import build_files, helper_files
from backend.environments.definition_settings import declaration_hash_part

# Debian Policy §5.6.1 — the same pattern as the packages CHECK. The last
# character is never '-': apt reads "pkg-" as "remove pkg". A trailing '+'
# stays allowed — "g++" is a real package, and apt resolves an exact name
# before reading '+' as its (default) "install" modifier. Applied with
# ``fullmatch`` (never ``match`` with ``$``, which accepts a trailing newline).
PACKAGE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9+.-]*[a-z0-9+.]")

# A container image reference: [registry[:port]/]path[:tag][@sha256:digest].
# Every component — each registry host label, each path component, the tag
# — starts with a letter or digit, so no part can read as an option ("-x").
_HOST_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
IMAGE_REFERENCE_RE = re.compile(
    rf"(?:{_HOST_LABEL}(?:\.{_HOST_LABEL})*(?::[0-9]+)?/)?"
    rf"{_COMPONENT}(?:/{_COMPONENT})*"
    r"(?::[A-Za-z0-9][A-Za-z0-9_.-]{0,127})?"
    r"(?:@sha256:[a-f0-9]{64})?"
)

_HASH_VERSION = 1

# --- pip and npm package specs ----------------------------------------
#
# Strict allowlists, in the PACKAGE_NAME_RE posture: a spec is a package name
# plus an optional version, nothing else. No extras ("pkg[x]"), environment
# markers (";"), URLs, VCS or file specs, paths, "@", whitespace or options:
# an entry can never start with "-", and every entry reaches the build as its
# own argument after "--" in a JSON-form (shell-less) RUN. The patterns are
# written in the syntax both Python's `re` and Postgres' ARE share, so the
# CHECK constraints (migration 0159) apply the very same text.

# An archive or wheel file name is a LOCAL FILE install to pip and to
# npm-package-arg (``foo.zip``, ``foo@x.tgz``), not a registry package: refused
# when a pip name, or an npm name or range, ends in one of these. The check is
# a lookahead at the start of each pattern, case-insensitive, per entry (the
# CHECK joins entries with a space).
_ARCHIVE_EXTENSIONS = ("whl", "zip", "tar", "tgz", "tar.gz", "tar.bz2", "tbz", "tar.xz", "txz")


def _ci(word: str) -> str:
    return "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else re.escape(c) for c in word)


_ARCHIVE = "(?:" + "|".join(_ci(e) for e in _ARCHIVE_EXTENSIONS) + ")"

# PEP 508 name: letters, digits, "." "-" "_", starting and ending alphanumeric.
_PIP_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?"
# A PEP 440 version (or a "1.*" prefix match): letters, digits and . + ! _ * -
_PIP_VERSION = r"[0-9A-Za-z][0-9A-Za-z.+!_*-]{0,63}"
_PIP_CLAUSE = rf"(?:==|!=|<=|>=|~=|<|>){_PIP_VERSION}"
PIP_SPEC_PATTERN = (
    rf"(?![^ ]*\.{_ARCHIVE}(?:[=!<>~, ]|$)){_PIP_NAME}(?:{_PIP_CLAUSE}(?:,{_PIP_CLAUSE}){{0,7}})?"
)
PIP_SPEC_RE = re.compile(PIP_SPEC_PATTERN)

# npm names: lower-case, URL-safe, no leading "." or "_" (npm's own rules),
# optionally scoped; the whole name at most 214 characters (checked in code).
_NPM_PART = r"[a-z0-9](?:[a-z0-9._~-]{0,212}[a-z0-9])?"
_NPM_NAME = rf"(?:@{_NPM_PART}/)?{_NPM_PART}"
# A version, a range without spaces or "||" (">=1.2.0", "^4.17", "~2", "1.x"),
# or a dist-tag ("latest"): never a URL, git or file spec (no ":", "/" or "#").
_NPM_RANGE = r"[0-9A-Za-z^~<>=*][0-9A-Za-z.+^~<>=*-]{0,63}"
NPM_SPEC_PATTERN = rf"(?![^ ]*\.{_ARCHIVE}(?:@| |$)){_NPM_NAME}(?:@{_NPM_RANGE})?"
NPM_SPEC_RE = re.compile(NPM_SPEC_PATTERN)
NPM_NAME_MAX_CHARS = 214

_PIP_NAME_RE = re.compile(_PIP_NAME)


def pip_spec_name(spec: str) -> str:
    """The normalised (PEP 503) project name of a valid pip spec."""
    match = _PIP_NAME_RE.match(spec)
    name = match.group(0) if match else spec
    return re.sub(r"[-_.]+", "-", name).lower()


def npm_spec_name(spec: str) -> str:
    """The package name of a valid npm spec (its optional ``@range`` removed;
    the ``@`` of a scope is not a separator)."""
    at = spec.find("@", 1)
    return spec if at == -1 else spec[:at]


class SpecError(ValueError):
    """A pip/npm list entry is refused. ``index`` is the entry's position,
    ``kind`` is ``invalid`` or ``duplicate``."""

    def __init__(self, kind: str, index: int, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.index = index


def check_pip_specs(specs: Sequence[str]) -> None:
    """Raise ``SpecError`` for the first invalid or duplicated pip entry."""
    seen: set[str] = set()
    for index, spec in enumerate(specs):
        if not isinstance(spec, str) or not PIP_SPEC_RE.fullmatch(spec):
            raise SpecError(
                "invalid",
                index,
                f"{spec!r} is not a pip package: write a name, optionally followed by "
                "version clauses such as 'pandas', 'pandas==2.2.3' or 'pandas>=2,<3' "
                "(no extras, markers, URLs, paths or spaces).",
            )
        name = pip_spec_name(spec)
        if name in seen:
            raise SpecError("duplicate", index, f"The pip package {name!r} is listed twice.")
        seen.add(name)


def check_npm_specs(specs: Sequence[str]) -> None:
    """Raise ``SpecError`` for the first invalid or duplicated npm entry."""
    seen: set[str] = set()
    for index, spec in enumerate(specs):
        if (
            not isinstance(spec, str)
            or not NPM_SPEC_RE.fullmatch(spec)
            or len(npm_spec_name(spec)) > NPM_NAME_MAX_CHARS
        ):
            raise SpecError(
                "invalid",
                index,
                f"{spec!r} is not an npm package: write a lower-case name, optionally "
                "scoped, optionally followed by '@' and a version or range such as "
                "'lodash', 'lodash@4.17.21' or '@types/node@^20' (no URLs, git, file "
                "or path specs, and no spaces).",
            )
        name = npm_spec_name(spec)
        if name in seen:
            raise SpecError("duplicate", index, f"The npm package {name!r} is listed twice.")
        seen.add(name)


# --- the image ------------------------------------------------------------------------

#: What checking each box adds to the apt install:
#: shown to the admin as "added for Python" / "added for Node.js". The CA
#: bundle is listed because `--no-install-recommends` would otherwise leave
#: Node without trust roots for the registry.
PYTHON_PREREQUISITES = ("python3", "python3-venv")
NODE_PREREQUISITES = ("ca-certificates", "nodejs", "npm")
#: What a SERVICE image adds to the apt install, whatever its runtime:
#: ``proxychains4`` routes the service's sockets through the
#: egress proxy, ``util-linux`` supplies ``prlimit`` for its resource limits.
SERVICE_PREREQUISITES = ("proxychains4", "util-linux")

#: Where the build puts the Python venv and the npm global prefix: root-owned
#: and world-readable, on the image's PATH, so the sandbox user (uid 65534,
#: read-only root) can run and import them.
PYTHON_PREFIX = "/opt/collhive/python"
NODE_PREFIX = "/opt/collhive/node"
NODE_MODULES_DIR = f"{NODE_PREFIX}/lib/node_modules"
NPM_CACHE_DIR = "/tmp/collhive-npm-cache"
#: The sandbox's PATH: the language trees first, then the usual system dirs
#: (explicit, never ``:$PATH``, so a base image without a PATH cannot put the
#: working directory on it).
_SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

_LISTING_TOKEN_RE = re.compile(r"[0-9a-f]{16,64}")


def apt_packages(
    packages: Iterable[str],
    *,
    python_enabled: bool = False,
    node_enabled: bool = False,
    service: bool = False,
) -> list[str]:
    """The sorted apt install list: the admin's packages plus the prerequisites
    of every checked box (and, for a service image, ``SERVICE_PREREQUISITES``)."""
    wanted = set(packages)
    if service:
        wanted.update(SERVICE_PREREQUISITES)
    if python_enabled:
        wanted.update(PYTHON_PREREQUISITES)
    if node_enabled:
        wanted.update(NODE_PREREQUISITES)
    return sorted(wanted)


def _digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def image_hash(
    base_image: str,
    packages: Iterable[str],
    *,
    python_enabled: bool = False,
    node_enabled: bool = False,
    pip_packages: Iterable[str] = (),
    npm_packages: Iterable[str] = (),
    allow_install_scripts: bool = False,
    service_runtime_version: int | None = None,
    mcp_program: str | None = None,
    files: Iterable[Mapping[str, Any]] = (),
    helpers: Iterable[Mapping[str, Any]] = (),
    daemons: Iterable[Mapping[str, Any]] | None = None,
    settings: Iterable[Mapping[str, Any]] | None = None,
) -> str:
    """The image's hash: the base image, the sorted packages and the
    Python / Node.js switches, the sorted pip / npm lists and the
    install-scripts switch (64 lower-case hex characters, a valid Docker tag).

    *service_runtime_version* marks a SERVICE image and is the
    shim's version: it joins the payload only when given, so an
    environment's hash is exactly what it was before services existed.

    The runtime-package fields join the payload only when a box is checked; with both
    off nothing of them is installed, so the payload (and hash) is the
    earlier one. The install-scripts switch matters only while a box is
    checked.

    *mcp_program* marks a STDIO MCP service's image: its one pip / npm
    package is installed under ``/opt/collhive/mcp`` (not into the service's own language
    tree) and this bin of it is checked at build. It joins the payload only when given, so
    a code service's and an environment's hashes are exactly what they were."""
    payload: dict[str, Any] = {
        "v": _HASH_VERSION,
        "base_image": base_image,
        "packages": sorted(set(packages)),
    }
    if python_enabled or node_enabled:
        payload["python"] = bool(python_enabled)
        payload["node"] = bool(node_enabled)
        payload["pip"] = sorted(set(pip_packages))
        payload["npm"] = sorted(set(npm_packages))
        payload["scripts"] = bool(allow_install_scripts)
    if service_runtime_version is not None:
        payload["service"] = int(service_runtime_version)
        # The shim's own bytes (and the Dockerfile lines that install them), so
        # an edit to either can never ship without a rebuild, whatever the
        # version number says. A service has exactly one runtime box.
        payload["shim"] = service_shim_digest(
            python_enabled=bool(python_enabled),
            node_enabled=bool(node_enabled),
            stdio_mcp=mcp_program is not None,
        )
    if mcp_program is not None:
        payload["mcp"] = mcp_program
    listed = list(files)
    if listed:
        # The files joined the hash only when there are some, so every image
        # built before them keeps its hash. The stage digest (the script's bytes, the image
        # it runs in and its Dockerfile lines) makes an edit to the fetch code rebuild them.
        payload["files"] = build_files.files_payload(listed)
        payload["files_stage"] = files_stage_digest()
    placed = list(helpers)
    if placed:
        if service_runtime_version is not None:
            raise ValueError("a service image has no helper files (they travel with its code)")
        # Joined only when there are some, so every image built before them keeps its hash. The
        # stage digest (the lines that copy them, the root folder and the modes) makes a change
        # to how they are placed rebuild them.
        payload["helpers"] = helper_files.helpers_payload(placed)
        payload["helpers_stage"] = helpers_stage_digest()
    started = list(daemons or ())
    if started:
        if service_runtime_version is not None:
            raise ValueError("a service's daemons are part of its revision, not its image")
        # A workspace's daemons are not IN the image, but a session starts the daemons of the
        # image it starts on, so a change is a new image (the same build, no new layer). Joined
        # only when there are some, so every image built before them keeps its hash; sorted by
        # name, so listing them in another order is no change.
        payload["daemons"] = sorted(
            (json.loads(json.dumps(d, sort_keys=True)) for d in started), key=lambda d: d["name"]
        )
    declared = declaration_hash_part(list(settings or ()))
    if declared is not None:
        if service_runtime_version is not None:
            raise ValueError("a service's settings are part of its revision, not its image")
        # A workspace's settings are not IN the image, but a session reads the declaration of the
        # image it starts on, so a change is a new image. Joined only when declared, so every
        # image built before settings keeps its hash.
        payload["settings"] = json.loads(declared)
    return _digest(payload)


def definition_image_hash(definition: Any) -> str:
    """``image_hash`` of any object carrying the definition's fields under
    their column names: an ``execution_environments`` row, a ``services`` row
    (whose ``python_enabled`` / ``node_enabled`` / ``service_runtime_version``
    are derived from its runtime), a build row or a claimed job. An object
    without ``service_runtime_version`` is an environment's."""
    return image_hash(
        definition.base_image,
        definition.packages or [],
        python_enabled=bool(definition.python_enabled),
        node_enabled=bool(definition.node_enabled),
        pip_packages=definition.pip_packages or [],
        npm_packages=definition.npm_packages or [],
        allow_install_scripts=bool(definition.allow_install_scripts),
        service_runtime_version=getattr(definition, "service_runtime_version", None),
        mcp_program=getattr(definition, "mcp_program", None),
        files=getattr(definition, "files", None) or (),
        # A service's helpers are not in its image (they are part of its revision's source hash).
        helpers=(
            ()
            if getattr(definition, "service_runtime_version", None) is not None
            else getattr(definition, "helper_files", None) or ()
        ),
        daemons=(
            None
            if getattr(definition, "service_runtime_version", None) is not None
            else getattr(definition, "daemons", None)
        ),
        settings=(
            None
            if getattr(definition, "service_runtime_version", None) is not None
            else getattr(definition, "settings", None)
        ),
    )


def image_tag(environment_id: str, hash_: str) -> str:
    return f"{ENVIRONMENT_IMAGE_REPOSITORY}/{environment_id}:{hash_}"


def _run(*argv: str) -> str:
    """A shell-less (exec form) RUN: every word is one argument, JSON-quoted."""
    return "RUN " + json.dumps(list(argv))


_PY_LISTING = (
    "import glob,importlib.metadata as m\n"
    "for d in m.distributions(path=glob.glob("
    f'"{PYTHON_PREFIX}/lib/python3*/site-packages")):\n'
    ' print("TOKEN pip",d.metadata["Name"],d.version)\n'
)
_NODE_LISTING = (
    'const fs=require("fs"),p=require("path");const root="' + NODE_MODULES_DIR + '";'
    "const names=[];for(const e of fs.readdirSync(root)){"
    'if(e.startsWith("@")){for(const f of fs.readdirSync(p.join(root,e)))names.push(e+"/"+f)}'
    "else names.push(e)}"
    "for(const n of names){try{"
    'const v=JSON.parse(fs.readFileSync(p.join(root,n,"package.json"),"utf8")).version;'
    'console.log("TOKEN npm "+n+" "+v)}catch(e){}}'
)


#: Where the shims live in the repo (a sibling of this package, so the
#: sandbox runner, which runs from the same backend image, finds them) and in
#: the image.
SERVICE_RUNTIME_SOURCE = Path(__file__).resolve().parent.parent / "service_runtime"
SERVICE_RUNTIME_DIR = "/opt/collhive/runtime"
#: The build-context directory the shim files are sent under.
_CONTEXT_RUNTIME = "collhive-runtime"
#: The names a service author's package list can't use: the shim is installed
#: under them after the packages, and would silently replace (or, for Python's
#: ``.pth`` path, be shadowed by) a package of the same name.
RESERVED_PACKAGE_NAME = "collhive"


def _shim_runtime(*, python_enabled: bool, node_enabled: bool) -> str | None:
    if python_enabled == node_enabled:
        return None
    return "python" if python_enabled else "node"


def _shim_components(*, python_enabled: bool, node_enabled: bool, stdio_mcp: bool) -> list[str]:
    """The runtime directories a service image carries: its language's shim, and for a
    stdio MCP service the Python shim (CollHive's bridge reuses its
    document and scrubbing code and runs on it) and the bridge itself."""
    if stdio_mcp:
        return ["python", "mcp"]
    runtime = _shim_runtime(python_enabled=python_enabled, node_enabled=node_enabled)
    return [runtime] if runtime is not None else []


def service_context_files(
    *, python_enabled: bool, node_enabled: bool, stdio_mcp: bool = False
) -> dict[str, bytes]:
    """The shim files of a service's runtime (and only that runtime), keyed by
    their path in the build context, sorted. Read from the package at build
    time. A stdio MCP service gets the Python shim and the bridge."""
    files: dict[str, bytes] = {}
    for component in _shim_components(
        python_enabled=python_enabled, node_enabled=node_enabled, stdio_mcp=stdio_mcp
    ):
        root = SERVICE_RUNTIME_SOURCE / component
        found = {
            f"{_CONTEXT_RUNTIME}/{component}/{relative.as_posix()}": path.read_bytes()
            for path, relative in _shim_paths(root)
        }
        if not found:
            raise RuntimeError(f"the {component} service shim is missing from {root}")
        files.update(found)
    return files


def _shim_paths(root: Path) -> list[tuple[Path, Path]]:
    """The shim files under *root* (sorted) as (path, path relative to root)."""
    found = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if not path.is_file() or "__pycache__" in relative.parts or path.suffix == ".pyc":
            continue
        found.append((path, relative))
    return found


def service_shim_lines(
    *, python_enabled: bool, node_enabled: bool, stdio_mcp: bool = False
) -> list[str]:
    """The Dockerfile lines that put CollHive's runtime shim into a SERVICE image
    for the service's one runtime; they run before the final
     ``chmod`` so the files are root-owned and world-readable like the rest of
     ``/opt/collhive``. The files themselves arrive in the build context
     (``service_context_files``).

     Python: the files go to ``/opt/collhive/runtime/python`` and a ``.pth`` file
     in the venv's site-packages puts that directory on ``sys.path``. A ``.pth``
     (not ``PYTHONPATH``) because it survives ``python -I`` / ``-E`` and a
     scrubbed environment, and needs no ``ENV`` the runner could drop.

     Node: ``list.mjs``, ``run.mjs`` and ``tools.mjs`` go to
     ``/opt/collhive/runtime/node`` and the ``collhive`` package into the global
     ``node_modules``, which the ``/node_modules`` symlink already makes
     resolvable by ES-module ``import`` from ``/work``.

     A stdio MCP service gets the Python lines plus its bridge in
     ``/opt/collhive/runtime/mcp``."""
    if stdio_mcp:
        return [
            *service_shim_lines(python_enabled=True, node_enabled=False),
            f"COPY {_CONTEXT_RUNTIME}/mcp/ {SERVICE_RUNTIME_DIR}/mcp/",
        ]
    runtime = _shim_runtime(python_enabled=python_enabled, node_enabled=node_enabled)
    if runtime == "python":
        return [
            f"COPY {_CONTEXT_RUNTIME}/python/ {SERVICE_RUNTIME_DIR}/python/",
            _run(
                f"{PYTHON_PREFIX}/bin/python",
                "-c",
                "import site,pathlib;pathlib.Path(site.getsitepackages()[0],"
                f'"collhive-runtime.pth").write_text("import sys; sys.path.insert(0, '
                f"'{SERVICE_RUNTIME_DIR}/python')\\n\")",
            ),
        ]
    if runtime == "node":
        return [
            *(
                f"COPY {_CONTEXT_RUNTIME}/node/{name} {SERVICE_RUNTIME_DIR}/node/{name}"
                for name in ("list.mjs", "run.mjs", "tools.mjs")
            ),
            f"COPY {_CONTEXT_RUNTIME}/node/collhive/ {NODE_MODULES_DIR}/collhive/",
        ]
    return []


_SHIM_DIGESTS: dict[tuple, str] = {}


def service_shim_digest(
    *, python_enabled: bool, node_enabled: bool, stdio_mcp: bool = False
) -> str:
    """A sha256 over the runtime's shim files (path and bytes) and the
    Dockerfile lines that install them.

    Computed on every manifest/hash path, so memoised per process, keyed by
    the files' paths, sizes and modification times and by the lines: an edit
    to a shim file changes its key, so the digest follows the edit without
    re-reading the unchanged files each time."""
    components = _shim_components(
        python_enabled=python_enabled, node_enabled=node_enabled, stdio_mcp=stdio_mcp
    )
    lines = service_shim_lines(
        python_enabled=python_enabled, node_enabled=node_enabled, stdio_mcp=stdio_mcp
    )
    key: tuple | None = None
    if components:
        try:
            key = (
                tuple(components),
                tuple(
                    (str(path), path.stat().st_mtime_ns, path.stat().st_size)
                    for component in components
                    for path, _ in _shim_paths(SERVICE_RUNTIME_SOURCE / component)
                ),
                tuple(lines),
            )
        except OSError:
            key = None
    if key is not None and key in _SHIM_DIGESTS:
        return _SHIM_DIGESTS[key]
    h = hashlib.sha256()
    parts = [
        *(
            (name.encode(), content)
            for name, content in service_context_files(
                python_enabled=python_enabled, node_enabled=node_enabled, stdio_mcp=stdio_mcp
            ).items()
        ),
        (b"lines", "\n".join(lines).encode()),
    ]
    for name, content in parts:
        h.update(len(name).to_bytes(4, "big") + name + len(content).to_bytes(8, "big") + content)
    digest = h.hexdigest()
    if key is not None:
        _SHIM_DIGESTS[key] = digest
    return digest


def listing_runs(
    token: str, *, python_enabled: bool, node_enabled: bool, service: bool = False
) -> list[str]:
    """The build's listing steps: print one line per installed package,
    ``<token> pip <name> <version>`` / ``<token> npm <name> <version>``.

    They run BEFORE ``ENV PATH`` is set, by absolute system paths
    (``/usr/bin/python3 -I -S``, ``/usr/bin/node``), with no shell, and read the
    packages' metadata files (``importlib.metadata`` over the venv's
    site-packages; each ``package.json``) instead of running anything the
    installed packages put on the path: a console script or npm ``bin`` called
    ``sed`` / ``node``, or a ``.pth`` file run by ``pip freeze``, cannot reach
    them. The token is random per build and appears only here, so output of an
    earlier step cannot carry it; the strict name / version patterns and the
    entry cap (``install_output``) bound what a package's metadata can inject."""
    runs = []
    if python_enabled:
        runs.append(_run("/usr/bin/python3", "-I", "-S", "-c", _PY_LISTING.replace("TOKEN", token)))
    if node_enabled:
        listing = _NODE_LISTING.replace("TOKEN", token)
        if service:  # the shim's own package is not one the admin installed
            listing = listing.replace(
                "for(const n of names){try{",
                f'for(const n of names){{if(n==="{RESERVED_PACKAGE_NAME}")continue;try{{',
            )
        runs.append(_run("/usr/bin/node", "-e", listing))
    return runs


# --- pinned build-time files ------------------------------------------------------

#: The first build stage, which fetches and unpacks the files; the final image only
#: ``COPY --from``s its results. Its context directory holds CollHive's own script and the list.
FILES_STAGE = "collhive-files"
FILES_CONTEXT_DIR = "collhive-files"
FILES_OUT = "/out"


def files_stage_lines(token: str | None = None) -> list[str]:
    """The Dockerfile lines of the fetch stage. It runs CollHive's script (``build_files``) from
    the build context, never anything a definition names, in the pinned
    ``ENVIRONMENT_BUILD_FILES_FETCH_IMAGE``. Nothing of it reaches the final image.

    With *token* (the build's random token) every image of the stage carries it as a label (set
    right after the ``FROM``, so even the images of a stage that failed part way have it), so
    the runner can remove the stage's images - the last one holds the downloads and stays on the
    daemon, untagged, once the build ends - and only those."""
    ctx = FILES_CONTEXT_DIR
    return [
        f"FROM {ENVIRONMENT_BUILD_FILES_FETCH_IMAGE} AS {FILES_STAGE}",
        *([f"LABEL {ENVIRONMENT_LABEL_FILES_STAGE}={token}"] if token else []),
        "COPY " + json.dumps([f"{ctx}/fetch.py", f"{ctx}/files.json", f"/{ctx}/"]),
        _run("python3", "-I", f"/{ctx}/fetch.py", f"/{ctx}/files.json", FILES_OUT),
    ]


_FILES_GUARD = (
    't="$1"; shift; '
    'fail() { echo "ERROR: $2"; echo "$1 fileserror $2"; exit 1; }; '
    'while [ "$#" -gt 1 ]; do '
    'i="$1"; p="$2"; shift 2; '
    'if [ -e "$p" ] || [ -L "$p" ]; then '
    'fail "$t" "files[$i]: $p already exists in the image '
    '(a file never replaces or merges into what is there)"; fi; '
    'd="$p"; '
    'while d="${d%/*}"; [ -n "$d" ]; do '
    'if [ -L "$d" ]; then '
    'fail "$t" "files[$i]: $d is a symbolic link in the image; a file is never placed '
    'through one"; fi; '
    "done; "
    "done"
)


def files_copy_lines(files: Sequence[Mapping[str, Any]], token: str | None = None) -> list[str]:
    """The final image's lines that take the fetch stage's results. They come LAST in the
    Dockerfile, after apt, pip and npm, so no step of CollHive's runs after a definition's files
    have landed.

    One constant shell step first: for every entry's path, in order, it refuses when the path
    exists or is a link in the image (the base image or an apt package may own it) and when any
    of its parent folders is a link, naming the entry. The entries' numbers and paths are its
    arguments (and the build's *token*, so the runner can read its failure); the script never
    contains one. Then one ``COPY`` per TOP-LEVEL entry (one not inside an earlier archive's
    folder, which already holds it) from its place in the staging tree to its path: copying
    the whole tree onto ``/`` would rewrite the mode and owner of folders the image already
    has. The fetch stage already placed every entry at its final absolute path, in order,
    checked collisions between entries and verified that no link leads out of its entry's
    folder, so a later entry can never be written through a link an earlier one made. A COPY gives
    root ownership, and the stage set the modes (0644; 0755 for folders and the executables of
    an unpacked archive)."""
    if not files:
        return []
    arguments = [part for i, e in enumerate(files) for part in (str(i), e["path"])]
    lines = [_run("/bin/sh", "-c", _FILES_GUARD, "sh", token or "-", *arguments)]
    for index, entry in enumerate(files):
        # An entry inside an earlier archive's folder is already in that archive's staged tree.
        if any(
            earlier.get("unpack") and entry["path"].startswith(earlier["path"] + "/")
            for earlier in files[:index]
        ):
            continue
        slash = "/" if entry.get("unpack") else ""
        source = f"{FILES_OUT}/{build_files.STAGING_DIR}{entry['path']}{slash}"
        lines.append(
            f"COPY --from={FILES_STAGE} " + json.dumps([source, f"{entry['path']}{slash}"])
        )
    return lines


@lru_cache(maxsize=1)
def files_stage_digest() -> str:
    """A digest of the fetch stage: its image, its Dockerfile lines and the script's bytes."""
    return _digest(
        {
            "image": ENVIRONMENT_BUILD_FILES_FETCH_IMAGE,
            "lines": files_stage_lines("0" * 32),
            "guard": _FILES_GUARD,
            "script": build_files.script_digest(),
        }
    )


# --- helper files -----------------------------------------------------------------


def helpers_copy_lines(helpers: Sequence[Mapping[str, Any]]) -> list[str]:
    """The Dockerfile line that places the helper files: the context's ``collhive-helpers``
    folder, whole, at ``/opt/collhive/definition``. ``COPY`` makes everything root-owned and keeps
    the modes the context carries (``helper_context_files``); nothing runs afterwards, and no
    command from a definition ever runs. Empty with no helpers."""
    if not helpers:
        return []
    return [
        "COPY " + json.dumps([f"{WORKSPACE_HELPERS_CONTEXT_DIR}/", f"{WORKSPACE_HELPERS_DIR}/"])
    ]


@lru_cache(maxsize=1)
def helpers_stage_digest() -> str:
    """A digest of how helpers are placed: the copy line, the folder and the two modes."""
    return _digest(
        {
            "lines": helpers_copy_lines([{}]),
            "dir": WORKSPACE_HELPERS_DIR,
            "modes": [HELPER_FILE_MODE, HELPER_EXECUTABLE_MODE, HELPER_DIR_MODE],
        }
    )


#: The modes of a placed helper file (read-only; read-only and executable) and of its folders.
HELPER_FILE_MODE = 0o444
HELPER_EXECUTABLE_MODE = 0o555
HELPER_DIR_MODE = 0o755


def helper_context_files(helpers: Sequence[Mapping[str, Any]]) -> dict[str, bytes]:
    """The helper files as the build context carries them, keyed by path in the context
    (``collhive-helpers/<path>``). Empty with no helpers."""
    return {
        f"{WORKSPACE_HELPERS_CONTEXT_DIR}/{h['path']}": str(h["content"]).encode("utf-8")
        for h in helpers
    }


def helper_context_modes(helpers: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """The tar mode of each entry ``helper_context_files`` adds, and of every folder above them
    (keyed like the files; a folder's key ends in ``/``)."""
    modes: dict[str, int] = {}
    for h in helpers:
        key = f"{WORKSPACE_HELPERS_CONTEXT_DIR}/{h['path']}"
        modes[key] = HELPER_EXECUTABLE_MODE if h.get("executable") else HELPER_FILE_MODE
        parts = key.split("/")
        for i in range(1, len(parts)):
            modes["/".join(parts[:i]) + "/"] = HELPER_DIR_MODE
    return modes


def build_context_files(files: Sequence[Mapping[str, Any]], token: str) -> dict[str, bytes]:
    """What the fetch stage needs in the build context, keyed by path: CollHive's script and the
    list (with the build's token and the caps). Empty when there are no files."""
    if not files:
        return {}
    return {
        f"{FILES_CONTEXT_DIR}/fetch.py": build_files.script_bytes(),
        f"{FILES_CONTEXT_DIR}/files.json": build_files.build_spec(files, token),
    }


def build_dockerfile(
    base_image: str,
    packages: Sequence[str],
    *,
    python_enabled: bool = False,
    node_enabled: bool = False,
    pip_packages: Sequence[str] = (),
    npm_packages: Sequence[str] = (),
    allow_install_scripts: bool = False,
    listing_token: str | None = None,
    service: bool = False,
    mcp_program: str | None = None,
    files: Sequence[Mapping[str, Any]] = (),
    helpers: Sequence[Mapping[str, Any]] = (),
) -> str:
    """The Dockerfile of an environment's image (or, with *service*, of a
    service's: the same build plus ``SERVICE_PREREQUISITES`` and the shim hook
    ``service_shim_lines``; the caller passes the runtime as the one box).

    ``FROM`` the base image, then one ``RUN`` installing the packages (and
    the prerequisites of a checked Python / Node.js box) with
    ``--no-install-recommends``, each its own word after ``--`` (so none can
    read as an option), and the apt lists removed. Nothing to install: ``FROM``
    alone (the image is the base, labelled). Nothing for ``/work`` or
    ``/tmp``: the runner mounts both as tmpfs when it creates a sandbox.

    Python: a venv at ``/opt/collhive/python`` with the pip list
    installed into it - wheels only (``--only-binary :all:``) unless
    *allow_install_scripts*. Node.js: ``npm install --global --prefix
    /opt/collhive/node`` - ``--ignore-scripts`` unless *allow_install_scripts*.
    Both trees are root-owned and world-readable, ``PATH`` / ``NODE_PATH``
    point at them, and a ``/node_modules`` symlink makes ES-module ``import``
    (which ignores ``NODE_PATH``) resolve for a script anywhere under ``/work``.
    Every pip / npm step is a shell-less JSON-form ``RUN`` with the specs as
    separate arguments after ``--``.

    *listing_token* (the runner passes a random one per build) adds a last
    step printing the installed versions, ``<token> pip|npm <name> <version>``
    per line, for ``install_output.InstalledCollector``.

    *mcp_program* builds a STDIO MCP service's image: the one pip or
    npm package is installed under ``/opt/collhive/mcp`` (a venv with bytecode compiled, or
    an npm global prefix, scripts off unless allowed) instead of the service's own
    language tree, Python is always present for CollHive's bridge (Node only for an npm
    package), and a build step checks *mcp_program* is one of that package's own bins and
    prints its absolute path under the listing token (``mcp_bin_check_run``).

    *files* are pinned build-time files: a first stage (``files_stage_lines``)
    fetches, verifies and unpacks them with CollHive's own script, and the final image takes
    only the results with ``COPY --from`` (``files_copy_lines``), so no fetching tool or
    leftover is in it. The build context must carry ``build_context_files``. A service image
    may have them (a stdio MCP service's, whose one package is its whole image, may not); they
    land after the shim and everything else, so nothing runs after them.

    *helpers* are the workspace's helper files: one last ``COPY`` of the build context's
    ``collhive-helpers`` folder to ``/opt/collhive/definition`` (``helpers_copy_lines``), whose
    modes (0444, or 0555 when executable) and root ownership come from the context
    (``helper_context_files``). A service image has none.

    The caller validated every value (``IMAGE_REFERENCE_RE``,
    ``PACKAGE_NAME_RE``, ``PIP_SPEC_RE``, ``NPM_SPEC_RE``); this re-checks
    them, since a value reaching the Dockerfile unchecked would be a shell
    injection inside the build.
    """
    if files and mcp_program is not None:
        raise ValueError("a stdio MCP service image has no build-time files")
    if helpers and (service or mcp_program is not None):
        raise ValueError("a service image has no helper files (they travel with its code)")
    try:
        helper_files.check_helpers(helpers)
    except helper_files.HelperFileError as exc:
        raise ValueError(str(exc)) from exc
    try:
        build_files.check_files(files, max_files=ENVIRONMENT_MAX_FILES)
    except build_files.FileError as exc:
        raise ValueError(f"files[{exc.index}]: {exc}") from exc
    if mcp_program is not None:
        return _mcp_dockerfile(
            base_image,
            packages,
            python_enabled=python_enabled,
            node_enabled=node_enabled,
            pip_packages=pip_packages,
            npm_packages=npm_packages,
            allow_install_scripts=allow_install_scripts,
            listing_token=listing_token,
            service=service,
            mcp_program=mcp_program,
        )
    if not IMAGE_REFERENCE_RE.fullmatch(base_image):
        raise ValueError(f"{base_image!r} is not a container image reference")
    for package in packages:
        if not PACKAGE_NAME_RE.fullmatch(package):
            raise ValueError(f"{package!r} is not a Debian package name")
    if pip_packages and not python_enabled:
        raise ValueError("pip packages need Python to be enabled")
    if npm_packages and not node_enabled:
        raise ValueError("npm packages need Node.js to be enabled")
    try:
        check_pip_specs(pip_packages)
        check_npm_specs(npm_packages)
    except SpecError as exc:
        raise ValueError(str(exc)) from exc
    if service and (
        any(pip_spec_name(p) == RESERVED_PACKAGE_NAME for p in pip_packages)
        or any(npm_spec_name(p) == RESERVED_PACKAGE_NAME for p in npm_packages)
    ):
        raise ValueError(f"{RESERVED_PACKAGE_NAME!r} is reserved for CollHive's service runtime")
    if listing_token is not None and not _LISTING_TOKEN_RE.fullmatch(listing_token):
        raise ValueError("the listing token is 16 to 64 lower-case hex characters")

    lines = [
        *(files_stage_lines(listing_token) if files else []),
        f"FROM {base_image}",
    ]
    to_install = apt_packages(
        packages, python_enabled=python_enabled, node_enabled=node_enabled, service=service
    )
    if to_install:
        lines.append(
            "RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y "
            f"--no-install-recommends -- {' '.join(to_install)} "
            "&& rm -rf /var/lib/apt/lists/*"
        )
    path_dirs: list[str] = []
    if python_enabled:
        lines.append(_run("python3", "-m", "venv", PYTHON_PREFIX))
        if pip_packages:
            install = [
                f"{PYTHON_PREFIX}/bin/pip",
                "install",
                "--no-cache-dir",
                "--disable-pip-version-check",
            ]
            if not allow_install_scripts:
                install += ["--only-binary", ":all:"]
            lines.append(_run(*install, "--", *sorted(set(pip_packages))))
        path_dirs.append(f"{PYTHON_PREFIX}/bin")
    if node_enabled:
        lines.append(_run("mkdir", "-p", f"{NODE_PREFIX}/bin", NODE_MODULES_DIR))
        if npm_packages:
            flags = (
                f"--global --prefix {NODE_PREFIX} --cache {NPM_CACHE_DIR} "
                "--no-audit --no-fund --no-update-notifier"
            )
            if not allow_install_scripts:
                flags += " --ignore-scripts"
            # The shell only runs this constant script (so the cache is removed
            # in the SAME layer); the specs are positional arguments ("$@"),
            # never read as shell.
            script = (
                f'npm install {flags} -- "$@"; rc=$?; rm -rf {NPM_CACHE_DIR} /root/.npm; exit $rc'
            )
            lines.append(_run("/bin/sh", "-c", script, "sh", *sorted(set(npm_packages))))
        lines.append(_run("ln", "-sfnT", NODE_MODULES_DIR, "/node_modules"))
        path_dirs.append(f"{NODE_PREFIX}/bin")
    if python_enabled or node_enabled:
        if service:
            lines.extend(
                service_shim_lines(python_enabled=python_enabled, node_enabled=node_enabled)
            )
        lines.append(_run("chmod", "-R", "a+rX,go-w", "/opt/collhive"))
        # The listing runs before PATH changes (see `listing_runs`).
        if listing_token is not None:
            lines.extend(
                listing_runs(
                    listing_token,
                    python_enabled=python_enabled,
                    node_enabled=node_enabled,
                    service=service,
                )
            )
        lines.append(f"ENV PATH={':'.join([*path_dirs, _SYSTEM_PATH])}")
        if node_enabled:
            lines.append(f"ENV NODE_PATH={NODE_MODULES_DIR}")
    # The pinned files land last: nothing of CollHive's runs after them.
    lines.extend(files_copy_lines(files, listing_token))
    lines.extend(helpers_copy_lines(helpers))
    return "\n".join(lines) + "\n"


# --- a stdio MCP service's image ---------------------------------------------

_MCP_PROGRAM_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}")

#: Run at build, by absolute system python (``-I -S``, before PATH changes): is the program
#: one of the installed package's own bins (npm's ``package.json`` ``bin``; pip's
#: ``RECORD`` files under ``bin/`` and its console / gui scripts)? Prints the program's
#: absolute path under the build's token for ``InstalledCollector``, or a line starting
#: ``MCP_BIN_ERROR:`` (``describe_install_failure`` shows it) and fails the build.
#: argv: program, ecosystem, package name, spec, token.
_MCP_BIN_CHECK = r"""
import glob, json, os, sys
import importlib.metadata as m
program, ecosystem, name, spec, token = sys.argv[1:6]
prefix = "PREFIX"
def fail(message):
    print("MCP_BIN_ERROR: " + message)
    sys.exit(1)
bins = set()
if ecosystem == "npm":
    try:
        with open(prefix + "/lib/node_modules/" + name + "/package.json", encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        fail(spec + " is not installed")
    declared = meta.get("bin")
    if isinstance(declared, str):
        bins.add(name.split("/")[-1])
    elif isinstance(declared, dict):
        bins.update(k for k in declared if isinstance(k, str))
else:
    roots = glob.glob(prefix + "/lib/python3*/site-packages")
    found = list(m.Distribution.discover(name=name, path=roots))
    if not found:
        fail(spec + " is not installed")
    for entry in found[0].files or []:
        parts = str(entry).replace(chr(92), "/").split("/")
        if len(parts) >= 2 and parts[0] == ".." and parts[-2] == "bin":
            bins.add(parts[-1])
    for point in found[0].entry_points:
        if point.group in ("console_scripts", "gui_scripts"):
            bins.add(point.name)
if program not in bins:
    known = ", ".join(sorted(bins)) or "none"
    fail(repr(program) + " is not a bin of " + spec + "; its bins: " + known)
path = prefix + "/bin/" + program
if not os.path.isfile(path) or not os.access(path, os.X_OK):
    fail(path + " was not created by the install (" + spec + ")")
if token:
    print(token + " mcpbin " + path)
""".replace("PREFIX", SERVICE_MCP_PREFIX)


def mcp_bin_check_run(program: str, ecosystem: str, spec: str, token: str | None) -> str:
    """The Dockerfile step that checks *program* against the installed package."""
    name = npm_spec_name(spec) if ecosystem == "npm" else pip_spec_name(spec)
    return _run(
        "/usr/bin/python3",
        "-I",
        "-S",
        "-c",
        _MCP_BIN_CHECK,
        program,
        ecosystem,
        name,
        spec,
        token or "",
    )


_MCP_PY_LISTING = _PY_LISTING.replace(f"{PYTHON_PREFIX}/lib", f"{SERVICE_MCP_PREFIX}/lib")
_MCP_NODE_LISTING = _NODE_LISTING.replace(
    NODE_MODULES_DIR, f"{SERVICE_MCP_PREFIX}/lib/node_modules"
)


def _mcp_dockerfile(
    base_image: str,
    packages: Sequence[str],
    *,
    python_enabled: bool,
    node_enabled: bool,
    pip_packages: Sequence[str],
    npm_packages: Sequence[str],
    allow_install_scripts: bool,
    listing_token: str | None,
    service: bool,
    mcp_program: str,
) -> str:
    if not service:
        raise ValueError("an MCP program belongs to a service image")
    if not _MCP_PROGRAM_RE.fullmatch(mcp_program):
        raise ValueError(f"{mcp_program!r} is not a plain program name")
    if not IMAGE_REFERENCE_RE.fullmatch(base_image):
        raise ValueError(f"{base_image!r} is not a container image reference")
    for package in packages:
        if not PACKAGE_NAME_RE.fullmatch(package):
            raise ValueError(f"{package!r} is not a Debian package name")
    if len(pip_packages) + len(npm_packages) != 1:
        raise ValueError("a stdio MCP service installs exactly one package: pip or npm")
    if not python_enabled:
        raise ValueError("a stdio MCP service needs Python (CollHive's bridge runs on it)")
    if bool(npm_packages) != bool(node_enabled):
        raise ValueError("Node.js is enabled exactly for an npm package")
    try:
        check_pip_specs(pip_packages)
        check_npm_specs(npm_packages)
    except SpecError as exc:
        raise ValueError(str(exc)) from exc
    if any(pip_spec_name(p) == RESERVED_PACKAGE_NAME for p in pip_packages) or any(
        npm_spec_name(p) == RESERVED_PACKAGE_NAME for p in npm_packages
    ):
        raise ValueError(f"{RESERVED_PACKAGE_NAME!r} is reserved for CollHive's service runtime")
    if listing_token is not None and not _LISTING_TOKEN_RE.fullmatch(listing_token):
        raise ValueError("the listing token is 16 to 64 lower-case hex characters")

    lines = [f"FROM {base_image}"]
    to_install = apt_packages(
        packages, python_enabled=True, node_enabled=node_enabled, service=True
    )
    lines.append(
        "RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y "
        f"--no-install-recommends -- {' '.join(to_install)} "
        "&& rm -rf /var/lib/apt/lists/*"
    )
    # CollHive's own Python (the bridge and the shim): an empty venv.
    lines.append(_run("python3", "-m", "venv", PYTHON_PREFIX))
    if pip_packages:
        spec = pip_packages[0]
        lines.append(_run("python3", "-m", "venv", SERVICE_MCP_PREFIX))
        install = [
            f"{SERVICE_MCP_PREFIX}/bin/pip",
            "install",
            "--no-cache-dir",
            "--disable-pip-version-check",
        ]
        if not allow_install_scripts:
            install += ["--only-binary", ":all:"]
        lines.append(_run(*install, "--", spec))
        # Bytecode compiled now, so a call (a fresh process, a read-only tree) does not
        # compile it again; a file that cannot be compiled never fails the build.
        lines.append(
            _run(
                "/bin/sh",
                "-c",
                f"{SERVICE_MCP_PREFIX}/bin/python -m compileall -q -j 0 {SERVICE_MCP_PREFIX}/lib "
                ">/dev/null 2>&1; exit 0",
            )
        )
        ecosystem = "pip"
    else:
        spec = npm_packages[0]
        lines.append(
            _run(
                "mkdir", "-p", f"{SERVICE_MCP_PREFIX}/bin", f"{SERVICE_MCP_PREFIX}/lib/node_modules"
            )
        )
        flags = (
            f"--global --prefix {SERVICE_MCP_PREFIX} --cache {NPM_CACHE_DIR} "
            "--no-audit --no-fund --no-update-notifier"
        )
        if not allow_install_scripts:
            flags += " --ignore-scripts"
        script = f'npm install {flags} -- "$@"; rc=$?; rm -rf {NPM_CACHE_DIR} /root/.npm; exit $rc'
        lines.append(_run("/bin/sh", "-c", script, "sh", spec))
        ecosystem = "npm"
    lines.extend(service_shim_lines(python_enabled=True, node_enabled=node_enabled, stdio_mcp=True))
    lines.append(_run("chmod", "-R", "a+rX,go-w", "/opt/collhive"))
    # The check and the listing run before PATH changes (see `listing_runs`).
    lines.append(mcp_bin_check_run(mcp_program, ecosystem, spec, listing_token))
    if listing_token is not None:
        listing = _MCP_PY_LISTING if ecosystem == "pip" else _MCP_NODE_LISTING
        binary = (
            ("/usr/bin/python3", "-I", "-S", "-c")
            if ecosystem == "pip"
            else ("/usr/bin/node", "-e")
        )
        lines.append(_run(*binary, listing.replace("TOKEN", listing_token)))
    lines.append(f"ENV PATH={PYTHON_PREFIX}/bin:{_SYSTEM_PATH}")
    return "\n".join(lines) + "\n"


def definition_fingerprint(
    *, image_hash_: str, exec_tool_enabled: bool, tools: Iterable[Any]
) -> str:
    """What one test run covered: the image and every declared tool (by its
    full definition, in order), plus whether the ``exec`` built-in is on.
    *tools* are objects with the ``environment_tools`` attributes."""
    return _digest(
        {
            "v": _HASH_VERSION,
            "image_hash": image_hash_,
            "exec_tool_enabled": bool(exec_tool_enabled),
            "tools": [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.input_schema,
                    "argv_template": list(t.argv_template),
                    "timeout_seconds": t.timeout_seconds,
                    "read_only": bool(t.read_only),
                    "destructive": bool(t.destructive),
                }
                for t in tools
            ],
        }
    )
