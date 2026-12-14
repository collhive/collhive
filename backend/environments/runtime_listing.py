"""What the model is told about an environment's Python / Node.js.

Appended to the description of the one registered environment tool the model
runs commands with (``exec``, else ``read_file`` - the tool the helper listing
rides on): a usage line per checked box, so the model writes a
file and runs it instead of fighting shell quoting, and the exact versions the
last succeeded build installed. Pure; capped on its own, with the packages
past the cap collapsed into "... and N more". Names and versions come from
the build's strictly matched listing, never from free text.
"""

from __future__ import annotations

from collections.abc import Sequence

from backend.constants import ENVIRONMENT_RUNTIME_LISTING_MAX_CHARS
from backend.environments.image import npm_spec_name, pip_spec_name
from backend.environments.install_output import InstalledPackage, requested_first


def _packages_line(label: str, packages: Sequence[InstalledPackage], budget: int) -> str:
    if not packages:
        return ""
    head = f"{label} packages installed: "
    parts: list[str] = []
    used = len(head)
    for index, package in enumerate(packages):
        part = f"{package.name} {package.version}"
        # Leave room for the "... and N more" tail unless this is the last one.
        reserve = 0 if index == len(packages) - 1 else len(", ... and 99999 more")
        if used + len(part) + reserve > budget:
            parts.append(f"... and {len(packages) - index} more")
            break
        parts.append(part)
        used += len(part) + 2
    return head + ", ".join(parts) + "."


def runtime_listing_text(
    *,
    python_enabled: bool,
    node_enabled: bool,
    pip_requested: Sequence[str],
    npm_requested: Sequence[str],
    pip_installed: Sequence[InstalledPackage],
    npm_installed: Sequence[InstalledPackage],
    usage: bool = True,
    max_chars: int = ENVIRONMENT_RUNTIME_LISTING_MAX_CHARS,
) -> str:
    """The block appended to the tool description; ``""`` when neither box
    is checked. Requested packages are listed before their dependencies.
    *usage* False (the target is ``read_file``, the model has no way to run
    anything) leaves out the "how to run" lines and keeps the package list."""
    if not (python_enabled or node_enabled):
        return ""
    blocks: list[str] = []
    boxes = (
        (
            python_enabled,
            "Python 3 is available: write code to a file in /work and run `python3 /work/file.py`.",
            "Python",
            requested_first(pip_installed, [pip_spec_name(s) for s in pip_requested]),
        ),
        (
            node_enabled,
            "Node.js is available: write code to a file in /work and run `node /work/file.js`.",
            "npm",
            requested_first(npm_installed, [npm_spec_name(s) for s in npm_requested]),
        ),
    )
    active = [box for box in boxes if box[0]]
    budget = max(200, max_chars // len(active))
    for _, how, label, installed in active:
        head = how if usage else ""
        line = _packages_line(label, installed, budget - len(head) - 1)
        block = f"{head} {line}".strip()
        if block:
            blocks.append(block)
    return "\n\n" + "\n".join(blocks) if blocks else ""
