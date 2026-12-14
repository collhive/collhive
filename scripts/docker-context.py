#!/usr/bin/env python3
"""Simulate the Docker build context.

On a machine without Docker there is no way to run a real `docker build`
and see what it actually sends as context. This script
re-implements moby/patternmatcher's actual matching algorithm (the one
BuildKit's `fsutil` walker uses) rather than a generic gitignore-alike:

  * A pattern is compiled to a single anchored regex over the whole
    relative path (`**` -> zero-or-more full path segments, `*` -> any run
    of non-`/` characters within one segment, `?` -> one non-`/`
    character) — so a pattern with no `**` is anchored to the number of
    path components it was written with (`*.md` matches only a root-level
    file; `**/*.md` matches at any depth).
  * Exclusion is decided by `MatchesOrParentMatches`: walk every pattern in
    file order, test it against the path itself *and* each of the path's
    parent-directory prefixes, and if either matches, set
    `matched = not negated` (last matching pattern wins). Unlike
    `.gitignore`, this means a later `!`-negated pattern CAN re-include a
    file below an ancestor directory an earlier pattern excluded — e.g.
    `docs/` then `!docs/keep.md` re-includes `docs/keep.md` (verified against moby's Go source,
    which has no
    "parent already excluded blocks re-inclusion" special case at all).

It answers, without Docker, the two questions a real build would show:

  1. Given the current `.dockerignore`, what would be sent as build
     context — file count and total size? (`--totals`, the default)
  2. For each Dockerfile, does every `COPY <src>` (non `--from=`) source
     still exist inside that context, and does everything the two Next.js
     builder stages actually *reach* — starting from the real Next.js
     entry points and following the same relative-import graph the
     bundler would — survive the `.dockerignore` unscathed? (`--check`,
     the default). This deliberately does NOT pre-filter candidate files
     by name (`*.test.*`, `*.spec.*`, `e2e`, `*.md`, …) before deciding
     what's required — an earlier version
     did exactly that, which made it structurally unable to notice that
     one of its own new `.dockerignore` patterns had excluded a file a
     real (non-test) module actually imports. Those name patterns are
     used only to pick *starting points* (a `*.spec.ts` file is not itself
     an unconditional Next.js entry point); anything reached from a
     starting point by import, of any name, is required and checked.

Usage:
    python scripts/docker-context.py                       # totals + check
    python scripts/docker-context.py --totals
    python scripts/docker-context.py --check
    python scripts/docker-context.py --dockerignore /tmp/old.dockerignore --totals --label master
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import posixpath
import re
import sys
from pathlib import Path

DEFAULT_DOCKERFILES = [
    "backend/Dockerfile",
    "apps/admin/Dockerfile",
    "apps/web/Dockerfile",
]

# apps/<app> whose Dockerfile builder stage runs `next build` and therefore
# needs apps/<app>/** + packages/** (see BUILDER_APPS below).
BUILDER_APPS = ["admin", "web"]

# Directories that are never a real build input for anything in this repo
# and would make the builder-input walk slow for no reason (node_modules
# under apps/*/packages/* is never committed content, just installed
# deps — walking it teaches us nothing about the git-tracked source tree
# `next build` traces).
_SKIP_DIRS = {"node_modules", ".next", ".turbo", "dist", "coverage", ".git"}

# Extensions a relative import's resolved target may carry, tried in this
# order when the specifier itself has none (`import x from "./y"` — the
# overwhelmingly common TS/JS style).
_SOURCE_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_RESOLVE_EXTS = _SOURCE_EXTS + (".json", ".css", ".scss")

# A relative-import specifier: after one of these keywords, a quoted string
# starting with "./" or "../". Deliberately simple (no real JS/TS parser) —
# good enough to catch the case this check exists for (a real module
# importing a sibling file), not a substitute for `next build` itself.
_IMPORT_RE = re.compile(r"""\b(?:import|from|require)\b[^'"\n]*?['"](\.\.?/[^'"]+)['"]""")


def repo_root() -> Path:
    here = Path(__file__).resolve()
    return here.parent.parent


# ---------------------------------------------------------------------------
# .dockerignore matching (moby/patternmatcher semantics — see module
# docstring)
# ---------------------------------------------------------------------------

_REGEX_META = set(".^$+{}()|\\")


def _translate_pattern(cleaned: str) -> str:
    """Character-scan translator mirroring moby/patternmatcher's compile():
    a literal '**' becomes '(.*/)?' (zero or more full path segments,
    including the trailing '/'), or '.*' if it's the last thing in the
    pattern; a lone '*' becomes '[^/]*' (confined to one segment); '?'
    becomes '[^/]'; everything else is a literal (regex metacharacters
    escaped). The whole pattern is anchored with ^...$ — moby compiles one
    regex per pattern and matches it against the WHOLE path, not per path
    component."""
    out = ["^"]
    i, n = 0, len(cleaned)
    while i < n:
        ch = cleaned[i]
        if ch == "*":
            if i + 1 < n and cleaned[i + 1] == "*":
                i += 1
                if i + 1 < n and cleaned[i + 1] == "/":
                    i += 1
                if i + 1 >= n:
                    out.append(".*")
                else:
                    out.append("(.*/)?")
            else:
                out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        elif ch in _REGEX_META:
            out.append("\\" + ch)
        else:
            out.append(ch)
        i += 1
    out.append("$")
    return "".join(out)


def _read_patterns(dockerignore_path: Path) -> list[tuple[bool, re.Pattern[str]]]:
    """Return (negated, compiled_regex) for each real line, in file order."""
    patterns: list[tuple[bool, re.Pattern[str]]] = []
    for raw in dockerignore_path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        if negated:
            line = line[1:].strip()
        # A leading "/" is equivalent to no leading "/" — .dockerignore
        # patterns are always relative to the context root already.
        line = line.strip("/")
        if not line:
            continue
        line = posixpath.normpath(line)
        patterns.append((negated, re.compile(_translate_pattern(line))))
    return patterns


class DockerIgnore:
    def __init__(self, dockerignore_path: Path):
        self.patterns = _read_patterns(dockerignore_path)
        # Pruning a matched directory during the context walk (skip
        # descending into it) is only safe when NO pattern is negated:
        # without negation, once a pattern matches an ancestor prefix the
        # result can never flip back to "included" for anything below it
        # (is_excluded's own parent-prefix scan would hit the same
        # pattern), so a full walk and a pruned walk agree file-for-file.
        # With negation present, a later `!` can re-include a path below
        # an excluded ancestor, so pruning would silently drop
        # files a real build needs — walk everything and filter
        # per-file instead. This repo's own .dockerignore has zero `!`
        # lines today, so pruning (and its speed) stays live in practice.
        self.has_negation = any(negated for negated, _ in self.patterns)

    def is_excluded(self, relpath: str) -> bool:
        """moby's `MatchesOrParentMatches`: for each pattern in file order,
        test it against the path itself OR any parent-directory prefix of
        the path; a match sets `matched = not negated`. Last matching
        pattern wins — including a `!` that reaches past an ancestor
        directory an earlier pattern excluded (see module docstring)."""
        parts = relpath.split("/")
        parent_dirs = parts[:-1] or ["."]
        matched = False
        for negated, regex in self.patterns:
            m = regex.match(relpath) is not None
            if not m:
                for i in range(len(parent_dirs)):
                    if regex.match("/".join(parent_dirs[: i + 1])):
                        m = True
                        break
            if m:
                matched = not negated
        return matched


# ---------------------------------------------------------------------------
# Context walk
# ---------------------------------------------------------------------------


def iter_context(root: Path, ignore: DockerIgnore):
    """Yield (relpath, size_bytes) for every file Docker would send."""
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        rel_dir = "" if rel_dir == "." else rel_dir
        kept = []
        for d in dirnames:
            rel = f"{rel_dir}/{d}" if rel_dir else d
            if ignore.is_excluded(rel) and not ignore.has_negation:
                continue
            kept.append(d)
        dirnames[:] = kept
        for f in filenames:
            rel = f"{rel_dir}/{f}" if rel_dir else f
            if ignore.is_excluded(rel):
                continue
            full = Path(dirpath) / f
            try:
                size = full.stat().st_size
            except OSError:
                continue
            yield rel, size


def context_totals(root: Path, ignore: DockerIgnore) -> tuple[int, int]:
    count = 0
    total = 0
    for _rel, size in iter_context(root, ignore):
        count += 1
        total += size
    return count, total


def human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024:
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}{unit}"
        n /= 1024
    return f"{n:.1f}TiB"


