#!/usr/bin/env bash
# Every formatter, over the whole repo: `npm run format`. These are the same
# formatters the git commit hook runs on the files you commit (see
# .pre-commit-config.yaml); CI's Lint job checks that nothing here would change a file.
set -eu
cd "$(dirname "$0")/.."

RUFF="$(test -x .venv/bin/ruff && echo .venv/bin/ruff || echo ruff)"
PRE_COMMIT="$(test -x .venv/bin/pre-commit && echo .venv/bin/pre-commit || echo pre-commit)"

npx biome check --write --linter-enabled=false --no-errors-on-unmatched .
"$RUFF" check --fix --select I .
"$RUFF" format .
# The whitespace fixers exit 1 when they changed a file; here that is the point.
"$PRE_COMMIT" run trailing-whitespace --all-files || true
"$PRE_COMMIT" run end-of-file-fixer --all-files || true
