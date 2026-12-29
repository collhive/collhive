.PHONY: dev dev-backend dev-frontend dev-admin dev-admin-only dev-web-only build test lint format update export-openapi definition-schema install e2e-up e2e-down e2e

TURBO := ./node_modules/.bin/turbo

# First-time setup: Node + Python deps (dev group — ruff/pytest/pre-commit
# included) into ./.venv, plus the git pre-commit hook (a clean checkout previously ran nothing on `git commit`).
install:
	npm install
	uv venv .venv
	uv pip sync --require-hashes backend/requirements-dev.lock --python .venv/bin/python
	.venv/bin/pre-commit install

dev:
	make -j2 dev-backend dev-frontend

dev-admin:
	make -j2 dev-backend dev-admin-only

dev-backend:
	@if fuser -n tcp 8000 >/dev/null 2>&1; then \
		echo "Backend already running on :8000 — skipping uvicorn"; \
	else \
		RELEASE_COMMIT="$$(git rev-parse HEAD 2>/dev/null || true)" uvicorn backend.main:app --reload; \
	fi

dev-frontend:
	$(TURBO) run dev

dev-admin-only:
	cd apps/admin && npm run dev

dev-web-only:
	cd apps/web && npm run dev

build:
	$(TURBO) run build

test:
	npm run test  # routes through the --concurrency-capped script (avoids worker oversubscription)
	pytest -n auto --dist loadfile backend/tests/

export-openapi:
	.venv/bin/python3 backend/export_openapi.py

definition-schema:  # regenerate backend/definitions/definition.v1.json from the Pydantic models
	.venv/bin/python3 -m backend.definitions.schema

lint:  # every CI check (see scripts/lint.sh)
	npm run lint

format:  # every formatter
	npm run format

update:
	git pull
	npm install
	uv pip sync --require-hashes backend/requirements-dev.lock --python .venv/bin/python
	alembic upgrade head
	$(TURBO) run codegen
	$(TURBO) run build

# One-command local Playwright environment (issue: "make-e2e-up" — running
# `npm run test:e2e` on a fresh machine used to fail with "database
# collhive_e2e does not exist" because the harness expected an operator to
# create the DB, migrate it, and start three servers by hand first; see
# docs/claude-roles/CLAUDE-CODER.md's "e2e (admin portal)" / "e2e (web)" sections for the
# full recipe these targets automate — read those for *why* each step
# exists, scripts/e2e-up.sh's own header for exactly what this does).
#
# `make e2e-up`   — createdb + `alembic upgrade head` the e2e database
#                   (idempotent), start the backend + build/start both
#                   Next.js apps in production mode, detached under .e2e/
#                   (gitignored) with PID files, wait for all three to be
#                   ready, then print what's running and how to run the
#                   suites. Safe to re-run — already-running services are
#                   left alone and it says so.
# `make e2e-down` — stop what `e2e-up` started (via its PID files). Leaves
#                   the database in place.
# `make e2e`      — `e2e-up`, then both suites (`npm run test:e2e` and
#                   `npm run test:e2e:web`), then `e2e-down` — even if a
#                   suite fails, so the box is never left running. Exits
#                   non-zero if either suite failed. A trap on the suites
#                   step also runs `e2e-down` on Ctrl-C/SIGTERM — without it, an interrupted run left all
#                   three servers up with stale PID files, since `nohup`
#                   only ignores SIGHUP, not the SIGINT/SIGTERM a Ctrl-C or
#                   `kill` sends to the whole foreground process group.
#
# Override the database/ports via env vars, e.g.:
#   E2E_DB=collhive_e2e_mine E2E_BACKEND_PORT=8010 make e2e
# See scripts/e2e-env.sh for the full list and their defaults.
e2e-up:
	@bash scripts/e2e-up.sh

e2e-down:
	@bash scripts/e2e-down.sh

e2e:
	@bash scripts/e2e-up.sh || { bash scripts/e2e-down.sh; exit 1; }
	@trap 'bash scripts/e2e-down.sh; exit 130' INT TERM; \
	bash scripts/e2e-run-suites.sh; result=$$?; bash scripts/e2e-down.sh; exit $$result
