#!/usr/bin/env bash
# Regenerates backend/requirements.lock and backend/requirements-dev.lock from
# the root pyproject.toml (reshaped). This is the
# ONE place the exact `uv pip compile` invocations live — CI's "Lock sync"
# job (.github/workflows/ci.yml) and any human regenerating the locks both
# run this script, so the commands can never drift between the two. Run from
# the repo root: ./backend/compile-lock.sh
#
# Requires `uv` on PATH (https://docs.astral.sh/uv/getting-started/installation/).
#
# Two locks, one manifest:
#   backend/requirements.lock      — runtime only ([project].dependencies).
#                                     This is what the production Docker image
#                                     installs (backend/Dockerfile).
#   backend/requirements-dev.lock  — runtime + [dependency-groups].dev
#                                     (ruff, pytest, pytest-asyncio,
#                                     psycopg2-binary, pre-commit). This is
#                                     what CI's build/test jobs and local dev
#                                     install from.
# Never hand-edit either file — both carry a generated-file header saying so.

set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

RUNTIME_HEADER=$'uv pip compile pyproject.toml --generate-hashes --python-version 3.13 -o backend/requirements.lock\n#\n# GENERATED FILE -- DO NOT HAND-EDIT. Fully-resolved,\n# hash-pinned RUNTIME-ONLY lock for pyproject.toml\'s [project].dependencies\n# -- the pip analogue of package-lock.json. pyproject.toml stays the\n# human-authored floors (intent); the production Docker image installs from\n# THIS file (backend/Dockerfile). For dev tooling (ruff/pytest/psycopg2/\n# pre-commit) see backend/requirements-dev.lock instead.\n#\n# To add/upgrade a runtime dependency: edit pyproject.toml\'s\n# [project].dependencies, regenerate both locks by running\n# ./backend/compile-lock.sh, and commit all three files together. CI\n# (.github/workflows/ci.yml, "Lock sync" job) regenerates and diffs both\n# locks on every push/PR and fails the build on drift.'

DEV_HEADER=$'uv pip compile pyproject.toml --group dev --generate-hashes --python-version 3.13 -o backend/requirements-dev.lock\n#\n# GENERATED FILE -- DO NOT HAND-EDIT. Fully-resolved,\n# hash-pinned lock for pyproject.toml\'s [project].dependencies PLUS the `dev`\n# group ([dependency-groups].dev: ruff, pytest, pytest-asyncio,\n# psycopg2-binary, pre-commit). This is a strict superset of\n# backend/requirements.lock and is what CI\'s build/test jobs and local\n# development install from -- never the production image, which installs\n# backend/requirements.lock only.\n#\n# To add/upgrade a dev dependency: edit pyproject.toml\'s\n# [dependency-groups].dev, regenerate both locks by running\n# ./backend/compile-lock.sh, and commit all three files together. CI\n# (.github/workflows/ci.yml, "Lock sync" job) regenerates and diffs both\n# locks on every push/PR and fails the build on drift.'

uv pip compile pyproject.toml \
    --generate-hashes \
    --python-version 3.13 \
    --custom-compile-command "$RUNTIME_HEADER" \
    -o backend/requirements.lock \
    >/dev/null

uv pip compile pyproject.toml \
    --group dev \
    --generate-hashes \
    --python-version 3.13 \
    --custom-compile-command "$DEV_HEADER" \
    -o backend/requirements-dev.lock \
    >/dev/null