# ---------------------------------------------------------------------------
# COPY-source check
# ---------------------------------------------------------------------------


def copy_sources(dockerfile_path: Path) -> list[str]:
    """Every `COPY <src...> <dst>` source, skipping `--from=` copies (those
    come from another build stage or an external image, never the
    context)."""
    sources: list[str] = []
    for raw in dockerfile_path.read_text().splitlines():
        line = raw.strip()
        if not line.upper().startswith("COPY "):
            continue
        tokens = line.split()[1:]
        if any(t.startswith("--from=") for t in tokens):
            continue
        tokens = [t for t in tokens if not t.startswith("--")]
        if len(tokens) < 2:
            continue
        sources.extend(tokens[:-1])
    return sources


def _normalize_copy_src(src: str) -> str:
    """Strip a leading './' the way Docker's builder resolves a COPY
    source — via real path normalization, not `str.lstrip`, which treats
    its argument as a *character set* and would also eat the leading dot
    off a real dotfile source like `.npmrc` (`"./foo".lstrip("./")` gives the right answer by luck;
    `".env.example"
    .lstrip("./")` does not)."""
    norm = posixpath.normpath(src)
    return "" if norm == "." else norm


def check_copy_sources(root: Path, ignore: DockerIgnore, dockerfile: str) -> list[str]:
    """Return a list of problem descriptions (empty = all sources OK)."""
    problems = []
    dockerfile_path = root / dockerfile
    for src in copy_sources(dockerfile_path):
        rel = _normalize_copy_src(src)
        if not rel:
            continue  # `COPY . .` — the whole (already-filtered) context
        exists_on_disk = (root / rel).exists()
        excluded = ignore.is_excluded(rel)
        if not exists_on_disk:
            problems.append(f"{dockerfile}: COPY source '{src}' does not exist on disk")
        elif excluded:
            problems.append(
                f"{dockerfile}: COPY source '{src}' exists on disk but is excluded by .dockerignore"
            )
    return problems


