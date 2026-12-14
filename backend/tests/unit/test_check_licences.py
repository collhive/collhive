"""Tests for scripts/check-licences.py's licence-expression rule.

CollHive is AGPL-3.0-only; the script fails on a shipped dependency whose licence
AGPL-3.0 cannot include. These pin the expression logic: AND needs every term
allowed, OR needs one, and the licences that must stay out are refused.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "check-licences.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_licences", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


licences = _load()


@pytest.mark.parametrize(
    "expression",
    [
        "MIT",
        "Apache-2.0",
        "MIT License",
        "Apache Software License",
        "Mozilla Public License 2.0 (MPL 2.0)",
        "LGPL-3.0-or-later",
        "Apache-2.0 AND MIT",
        "(MIT OR CC0-1.0)",
        "(BSD-3-Clause OR GPL-2.0)",
        "Apache-2.0 AND LGPL-3.0-or-later AND MIT",
        "Apache-2.0 OR BSD-3-Clause",
    ],
)
def test_allowed(expression):
    assert licences.is_allowed(expression)


@pytest.mark.parametrize(
    "expression",
    [
        "SSPL-1.0",
        "BUSL-1.1",
        "GPL-2.0-only",
        "CC-BY-NC-4.0",
        "Commons Clause",
        "UNLICENSED",
        "SEE LICENSE IN LICENSE.txt",
        "",
        # One refused term in an AND refuses the whole expression.
        "MIT AND SSPL-1.0",
        "(MIT AND BUSL-1.1) OR GPL-2.0-only",
    ],
)
def test_refused(expression):
    assert not licences.is_allowed(expression)


def test_an_or_picks_the_allowed_side():
    assert licences.is_allowed("SSPL-1.0 OR MIT")
    assert licences.is_allowed("(BUSL-1.1 AND MIT) OR Apache-2.0")
