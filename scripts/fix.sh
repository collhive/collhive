#!/usr/bin/env bash
# `npm run fix`: every formatter (npm run format), then the safe auto-fixes of
# the lint rules: `ruff check --fix` (all rules) and `biome check --write`
# (safe fixes only). What they cannot fix is left for `npm run lint` to report.
set -u
cd "$(dirname "$0")/.."

RUFF="$(test -x .venv/bin/ruff && echo .venv/bin/ruff || echo ruff)"

bash scripts/format.sh
"$RUFF" check --fix .
npx biome check --write --no-errors-on-unmatched --diagnostic-level=error .