# ---------------------------------------------------------------------------
# Builder-input check — real import-graph reachability, not a name filter
#
# ---------------------------------------------------------------------------


def _is_test_or_e2e(relpath: str) -> bool:
    parts = relpath.split("/")
    if "e2e" in parts:
        return True
    name = parts[-1]
    return (
        fnmatch.fnmatchcase(name, "*.test.*")
        or fnmatch.fnmatchcase(name, "*.spec.*")
        or fnmatch.fnmatchcase(name, "vitest*.config.*")
    )


# Exact basenames that are never a `next build` input even though they sit
# right next to real source: `playwright.config.ts` is `test:e2e`-only
# tooling (its own imports legitimately reach into apps/<app>/e2e/, which
# would otherwise make this check flag e2e fixtures as "missing" even
# though nothing about `next build` touches them), and `next-env.d.ts` is
# Next's own gitignored, self-regenerating ambient-types file (CLAUDE.md:
# "Regenerated by BOTH `next dev` and `next build`... gitignored
# rather than committed") whose `import "./.next/types/routes.d.ts"`
# points at build OUTPUT from a previous local run, not a build INPUT —
# on a fresh checkout neither file it names exists yet, and `next build`
# creates them itself.
_NEVER_A_ROOT_BASENAMES = {"playwright.config.ts", "next-env.d.ts"}


def _is_never_a_root(relpath: str) -> bool:
    """Used ONLY to decide which files are unconditional *starting points*
    (a test/spec/e2e/vitest-config/doc/cert file is not itself something
    Next.js treats as an entry point) — NOT to decide final requiredness.
    A file matching one of these patterns is still required, and still
    checked against `.dockerignore`, the moment something else actually
    imports it (see `_reachable_from`); that's the whole fix."""
    if _is_test_or_e2e(relpath):
        return True
    name = relpath.rsplit("/", 1)[-1]
    if name in _NEVER_A_ROOT_BASENAMES:
        return True
    return fnmatch.fnmatchcase(name, "*.md") or fnmatch.fnmatchcase(name, "*.pem")


def _candidate_roots(root: Path, app: str) -> list[str]:
    """Files under apps/<app>/** and packages/** that are unconditional
    Next.js/npm/tsc inputs regardless of what imports them, plus the root
    package manifests. This is the search space's starting set for
    `_reachable_from` below — every OTHER real input reaches this check
    only by being imported from one of these (or transitively)."""
    roots: list[str] = []
    for base in (f"apps/{app}", "packages"):
        base_path = root / base
        if not base_path.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base_path):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            for f in filenames:
                rel = (Path(dirpath) / f).relative_to(root).as_posix()
                if _is_never_a_root(rel):
                    continue
                roots.append(rel)
    for extra in ("package.json", "package-lock.json", "turbo.json"):
        if (root / extra).exists():
            roots.append(extra)
    return roots


