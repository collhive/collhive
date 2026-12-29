#!/usr/bin/env python3
"""Every dependency CollHive ships must carry a licence AGPL-3.0 can include.

CollHive is AGPL-3.0-only (decision 2026-12-10). It may include code under a
permissive or weak-copyleft licence (MIT, BSD, Apache-2.0, ISC, LGPL, MPL-2.0 and
the like), not under GPL-2.0-only, SSPL, a source-available licence (BSL, Commons
Clause) or a non-commercial one. This script reads the licence of every package
that ships:

- Python: each package of backend/requirements.lock (the runtime lock the backend
  image installs), from the metadata of the copy installed in .venv;
- JavaScript: each non-dev package of package-lock.json, from the lock entry or
  the package's own package.json under node_modules.

A licence expression is allowed when every AND term is allowed and at least one
OR choice is. Anything unknown fails, naming the package: add the licence to
ALLOWED only if it is genuinely compatible, or the package to OVERRIDES with the
licence its LICENSE file states and why its metadata does not say so.

Run by CI's Type sync job, which installs the runtime lock exactly (no longer a
commit hook: the hook only formats).
Exit 0 = all allowed, 1 = a problem (printed).
"""

from __future__ import annotations

import importlib.metadata as md
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# SPDX ids AGPL-3.0 can include.
ALLOWED = {
    "0BSD",
    "Apache-2.0",
    "BlueOak-1.0.0",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "CC-BY-4.0",  # data only (caniuse-lite's browser table)
    "CC0-1.0",
    "CNRI-Python",
    "ISC",
    "LGPL-2.1-or-later",
    "LGPL-3.0-only",
    "LGPL-3.0-or-later",
    "MIT",
    "MIT-0",
    "MPL-2.0",
    "PSF-2.0",
    "Python-2.0",
    "Unlicense",
    "Zlib",
    # A dual licence's GPL side is fine to list: the OR picks the other side.
    "GPL-2.0",
    "GPL-2.0-or-later",
    "GPL-3.0-only",
    "GPL-3.0-or-later",
    "AGPL-3.0-only",
    "AGPL-3.0-or-later",
}

# Licence names that are not SPDX ids (Python classifiers, free text) -> SPDX.
ALIASES = {
    "mit license": "MIT",
    "apache software license": "Apache-2.0",
    "apache 2.0": "Apache-2.0",
    "apache license 2.0": "Apache-2.0",
    "apache license, version 2.0": "Apache-2.0",
    "bsd license": "BSD-3-Clause",
    "3-clause bsd license": "BSD-3-Clause",
    "isc license (iscl)": "ISC",
    "python software foundation license": "PSF-2.0",
    "mozilla public license 2.0 (mpl 2.0)": "MPL-2.0",
    "the unlicense (unlicense)": "Unlicense",
}

# Packages whose metadata names no licence: the licence their LICENSE file states.
OVERRIDES = {
    "mistralai": "Apache-2.0",  # empty metadata; dist-info/licenses/LICENSE is Apache 2.0
}

# A plain dev tool is never shipped; our own workspaces are AGPL-3.0-only.
OWN_SCOPE = "@collhive/"


def _normalise(name: str) -> str:
    name = name.strip()
    return ALIASES.get(name.lower(), name)


def is_allowed(expression: str) -> bool:
    """True when the SPDX-style expression is allowed (AND binds tighter than OR)."""
    # A whole licence name (a classifier such as "Mozilla Public License 2.0 (MPL 2.0)")
    # can contain brackets of its own: translate it before parsing.
    expression = _normalise(expression)
    tokens = re.findall(r"\(|\)|\bAND\b|\bOR\b|[^()\s][^()]*?(?=\s+(?:AND|OR)\b|\)|$)", expression)
    tokens = [t.strip() for t in tokens if t.strip()]
    position = 0

    def parse_or() -> bool:
        nonlocal position
        result = parse_and()
        while position < len(tokens) and tokens[position] == "OR":
            position += 1
            right = parse_and()
            result = result or right
        return result

    def parse_and() -> bool:
        nonlocal position
        result = parse_term()
        while position < len(tokens) and tokens[position] == "AND":
            position += 1
            right = parse_term()
            result = result and right
        return result

    def parse_term() -> bool:
        nonlocal position
        if position >= len(tokens):
            return False
        token = tokens[position]
        position += 1
        if token == "(":
            result = parse_or()
            if position < len(tokens) and tokens[position] == ")":
                position += 1
            return result
        return _normalise(token) in ALLOWED

    result = parse_or()
    return result and position == len(tokens)


def python_licence(name: str) -> str | None:
    if name in OVERRIDES:
        return OVERRIDES[name]
    meta = md.metadata(name)
    if meta.get("License-Expression"):
        return meta["License-Expression"]
    classifiers = [
        c.split("::")[-1].strip()
        for c in meta.get_all("Classifier") or []
        if c.startswith("License ::") and "OSI Approved" not in c.split("::")[-1]
    ]
    if classifiers:
        # Several licence classifiers on one package mean a choice between them.
        return " OR ".join(_normalise(c) for c in classifiers)
    # Some packages put the whole licence text here; its first line names it.
    first = (meta.get("License") or "").strip().split("\n", 1)[0].strip()
    return first if first and len(first) < 80 else None


def check_python(problems: list[str], notes: list[str]) -> int:
    lock = (REPO / "backend" / "requirements.lock").read_text()
    pins = re.findall(r"^([A-Za-z0-9._-]+)==([^\s;\\]+)", lock, re.M)
    for name, version in pins:
        try:
            installed = md.version(name)
        except md.PackageNotFoundError:
            problems.append(f"python {name}: not installed here (run `make install`)")
            continue
        if installed != version:
            # The dev lock (what `make install` installs) may resolve a package a
            # patch apart from the runtime lock; CI checks against the runtime lock.
            notes.append(f"python {name}: checked {installed}, the runtime lock pins {version}")
        licence = python_licence(name)
        if not licence:
            problems.append(f"python {name} {installed}: no licence in its metadata")
        elif not is_allowed(licence):
            problems.append(f"python {name} {installed}: {licence}")
    return len(pins)


def check_js(problems: list[str]) -> int:
    lock = json.loads((REPO / "package-lock.json").read_text())
    count = 0
    for path, entry in lock["packages"].items():
        if "node_modules/" not in path or entry.get("dev") or entry.get("devOptional"):
            continue
        name = path.rsplit("node_modules/", 1)[1]
        if entry.get("link") or name.startswith(OWN_SCOPE):
            continue
        count += 1
        licence = entry.get("license")
        if not licence:
            manifest = REPO / path / "package.json"
            if manifest.exists():
                licence = json.loads(manifest.read_text()).get("license")
        if isinstance(licence, dict):
            licence = licence.get("type")
        if not licence:
            problems.append(f"npm {name}: no licence in the lock or its package.json")
        elif not is_allowed(licence):
            problems.append(f"npm {name} {entry.get('version', '')}: {licence}")
    return count


def main() -> int:
    problems: list[str] = []
    notes: list[str] = []
    python_count = check_python(problems, notes)
    js_count = check_js(problems)
    if problems:
        print("Dependencies whose licence AGPL-3.0 cannot include, or that cannot be read:")
        for problem in problems:
            print(f"  {problem}")
        print("See scripts/check-licences.py for how to resolve one.")
        return 1
    for note in notes:
        print(f"  note: {note}")
    print(f"licences ok: {python_count} python, {js_count} npm packages")
    return 0


if __name__ == "__main__":
    sys.exit(main())
