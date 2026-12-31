#!/usr/bin/env bash
# Every CI check, in one command: `npm run lint`. CI's Lint job runs exactly this.
#
# Runs each check even when an earlier one fails, so one run lists every failure,
# then exits non-zero if any failed. The checks are the `lint:*` npm scripts in
# package.json; add a new check there AND to CHECKS below, so local and CI cannot
# drift. Licences are not here: they run in CI's Type sync job.
set -u
cd "$(dirname "$0")/.."

CHECKS=(
  lint:biome         # biome format + lint, check mode (js/ts/json/css)
  lint:ruff          # ruff check, all rules
  lint:ruff-format   # ruff format --check
  lint:imports       # import-linter backend package boundaries
  lint:db-access:strict
  lint:timing-asserts # no exact elapsed time in an assertion of the collhive.sh test suite
  lint:components    # one React component per .tsx
  lint:colors
  lint:brand-copies
  lint:no-dialog-inputs
  lint:radius
  lint:files         # whitespace + end of file, YAML/JSON syntax, merge markers, debug statements, test names
)

failed=()
for check in "${CHECKS[@]}"; do
  echo "=== npm run $check"
  if ! npm run --silent "$check"; then
    failed+=("$check")
  fi
done

echo
if [ "${#failed[@]}" -eq 0 ]; then
  echo "lint: all ${#CHECKS[@]} checks passed"
else
  echo "lint: FAILED: ${failed[*]}"
  exit 1
fi