def _resolve_relative_import(root: Path, importer_rel: str, specifier: str) -> str | None:
    """Resolve a relative import specifier the way Node/TS module
    resolution would — as-is, then with a source extension appended, then
    as a directory's index file — returning the FIRST candidate that
    exists on disk (a real file, not context-filtered), or None."""
    importer_dir = posixpath.dirname(importer_rel)
    combined = posixpath.normpath(posixpath.join(importer_dir, specifier))
    candidates = [combined]
    candidates += [f"{combined}{ext}" for ext in _RESOLVE_EXTS]
    candidates += [f"{combined}/index{ext}" for ext in _SOURCE_EXTS]
    for cand in candidates:
        if (root / cand).is_file():
            return cand
    return None


def _reachable_from(root: Path, roots: list[str]) -> set[str]:
    """BFS over relative imports starting at `roots`. A file reached this
    way is required NO MATTER what its name looks like — this is what lets
    a `*.spec.ts` sibling that a real module actually imports show up as
    required (and therefore get checked against `.dockerignore`), instead
    of being silently discarded before the check ever runs."""
    visited = set(roots)
    queue = [r for r in roots if Path(r).suffix in _SOURCE_EXTS]
    while queue:
        rel = queue.pop()
        try:
            text = (root / rel).read_text(errors="ignore")
        except OSError:
            continue
        for m in _IMPORT_RE.finditer(text):
            resolved = _resolve_relative_import(root, rel, m.group(1))
            if resolved and resolved not in visited:
                visited.add(resolved)
                if Path(resolved).suffix in _SOURCE_EXTS:
                    queue.append(resolved)
    return visited


def builder_inputs(root: Path, app: str) -> list[str]:
    """Every file the Next.js builder stage for apps/<app> actually
    reaches: the candidate roots (see `_candidate_roots`) plus everything
    transitively imported from them, by any name."""
    return sorted(_reachable_from(root, _candidate_roots(root, app)))


def check_builder_inputs(root: Path, ignore: DockerIgnore, app: str) -> tuple[int, list[str]]:
    required = builder_inputs(root, app)
    missing = [rel for rel in required if ignore.is_excluded(rel)]
    return len(required), missing


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--root", default=str(repo_root()), help="Build context root (default: repo root)"
    )
    parser.add_argument(
        "--dockerignore",
        default=None,
        help="Path to a .dockerignore file (default: <root>/.dockerignore)",
    )
    parser.add_argument(
        "--dockerfiles",
        nargs="*",
        default=DEFAULT_DOCKERFILES,
        help="Dockerfiles to check COPY sources for (relative to --root)",
    )
    parser.add_argument(
        "--apps",
        nargs="*",
        default=BUILDER_APPS,
        help="apps/<name> directories whose Next.js builder-input set to verify",
    )
    parser.add_argument("--totals", action="store_true", help="Only print context totals")
    parser.add_argument(
        "--check", action="store_true", help="Only run the COPY-source + builder-input checks"
    )
    parser.add_argument(
        "--label", default=None, help="Label to print alongside the totals line (e.g. 'master')"
    )
    args = parser.parse_args()

    root = Path(args.root).resolve()
    dockerignore_path = Path(args.dockerignore) if args.dockerignore else root / ".dockerignore"
    if not dockerignore_path.exists():
        print(f"error: no .dockerignore at {dockerignore_path}", file=sys.stderr)
        return 2
    ignore = DockerIgnore(dockerignore_path)

    do_totals = args.totals or not args.check
    do_check = args.check or not args.totals

    ok = True

    if do_totals:
        count, total = context_totals(root, ignore)
        label = f" [{args.label}]" if args.label else ""
        print(f"context totals{label}: {count} files, {total} bytes ({human(total)})")

    if do_check:
        for dockerfile in args.dockerfiles:
            problems = check_copy_sources(root, ignore, dockerfile)
            if problems:
                ok = False
                for p in problems:
                    print(f"FAIL: {p}")
            else:
                srcs = copy_sources(root / dockerfile)
                print(f"OK: {dockerfile} — {len(srcs)} COPY source(s), all present in context")

        for app in args.apps:
            n_required, missing = check_builder_inputs(root, ignore, app)
            if missing:
                ok = False
                print(f"FAIL: apps/{app} builder input excluded by .dockerignore:")
                for rel in missing:
                    print(f"  - {rel}")
            else:
                print(
                    f"OK: apps/{app} builder inputs — {n_required} file(s) required, "
                    "all present in context"
                )

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
