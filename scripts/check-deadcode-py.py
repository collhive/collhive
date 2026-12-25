#!/usr/bin/env python3
"""Report-only dead-code scan of backend/ with vulture (exit 0 on findings, 1 on a parse error).

`npm run lint:deadcode:py`. Why a wrapper and not bare `vulture`: at the 60%
confidence floor (the only level that reports unused functions, classes and
variables; 80+ reports only unused imports/arguments/unreachable code) vulture
flags every field of a pydantic model, SQLAlchemy model or enum, because those
are read by reflection (serialisation, the ORM, `Enum(...)` lookups), never by
name. Those declarations are skipped here, structurally, by `_REFLECTED_BASES`.
Everything else vulture cannot see is listed, with a reason per group, in
`scripts/vulture_whitelist.py` (outside backend/, so it never ships in the image).
Decorators and paths: `[tool.vulture]` in pyproject.toml.

Run from the repo root. `--count` prints only the totals per kind.
"""

from __future__ import annotations

import ast
import sys
from collections import Counter
from pathlib import Path

import vulture
from vulture.config import make_config
from vulture.utils import ExitCode

ROOT = Path(__file__).resolve().parent.parent
# A class deriving from one of these has its body declarations (fields, columns,
# enum members, `model_config`) read by reflection, so vulture's "never used by
# name" does not mean unused. Matched on the base's last dotted name.
_REFLECTED_BASES = {
    "BaseModel",
    "Base",
    "DeclarativeBase",
    "StrEnum",
    "Enum",
    "IntEnum",
    "TypedDict",
    "NamedTuple",
    "RootModel",
}


def _is_reflected(cls: ast.ClassDef, reflected_names: set[str]) -> bool:
    for base in cls.bases:
        name = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "")
        if name in _REFLECTED_BASES or name in reflected_names:
            return True
    return False


def _reflected_lines(path: str) -> set[int]:
    """Line numbers of declarations in the body of a reflected class."""
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return set()
    classes = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
    reflected_names: set[str] = set()
    changed = True
    while changed:  # a subclass of a reflected class in the same file is reflected too
        changed = False
        for cls in classes:
            if cls.name not in reflected_names and _is_reflected(cls, reflected_names):
                reflected_names.add(cls.name)
                changed = True
    lines: set[int] = set()
    for cls in classes:
        if cls.name in reflected_names:
            for stmt in cls.body:
                if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                    lines.add(stmt.lineno)
    return lines


def main() -> int:
    config = make_config([])
    v = vulture.Vulture(
        verbose=False,
        ignore_names=config["ignore_names"],
        ignore_decorators=config["ignore_decorators"],
    )
    v.scavenge([str(ROOT / p) for p in config["paths"]], exclude=config["exclude"])
    cache: dict[str, set[int]] = {}
    kept = []
    tests = str(ROOT / "backend" / "tests") + "/"
    for item in v.get_unused_code(min_confidence=config["min_confidence"], sort_by_size=False):
        if str(item.filename).startswith(tests):
            continue  # tests are scanned as users of backend/, never reported
        if item.typ == "variable":
            lines = cache.setdefault(str(item.filename), _reflected_lines(str(item.filename)))
            if item.first_lineno in lines:
                continue
        kept.append(item)
    kept.sort(key=lambda i: (str(i.filename), i.first_lineno))
    if "--count" not in sys.argv:
        for item in kept:
            print(item.get_report(add_size=False).replace(str(ROOT) + "/", ""))
    counts = Counter(i.typ for i in kept)
    kinds = ", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "none"
    print(f"\nvulture: {len(kept)} unused ({kinds}) - report only")
    # Findings are reported, never a failure; a file vulture could not read or
    # parse means the scan is incomplete, so that one does fail.
    return 1 if v.exit_code == ExitCode.InvalidInput else 0


if __name__ == "__main__":
    sys.exit(main())
