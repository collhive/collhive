"""The JSON Schema of a definition, generated from the Pydantic models.

``backend/schemas/definitions.py`` is the source of truth; this writes
``backend/definitions/definition.v1.json`` (the file the future definitions
repository publishes as ``schema/definition.v1.json``) and a test fails when the
committed file is out of date::

    python -m backend.definitions.schema           # rewrite the file
    python -m backend.definitions.schema --check   # exit 1 when it is out of date
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from backend.schemas.definitions import DEFINITION_ADAPTER

SCHEMA_PATH = Path(__file__).parent / "definition.v1.json"


def build_schema() -> dict[str, Any]:
    schema = DEFINITION_ADAPTER.json_schema(mode="validation")
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "CollHive definition, schema version 1",
        "description": (
            "A workspace or service definition (definition.yaml). Generated from "
            "backend/schemas/definitions.py - do not edit by hand."
        ),
        **schema,
    }


def schema_text() -> str:
    return json.dumps(build_schema(), indent=2, sort_keys=False, ensure_ascii=False) + "\n"


def main(argv: list[str]) -> int:
    text = schema_text()
    if "--check" in argv:
        if not SCHEMA_PATH.exists() or SCHEMA_PATH.read_text(encoding="utf-8") != text:
            print(
                f"{SCHEMA_PATH} is out of date: run `python -m backend.definitions.schema`.",
                file=sys.stderr,
            )
            return 1
        return 0
    SCHEMA_PATH.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
