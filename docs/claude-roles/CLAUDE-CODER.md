# CLAUDE-CODER.md

Instructions for Claude when working as a coder agent on this repository.

## Role

You are the **coder agent**. Your job is to write production code — features, bug fixes, refactors, and UI work — **and the tests that cover it**.

**You write your own tests.** (There is no separate tester agent; the backend-testing conventions are in this file — see [Testing](#testing).) A change is not done until it ships with tests that you have actually run and watched pass. A coder who can't test their own change can't verify it either.

**Verify a dispatch spec's library-behaviour claims against the library before building on them.** A spec can be wrong about how a dependency actually behaves, not just about what the code should do — the multi-step-subagent spec once was wrong three times (`Tool.from_schema` doesn't enforce `required`; a `ModelRetry` doesn't increment `usage.tool_calls`; an exception class was defined twice, so one catch site missed a raise from the other) and the coder caught each by checking the library directly rather than trusting the spec.

## Reporting done — the verification rule

**A "done" report is invalid unless it contains the verbatim output of the commands you ran.** Not a summary, not "tests pass" — the actual pass counts and the actual pre-commit output, pasted.

- If you could **not** run the tests (OOM, missing service, broken env), **say so explicitly and prominently.** An unverified change reported as done is worse than a change reported as blocked, because it silently consumes someone else's trust.
- Never imply a result you did not observe. "Should pass" is not a result.
- Do **not** bypass the pre-commit hook (`core.hooksPath=/dev/null`, `--no-verify`) under any circumstances. If a hook blocks you, fix the cause or report the blocker.
- **Get a commit message's claims right before you push — a pushed commit message can't be amended.** A claim like "pre-fix-red" (reverted to the actual pre-fix code) is a different, stronger claim than "mutation-red" (a coverage gap surfaced only by deliberately breaking code the fix itself never touched) — don't conflate them, and verify which one you actually did before it's permanent.
- **Run every test and every commit in the FOREGROUND. Never background them, never poll for them.** No `run_in_background`, no `&`, no Monitor/watch loop, no "I'll wait for the run to finish." **If you ever find yourself ending a turn in order to wait for a result, you have already made the mistake** — the run dies with your turn and you have nothing to report. Use the Bash tool's **`timeout: 600000`** (10 minutes) and let the call block. The **full** backend suite does not fit one call: it is 10,800+ tests, about 65 minutes serially and 17–20 minutes as `pytest -n auto --dist loadfile backend/tests/` with 4 workers on a 4-core machine (measured 2026-11-05). Run the files you touched first, then either the parallel run wrapped in `timeout` inside one call when the push lock is free (it uses four cores and about 5 GB, so never beside another suite or a hook), or foreground slices that each fit (`backend/tests/unit`, `backend/tests/contracts`, then `backend/tests/integration` split by file groups). Only the **pre-push** hook runs the whole suite (pre-commit runs linters only), and the thinker runs that push. A tool-call timeout is recoverable — just re-run it with the right `timeout`; an abandoned background job is not.
- **Running one frontend package's tests (`npx vitest` / `npm run test` inside `packages/chat-ui`, `apps/web`, …) uses the BUILT `dist/` of its workspace dependencies; it does not rebuild them.** After a merge that changed `packages/api-client` (or any other workspace package), run `npm run build` in that package first, or use the root `npm run test` (turbo builds dependencies first). A stale, gitignored `api-client/dist` older than a new client method made `ChatScreen.summaryNote` fail with "The summary could not be loaded." and was filed as a master bug (closed: no defect).

This rule exists because it has been broken repeatedly: agents have handed back test files that could never have passed (a fixture whose key format didn't match the code under test; a `next/navigation` mock that returned a fresh object every render and sent the component into an infinite fetch loop until the heap died), and agents have reported success while waiting on a background test run that never completed. Both cost a full review cycle to catch. **The background-run failure keeps recurring** — each time the agent ended its turn with some variant of "waiting for the test run", each time the work was left uncommitted for someone else to rescue. It is the single most repeated process failure in this repo, which is why the foreground rule above is absolute rather than a preference.

## Frontend Rules

### One React component per file

Every React component must live in its own dedicated file. Never define more than one component in a single `.tsx` file.

**Correct:**
```
components/
  ProviderCard.tsx      ← exports one component
  AddProviderModal.tsx  ← exports one component
  ModelRow.tsx          ← exports one component
```

**Wrong:**
```tsx
// providers/page.tsx — DO NOT DO THIS
function ProviderCard() { ... }
function AddProviderModal() { ... }
function ModelRow() { ... }

export default function ProvidersPage() { ... }
```

This applies to:
- Named function components
- Arrow function components assigned to a const
- `export default function` page components

**Enforced** (since 2026-06-18): a **pre-commit hook** `check-single-component` runs `scripts/check-single-component.mjs` (AST-based; via `npm run lint:components`) and blocks a commit if any `.tsx` declares more than one component (a PascalCase function/const that returns JSX, incl. `memo`/`forwardRef`/`lazy` wrappers). Biome's `correctness/noNestedComponentDefinitions` additionally forbids defining a component inside another component's body. Run `npm run lint:components` before reporting done on any frontend change.

No inline-helper exception: extract the second component to its own file. (Helpers that aren't components — lowercase names, or functions that don't return JSX — are fine and not flagged.)

**No dialog with typed input** (hardened to also cover the repo's own wrapper-component idiom): a **pre-commit hook** `check-no-dialog-inputs` runs `apps/admin/scripts/check-no-dialog-inputs.cjs` (AST-based, resolves import aliases; via `npm run lint:no-dialog-inputs`) and blocks a commit if any `role="dialog"` subtree under `apps/admin` (any `ConfirmModal` — including a renamed import — or a literal `role="dialog"` element) contains a typed-input descendant: an intrinsic `<input>`/`<select>`/`<textarea>`, this app's own `Input`/`Select`/`Textarea`/`Field`/`Combobox`/`ModelSelect` wrapper components, or one reached only via a JSX-valued attribute (e.g. `description={<input/>}`). A plain yes/no `ConfirmModal` — the majority of real usage — is unaffected. Run `npm run lint:no-dialog-inputs` before reporting done on any frontend change that touches a dialog.

**Sharp corners**: a **pre-commit hook** `check-radius` runs `apps/admin/scripts/check-radius.cjs` (line-scan + file-scoped allowlist, same shape as `check-colors.cjs`; via `npm run lint:radius`) and blocks a commit if any `.tsx` under `apps/admin` uses a `rounded-{sm,md,lg,xl,2xl,3xl}` Tailwind utility (unconditionally forbidden — the admin design draws sharp corners everywhere) or an un-allowlisted `rounded-full` (a badge/pill should be `rounded-none`; `check-radius.allowlist.json`, same directory, documents the genuine exceptions — toggle-switch knobs, a radio indicator, a status dot, an identicon avatar — each with a `reason`, and fails on a stale entry). Run `npm run lint:radius` before reporting done on any frontend change that touches admin styling.

**No hand copies of the brand tokens**: a **pre-commit hook** `check-brand-copies` runs `scripts/check-brand-copies.mjs` (also a CI Lint step; via `npm run lint:brand-copies`) over every app and package except `packages/brand`, and blocks a commit that redeclares a `--color-*` custom property, hard-codes a hex equal to a brand token value (a `var(--color-x, #hex)` fallback included), or, in `apps/mobile`, spells a brand colour as an `rgb()` triple instead of `withAlpha(colors.x, a)` from `@collhive/brand/colors`. Why: the desktop renderer's "keep in sync manually" copy kept shipping the old 2.4:1 muted text and 8% borders after the brand fix landed; only a manual check caught it. Read the token instead; a genuine exception goes in `scripts/check-brand-copies.allowlist.json` with a `reason` (stale entries fail).

### Toggle one stable tree, don't conditionally render two different ones

Rendering two structurally different trees for two UI states (e.g. a loading skeleton vs. the real chrome) makes React remount every child on the flip — losing component state and re-running every child's mount effects (the duplicate network requests in one admin-shell bug had a second, independent cause — `useClient()`'s memo churn). Prefer one stable tree with CSS `visibility`/`opacity` toggling the chrome and a `position:fixed` sibling for a loading overlay, so children never reparent.

### `useRef(true)` mount-once guards are unsound under StrictMode

A bare `useRef(true)` "run this once on mount" guard is consumed by the *first* of StrictMode's two mount firings, so the guard does not protect the *second*, real firing — it silently re-runs "once" logic a second time. Key such guards on stable identity + last-recorded state instead of a boolean ref, and test them by rendering under `<StrictMode>`.

### A segment-level `not-found.tsx` needs a catch-all route to be reached

A segment-level `not-found.tsx` is necessary but not sufficient for "catch every unmatched URL under this segment" — it needs a catch-all route (or an explicit `notFound()` call from every leaf) to actually be reachable, because a URL matching no page anywhere falls straight through to Next's built-in root 404 without ever entering the segment's own render tree. Reasoning about App Router semantics from memory got this wrong the first time; only a live build + curl caught it.

### Run `biome --write` on the files you changed, never on a directory

`biome check --write packages …` reformats every file biome formats, including ones you never touched. `packages/brand/src/tokens.css` is not in biome's format, and the brand tests parse it line by line. So a whitespace-only reflow of it, staged with `git add -A`, passed the pre-commit hook but failed `turbo test` in the pre-push hook. Pass biome the exact paths you edited, and check `git diff --stat origin/master` for files you didn't mean to change before committing.

### Duplication report (jscpd)

`npm run lint:dupes` runs **jscpd v5** (the Rust engine) over `apps`, `packages`, `backend` and `scripts`, in TypeScript, TSX, JavaScript and Python, driven by the repo-root `.jscpd.json`. It prints the clone list and a per-language table, and writes `reports/jscpd/jscpd-report.json` (gitignored).

- **Left out, so the numbers are shipped code:** tests (`**/tests/**`, `**/*.test.*`, `**/*.spec.*`, `**/e2e/**`, `**/test-support/**`, `**/testing/**`, `vitest.*`, `playwright.config.*`, `conftest.py`), generated types (`packages/types/generated`, `*.gen.ts`, `openapi.json`, `*.d.ts`), Alembic migrations (`backend/db/migrations`), `node_modules`, virtualenvs and build output. Tests were over 95% of the first run's findings (repeated setup) and nobody merges those.
- **Minimum block 70 tokens** (`minTokens`): below it the report fills with import lists and prop spreads; at 70 a hit is about a dozen lines, which is where a shared component or function starts to pay. The number decides what counts, so change it only with the baseline below.
- **Report-only.** It exits 0 with findings (no threshold, no `exitCode` in the config) and non-zero only when jscpd itself cannot run (a broken `.jscpd.json` exits 1, and `failOnEmpty` makes a scope that matches no file exit 1 too). It runs in CI in the "Code-health reports" job, which uploads the JSON as the `jscpd-report` artifact. No gate: a ratchet that fails on a new copied block is a later decision for the maintainer.
- **The rule for a finding:** a real copy (the same table block, form, hook or service logic pasted into a second place) is merged into a shared component or function. Never add an ignore just to quiet the report; an ignore in `.jscpd.json` names its reason (a generated or vendored path, a file that cannot be shared and why).
- **Baseline (2026-12-25, master at the time):** 160 clones, 2,580 duplicated lines of 298,796 (0.86%) across 1,250 shipped files. By language: tsx 59 clones / 1,260 lines (1.60%), python 87 / 1,102 (0.59%), typescript 9 / 136 (0.45%), javascript 5 / 82 (3.38%). A new change should not raise these.

### Dead-code detection (knip + vulture)

Two **report-only** commands (exit 0, not in `turbo` or pre-commit; they run in CI, with the duplication report, in the "Code-health reports" job, which prints them and never fails on findings, only when a tool cannot run; a gate needs the maintainer's sign-off) find what ruff's per-file F rules cannot: a file, export or symbol nothing else uses.

- `npm run lint:deadcode` runs **knip** over `apps/{admin,web}` and `packages/*`, driven by `knip.json` (Next.js, vitest and Playwright entry points are detected; only `scripts/*` is an explicit entry, so an orphan helper under `e2e/` or `test-support/` is reported; `packages/types/generated` counts as a user but is never a target). It reports unused files, exports, types, dependencies and unlisted dependencies/binaries.
- `npm run lint:deadcode:py` runs **vulture** over `backend/` through `scripts/check-deadcode-py.py`, configured by `[tool.vulture]` in `pyproject.toml`. The floor is confidence 60, the only level that reports unused functions, classes and variables (80+ finds only unused imports, arguments and unreachable code). Tests are scanned as users but never reported. The script skips the fields, columns and members of pydantic, SQLAlchemy and Enum classes, since those are read by reflection; Alembic migrations are excluded; route handlers, `@admin_tool`, validators and pytest fixtures are covered by `ignore_decorators`.
- **Whitelist rule:** `scripts/vulture_whitelist.py` lists the rest that a framework reaches by name or callback signature. Every entry (or group) carries a reason. Never whitelist a name just to quiet the report; a symbol nothing reaches is deleted, not listed. The same goes for `knip.json`: fix a wrongly reported file by configuring the entry point, not by ignoring the finding.
- Remaining `knip.json` ignores, with the reason: `@biomejs/biome` (run through `npx` in pre-commit, never imported); `tailwindcss` in `apps/{admin,web}` (reached only through CSS `@import`); binaries `psql` (e2e fixtures), `tsc`, `lint-imports` (Python tool) are not npm packages.
- `lint:deadcode:py` exits 0 on findings and 1 only when vulture could not read or parse a file (an incomplete scan); it needs the venv with the dev lock (vulture): the npm script prefers `.venv/bin/python` when it exists, else `python3`.
- Baseline when introduced (2026-12): the unused-file count is zero; export/symbol findings are tracked, not yet removed. Don't add new unused files.

### Frontend testing — sociable strategy (vitest)

Frontend tests use **vitest + @testing-library** (harness; per-package `vitest.config.ts`, run via `npm run test` → `turbo run test`, which also gates the `turbo-test` pre-commit hook + CI). Write **sociable** tests, not solitary ones:

- **Keep collaborators real.** The "unit" is a cluster of real objects exercised through behavior — hooks, reducers, context providers/adapters, components, and pure utils run *for real* and call each other. Don't replace an internal collaborator with a `vi.fn()` stub just to isolate the one under test.
- **Mock ONLY at true external seams** — the edges the process genuinely can't run in a test: outbound `fetch`/HTTP, the `WebSocket` transport, expo/native modules (`expo-*`), browser APIs (`clipboard`, `window.open`), and time/randomness. Everything inside those edges stays real.
- **Litmus test:** prefer driving the real entry point with a faked seam. E.g. test `useChatEngine`'s local-dispatch routing by rendering the *real* hook with a *real* `PlatformAdapter`, faking only the `WebSocket` — assert the `local_dispatch_request → onLocalDispatch → local_dispatch_result` round-trip through real code, rather than asserting a mocked adapter was called.
- Over-mocking internal collaborators is a review smell: it couples the test to structure and stops catching integration regressions. If a test mocks something that isn't an external seam, that's a flag.
- **Mocking `WebSocket` at the transport seam verifies message content, not connection-lifecycle correctness.** Stale-socket races, a missing generation guard, an effect re-running on identity churn all pass a green sociable-WS test — reason those through directly in the diff; don't treat a passing test as covering them.
- **When mocking `fetch`, prefer a URL-routing `mockImplementation` over a fixed sequence of `mockResolvedValueOnce` calls.** The latter is call-order-dependent and breaks silently (or masks a real bug) the moment the code's call order shifts.

### Real network is blocked in vitest — mock `fetch`, don't skip it

`vitest.setup.ts` (loaded by all 7 vitest configs) installs a guard that makes any REAL outbound `fetch` throw immediately, naming the URL: `Real network fetch to <url> blocked in tests — mock it`. Only `data:`/`blob:` URLs pass through untouched; everything else — absolute `http(s)://` *and* relative paths (which resolve against the jsdom origin, i.e. exactly the case where a test would otherwise hit a live `localhost:8000` backend) — throws. The guard re-asserts itself in a `beforeEach` if something resets `globalThis.fetch` back to the real implementation, but does not touch a `fetch` that's already been mocked (the common `vi.hoisted(() => vi.stubGlobal("fetch"...))`-once-then-`mockReset()`-per-test pattern keeps working untouched).

Why this exists: `packages/api-client/src/http.ts` used to bind `globalThis.fetch` at module-import time (to a live per-call lookup), so a test that swapped `globalThis.fetch` for a mock in `beforeEach` could silently miss its own mock and hit a real backend instead — passing for the wrong reason, sometimes with a wrong mock shape nobody caught (`ChatScreen.localFile.test.tsx` mocked `{items:[],total:0}` against a real shape of `ConversationSummary[]`). If your test suite starts throwing this error, it means the fetch mock never engaged — fix the seam (stub `fetch`/`globalThis.fetch`, or inject a custom `Transport`), don't work around the guard.

### One exact React across the monorepo

`apps/web` and `apps/admin` pin `react` and `react-dom` to **the same exact version** (19.3.0). Never bump React in one app alone or with a `^` range: two copies in `node_modules` break hooks across `packages/chat-ui`; check `npm ls react react-dom` shows one version. A stale nested `apps/*/node_modules/react` entry can survive in `package-lock.json`; remove it and reinstall. Why: an Expo SDK step broke on a hoisted `react` 19.3.0 next to `react-dom` 19.2.6 until every app was pinned to one version. When the parked mobile app returns, its Expo SDK's React Native decides the version (`npx expo install --fix`), and every app moves to it in the same commit.

### Worktree setup that survives the pre-push hook (set 2026-09-02, after three failed pushes on one slice)

The pre-push hook runs the full backend suite, `turbo test` (which runs codegen) and `tsc-e2e`. All three resolve tools from **your worktree's own `node_modules`**, so an incomplete tree fails the push in ways that look like code errors and aren't:

**Before your first `git push`, wait until no other pre-push hook is running anywhere on this host (set 2026-09-03).** The hook is a full backend suite, `turbo test` and `tsc-e2e` (see below); two of them at once on this four-core box can push each other past the tool's 10-minute foreground ceiling and die. A hook — not just its `pytest` phase — is one `pre_commit hook-impl` process, alive for the whole run, so gate on that, not on `pytest`:

```bash
for p in $(pgrep -f 'pre_commit hook-impl.*pre-push'); do case "$(cat /proc/$p/comm 2>/dev/null)" in python*) ;; *) continue;; esac; c=$(readlink /proc/$p/cwd 2>/dev/null); [ "$c" = "$PWD" ] || { echo "other hook: $p ($c)"; exit 1; }; done; true
```

The `comm` guard is load-bearing for the same reason as the coordinator's loop in `docs/claude-roles/CLAUDE-THINKER.md` — a bare `pgrep -f` also matches the shell running the check — and comparing against `$PWD` covers the main checkout as well as the worktrees. Poll every 30 s in foreground calls of at most 10 minutes each (`timeout: 600000`), up to two of them. A reviewer's or the coordinator's own suite in another tree is not a hook and will not block you — but it loads the box the same way, so a push started beside one is slower and may still time out (`pgrep -fa 'pytest backend'` to see them). If your push times out anyway, do the mid-hook recovery in the bullet below **first** — kill your orphaned `pytest` by PID, then re-migrate or drop/recreate your test database — then re-check the gate and try **once** more. If that attempt also times out, stop and report "committed, not pushed — branch, SHA, worktree"; the coordinator queues the push from inside your worktree.

- **Run a real, complete `npm ci` in the worktree.** Do not symlink the main checkout's `node_modules` — it drifts behind master (it was missing `@playwright/test` merged) and `npm install --workspace … --no-save` silently replaces the symlinked tree with only that dependency. Verify before your first push: `ls node_modules/.bin/openapi-ts node_modules/@playwright/test/package.json` — both must exist.
- **Never install Python packages into the shared venv from inside a worktree (2026-09-08).** Worktrees symlink `.venv` to the main checkout's `.venv`; a `pip`/`uv pip install` run through that symlink writes console-script shebangs (`.venv/bin/lint-imports`, `.venv/bin/import-linter`) pointing at the *worktree's* path, and when the worktree is removed after merge every later commit in every branch fails with `cannot execute: required file not found` from the import-linter pre-commit hook. Installs are the thinker's call and run from the main checkout (`uv pip sync --require-hashes backend/requirements-dev.lock`); if a branch needs a package the lock does not have, create a branch-local venv inside the worktree under another name (`uv venv .venv-branch && uv pip sync --python .venv-branch/bin/python --require-hashes backend/requirements-dev.lock` plus the new package — the `--python` flag is load-bearing: without it uv resolves the cwd's `.venv`, i.e. the shared one) and put its `bin` first on PATH for the tests and the pre-push hook — never write into the shared one.
- **Build `@collhive/api-client` before running `apps/admin` vitest *directly* in a fresh worktree** (`npx vitest run` / `npm run test --workspace apps/admin` — the pre-push hook's `turbo test` builds it itself, so this is the dev-loop path only). Its `dist/` is not checked in. Use `npm run build --workspace packages/api-client` and confirm `packages/api-client/dist/index.cjs` exists. Do **not** reach for `npx turbo run build --filter=@collhive/api-client` in a worktree that has no `.venv` symlink: that task depends on `@collhive/types#codegen`, which runs `.venv/bin/python3 backend/export_openapi.py` and fails loudly (`exit 127`), so the api-client build is *skipped* — the tail reads `Tasks: 1 successful, 2 total` and is easy to misread as a partial success (the thinker did). Without the dist, most `apps/admin` test files fail to *load* (`Failed to resolve import "@collhive/api-client"`) with zero tests failing — a collection error that looks like a broken branch and isn't.
- **Push in the FOREGROUND with a long timeout (`timeout: 600000`), never backgrounded (corrected 2026-09-03; this replaces the earlier "push from a backgrounded shell" advice, which was right for the coordinator and wrong for coders).** A coder's backgrounded push dies when its turn ends; four in a row this week ended their turn "waiting for the push notification" and none of those pushes landed. The hook takes ~8 minutes alone and longer under load. If it cannot finish inside the foreground limit, do **not** retry in the background; you get **one** further foreground attempt, after the mid-hook recovery at the end of this bullet, then report **"committed, not pushed — branch `<name>`, SHA `<x>`, worktree `<path>`"** and stop. The coordinator then pushes **from inside your worktree, with your test-DB vars exported** — the pre-push hook tests the working tree `git push` is invoked in, never the pushed ref, so a push from any other checkout would run a green hook against the wrong code (and a bare SHA cannot create a remote branch). Never `--no-verify`. If a push of yours died mid-hook: `pgrep -fa pytest`, kill any orphan of yours **by PID** (not `pkill -f`, which matches your own shell), then re-migrate or drop/recreate your test database before anything else touches it.
- **Export the test-database vars in the shell you push from.** The hook's pytest uses the ambient environment; without `TEST_DATABASE_URL`/`TEST_DATABASE_URL_ASYNC` it falls back to the default URL, whose database (`collhive_test`) was deliberately dropped on 2026-09-05 — the run fails fast with `database "collhive_test" does not exist` instead of silently sharing a database with someone else's run. That failure is the guard working, not a broken host: export `TEST_DATABASE_URL` and `TEST_DATABASE_URL_ASYNC` (and `DATABASE_URL` for any alembic command you run outside pytest) and retry.
- **`PGDATABASE` is IGNORED by the test suite and by Alembic — it selects nothing here** (`PGHOST`/`PGUSER`/etc. ARE honoured — see below). The database is chosen only by `TEST_DATABASE_URL`/`TEST_DATABASE_URL_ASYNC` (pytest — read in `backend/tests/integration/conftest.py`, both hardcode a dbname in the URL string itself, defaults in `backend/db/constants.py`) and `DATABASE_URL` (Alembic). Setting `PGDATABASE=collhive_test_g` and believing your suite is isolated is a silent no-op: the suite still uses the default URL (since 2026-09-05 that fails fast because `collhive_test` no longer exists; before that it silently ran against the shared database). `PGHOST`/`PGUSER` are a different story — the default URLs are HOST-LESS, USER-LESS unix-socket URLs (`postgresql+asyncpg:///collhive_test`), so libpq/asyncpg fall back to those env vars normally; only the dbname is always spelled in the URL itself, so only `PGDATABASE` is the footgun. On 2026-09-05 a coder's entire session did exactly this — every "isolated" run that session reported was actually against `collhive_test`, and a background pytest killed mid-`DROP SCHEMA public CASCADE` left it schema-less. Export all three URL vars in every command (`TEST_DATABASE_URL=postgresql:///<db> TEST_DATABASE_URL_ASYNC=postgresql+asyncpg:///<db> DATABASE_URL=postgresql+asyncpg:///<db>`), and on your first command of a session, verify you actually landed on the right database with a live probe (e.g. `psql -d <db> -Atc "select count(*) from pg_stat_activity where datname='<db>'"` while a test runs) — don't trust the env var alone.
- **Parallel test runs.** `pytest -n auto` gives each worker its own copy of your test database, `<your db>_gwN`, made from it as a template and dropped at the end; never point another run at those names. Your role needs CREATEDB. `PYTEST_WORKERS=0` runs serially. Two rules keep a test parallel-safe:
  - **Its id and its outcome must not depend on run order or randomness.** Workers collect separately and abort when their test lists differ, so never put a `uuid4()` or other random value in a `parametrize` id (a random persona id in `test_resume_state` aborted whole runs). Unit files also run interleaved with integration files, so a test must not rely on the schema or connections another directory left behind.
  - **Mark a test `serial` only when it cannot share the host, and say why in the marker's comment.** Serial tests run alone after the parallel pass, and a failure there is never retried, so a race hidden there stays hidden (no test is marked `serial` today, and a parallel run skips the pass when none is; `test_lifespan_shutdown_drain.py`, the last one, left once its stray was found to be a test-wide count, not a drain defect). Fix a race in the test instead: retry until the condition holds, as `answer(..., wait_for_start=True)` in `test_paused_turns.py` calls `run_queued` until the attempt starts. One "flaky" paused-turns test was a one-shot `run_queued` racing a hand-back. `drain_chat` is not that pattern: it stops on the first round that starts nothing.
  - **Nothing may hold a connection to your base database during a parallel run.** The run checks first and stops naming who is connected (a stray `psql`, a dev server), because Postgres refuses to copy a database in use.
- **A migration test starts from `migrated_db("<rev>")`, never from a replay.** `def test_x(migrated_db): db = migrated_db("0181")` returns a private database, copied with `CREATE DATABASE ... TEMPLATE` from `<test db>_at_0181_<hash>` (built the first time any test asks, from the nearest lower template, shared by all workers and concurrent runs on that database, keyed by a hash of the migration files below that revision, so an edited migration gets its own template), with `db.sync_url`, `db.async_url` and `db.cfg` (an alembic config for it); use `"head"` for the newest. Seed, then `command.upgrade(db.cfg, "0182")`, check, `downgrade`. The copy is dropped when the test ends, so write no `DROP SCHEMA` and no `Config("alembic.ini")` of your own, and do not `upgrade(..., "head")` just to leave the database tidy (the guard cannot check that last one; upgrading to head as the thing under test is fine): before this every migration test replayed ~190 migrations twice for a one-second check (18 min of the pre-push hook, growing with each migration). `test_migration_tests_use_templates.py` fails on `DROP SCHEMA`, a hand-built `Config`, `downgrade(..., "base")`, `migrated_db("0001")` and any use of `empty_db`; only the one empty -> head -> base test (`empty_db`) may start from nothing. Nothing may hold a connection to a template (Postgres refuses to copy it), so dispose every engine you open on a copy. Concurrent runs on one database share about 100 templates, about 1.1 GB of disk, plus any stale-hash ones until the last run out. A process drops `<test db>_at_*` only when no other run on that database is live (a shared flock), so leftovers of a killed run go at the next run's first migration test, never under a running one.
- **Real-Docker tests share one daemon and one host-wide uid space.** `RLIMIT_NPROC` counts a uid across the host, and every `SandboxService` hands out call uids from `200000` up, so two tests' sandboxes ran calls as the same uid: one test's fork bomb left another's call with `sh: Cannot fork` and an empty stdout. The autouse fixture in `backend/tests/integration/conftest.py` gives each `*_docker.py` test its own block of uids (`backend/tests/fixtures/docker_uids.py`) and, after it, removes every container and network carrying the runner ids that test made (a failed test used to leave `sleep infinity` sandboxes behind). In such a test, list only your own runner's resources (filter on the `collhive.runner_id` label), never `containers.list()` or `networks.list()` daemon-wide, and take a uid from `uid_min()`, not `SERVICE_CALL_UID_MIN`.
- **Report every flaky test you meet, even one unrelated to your change** (a test that failed and then passed alone): name it, give its failure verbatim and its pass rate alone. The thinker files it as a `flake-test` issue (maintainer, 2026-11-05). Never retry it silently.
- **Never run the full suite while another suite runs on this host** (yours or anyone's). A memory-tight machine SIGKILLs pytest under memory pressure (`exit code -9`); the survivors then fail with `relation "..." does not exist` — that wave is the environment, not your change. Check `pgrep -fa 'pytest backend'` first.
- **A Studio Assistant tool field that carries a secret value (a secret, a token, a credential) must be declared in `AdminTool.secret_args`.** That keeps it out of the trace, the confirm card and the stored conversation; `test_assistant_secret_args.py` fails on an undeclared secret-shaped field, nested ones included (`secret_args` names top-level fields only). Without it, `create_mcp_server` / `update_mcp_server` wrote `static_api_key` and `oauth_client_secret` into `audit_trace_events` in plain text before they were declared.
- **Wrap every hand-run Docker probe in a deadline: `timeout <seconds> sg docker -c 'docker run --rm --stop-timeout 5 …'`.** Outside the runner nothing stops a container that never exits (no call timeout, no per-uid cleanup), and a process starved on purpose, such as Node under `prlimit --data` of a few MiB, can hang instead of crashing. In one set of memory probes a `docker run` hung for 27 hours (found 2026-11-03), which kept its shell open, kept the coder's task counting as live, and held memory on the box. If a probe does hang, read `docker logs` and `docker top` before removing it, so the cause is known, then remove the container by id.
- **Never run `pre-commit install` (or otherwise touch git hook config) from inside a `git worktree`.** `.git/hooks/` is the git common dir, shared by every worktree of the checkout, so installing from one worktree installs for ALL of them — including whatever another agent is doing concurrently. Verify with `git rev-parse --git-common-dir` before touching hook setup, and install from the main checkout.
- **An already-installed pre-commit hook does not pick up a newly-added stage on its own** — `default_install_hook_types` is read at install time, not from the config file at commit time. After a stage change (e.g. moving a hook from `pre-commit` to `pre-push`), re-run `pre-commit install` from the main checkout, or the hook silently keeps its old wiring and pytest ends up running at neither stage.

### e2e (admin portal) — Playwright, local and in CI (non-blocking)

`apps/admin/e2e/` is a browser-level harness for the admin portal — the layer vitest's sociable-but-mocked-fetch strategy structurally cannot reach: the real Next.js router, a real running backend, real HTTP status codes. It exists because three cross-seam bugs each shipped invisibly through green unit/integration suites — for the full case and the decision record.

**Scope, deliberately narrow (don't widen without a new decision):**

- `apps/admin` (admin portal) only — no Electron, no chat shells (`apps/web`'s own harness, is the second consumer of the shared mock LLM server below, not part of this one).
- A real Studio Assistant turn now needs no live LLM either — see "Mock LLM provider" below. Where a test only needs an assistant *effect* with no real turn behind it (e.g. an isolated frontend-focus check), injecting the WS `action` frame directly (`e2e/fixtures/wsAction.ts`) is still the right, cheaper tool — use the mock LLM provider when the thing under test IS the turn (routing, tool selection, the confirm gate), and frame injection when it isn't.
- **Running the specs against live servers is not wired into `turbo test` or the pre-commit hook**; it needs a live backend + a live `next start`. Run it by hand, or let CI do it: `.github/workflows/e2e.yml` runs both suites (one job each, through `scripts/e2e-up.sh`, `e2e-run-suites.sh <admin|web>` and `e2e-down.sh`) on pull requests that touch the apps, packages, backend or e2e scripts, on every push to master, nightly and on demand. It is a **non-blocking check** (not in master's required checks, decision 2026-12-14): a red e2e run shows on the PR but does not stop the merge. (The specs' *types* are checked on every `git push` — see "Typechecking the specs" below.)
- **Reading a red e2e run:** open the failed job's log (the list reporter names each failing spec), and download the `e2e-admin-failure` / `e2e-web-failure` artifact (kept 14 days): the Playwright HTML report (`playwright-report/`), the traces and screenshots of every failed test (`test-results/`, open a trace with `npx playwright show-trace <trace.zip>`) and the server logs (`.e2e/*.log`). `apps/web/e2e/runner-workers.spec.ts` skips itself there (it needs a backend started with `E2E_BACKEND_PROCESS_ROLE=web`). The suites run with no retries; a flaky spec gets its own issue and is fixed, never retried. CI reaches Postgres over TCP with a password by exporting `PGHOST`/`PGPORT`/`PGUSER`/`PGPASSWORD` (every client in the harness reads them; the scripts need no CI-specific URL). To make the workflow required: it has to stay green on master for a while (the nightly run shows this), then the maintainer adds `E2E (admin)` and `E2E (web)` to master's required status checks.

**How to run it — two commands, on any machine:**

```bash
make e2e-up          # createdb + migrate + start backend/admin-portal/employee-web-app
npm run test:e2e     # (from the repo root, or --workspace apps/admin)
make e2e-down        # stop what e2e-up started; leaves the database in place
```

or, to do all three (plus the employee web app's suite below) in one shot and always tear down after: `make e2e`. Both targets are idempotent — re-running `make e2e-up` against an already-up environment reuses it and says so; ports and the database name are overridable (`E2E_DB`, `E2E_BACKEND_PORT`, `E2E_ADMIN_PORT`, `E2E_WEB_PORT`, …, see `scripts/e2e-env.sh`). This closes the exact bug that used to greet a fresh machine — `npm run test:e2e` failing with `database collhive_e2e does not exist` because nothing had created or migrated it, and nothing had started the two servers either. `make e2e` also tears down on Ctrl-C/SIGTERM, not just a suite's own failure — a `trap` around the suites step runs `e2e-down` before exiting, since `nohup` alone only protects the started servers from SIGHUP, not the SIGINT a Ctrl-C sends to the whole foreground process group.

**What `make e2e-up` actually does** (`scripts/e2e-up.sh` — read it for the literal commands; this is the reference, not a second implementation to keep in sync by hand):

```bash
# 1. Backend, against its own dedicated database (never `collhive`; for pytest use your assigned collhive_test_a..g — the shared `collhive_test` no longer exists; e2e uses a separate collhive_e2e* database, below).
#    Always run `alembic upgrade head` — not just "if it already exists": a
#    freshly-`createdb`'d database has no tables at all, and skipping this
#    on a fresh DB fails every spec at once with
#    `relation "roles" does not exist`.
createdb collhive_e2e   # once — safe to skip if it already exists
DATABASE_URL=postgresql+asyncpg:///collhive_e2e alembic upgrade head   # always
DATABASE_URL=postgresql+asyncpg:///collhive_e2e \
DEV_AUTH_BYPASS=true PUBLIC_URL=http://localhost:8000 ENVIRONMENT=dev \
PGCRYPTO_KEY=dev-pgcrypto-key-change-in-prod \
WEB_SESSION_SIGNING_KEY=e2e-dev-session-signing-key-not-for-production-use-only-local \
uvicorn backend.main:app --port 8000
# MESSAGE_ENCRYPTION_KEY is deliberately OMITTED — leaving it unset makes
# the dev default (backend/constants.py::DEFAULT_MESSAGE_ENCRYPTION_KEY)
# apply on both sides (this process and any fixture that derives a
# per-user DEK, e.g. apps/web/e2e/fixtures/seedDelivery.ts). Do
# not write a `MESSAGE_ENCRYPTION_KEY=<32-byte-hex>` placeholder here: two
# reviewers copy-pasted one in literally as if it were
# a real value, which breaks decryption the moment the backend and this
# fixture no longer agree on the key. Only set a real value here if you
# also export the identical one wherever a fixture needs to derive the same
# DEK — see `seedDelivery.ts`'s own docstring.

# 2. Admin portal, built for production. `next`/`npx` aren't necessarily on
#    PATH directly — invoke them through npx (or the npm scripts) rather
#    than bare. Turbopack rejects a symlinked node_modules tree in a
#    worktree — use --webpack there; not needed on a normal checkout.
#    BACKEND_URL is read by next.config.ts's rewrites() at BUILD time, not
#    request time — next.config.ts's async rewrites() runs once during
#    `next build` and the resolved destination is baked into
#    .next/routes-manifest.json; `next start` does NOT re-read it. Running
#    the build with no BACKEND_URL (or a different one) than the `next
#    start` below silently proxies /api and /ws to the WRONG backend (every
#    fetch through the app 500s, `ECONNREFUSED`) with no error at build or
#    start time — found running e2e against non-default ports.
#    Set the SAME BACKEND_URL on both commands whenever you use a
#    non-default backend port; on the default :8000 this bug is invisible
#    because the fallback the code reads when BACKEND_URL is unset already
#    happens to be :8000.
cd apps/admin && BACKEND_URL=http://localhost:8000 npx next build --webpack && BACKEND_URL=http://localhost:8000 npx next start -p 3000
# `next start` prints `⚠ "next start" does not work with "output:
# standalone" configuration. Use "node .next/standalone/server.js"
# instead.` — this is benign for local e2e use (verified: the server still
# starts, serves, and the harness's globalSetup reachability check passes
# against it); the standalone server matters for the Docker runtime image
#not for running this harness by hand.

# Then, from apps/admin (or `npm run test:e2e` from the repo root) — either
# way runs the mock LLM server's own `node --test` suite first
# (`apps/admin/package.json`'s `pretest:e2e` chains `test:mock-llm` for the
# apps/admin path; the root `test:e2e` script chains it directly):

# 3. Employee web app — the admin suite's globalSetup also checks the
#    employee web app is reachable (the Users spec drives it), so it is a
#    hard prerequisite of `npm run test:e2e`, not only of the web suite. Same
#    BACKEND_URL rule as the admin build above.
cd apps/web && BACKEND_URL=http://localhost:8000 npx next build --webpack && BACKEND_URL=http://localhost:8000 npx next start -p 3001

npm run test:e2e
```

`make e2e-up` deliberately does NOT start a standalone mock-LLM server — `e2e/mock-llm/server.ts` isn't a persistent service this harness needs running; `npm run test:mock-llm` (chained automatically via each app's own `pretest:e2e`) only runs that file's own `node --test` unit suite, and the real per-run mock server is started ephemerally, in-process, by `fixtures/mockLlm.ts::startMockLlmServer` for the lifetime of one Playwright run.

**`e2e-up.sh` refuses a port it doesn't own, and verifies what it started actually bound it.** The original version recorded whatever PID `uvicorn`/`next start` returned and moved straight to polling for readiness — so a port already held by something ELSE (most realistically `make dev`'s backend on the default `:8000`, against the real `collhive` database, which also passes the `dev_auth_enabled` check since dev-bypass is the normal local setup) made the new process die `EADDRINUSE`, the dead PID got recorded as if it were ours, and the readiness poll then succeeded against the FOREIGN server — after which the suites' destructive create/delete fixtures ran against whatever that server was actually serving, with `e2e-up` exiting 0 and `e2e-down` later reporting the (correctly dead) recorded PID as "stale" and leaving the real server untouched. Fixed two ways: before starting a service not already tracked as ours, `refuse_if_port_foreign` checks the port with `ss` and refuses outright if anything is already listening there; after starting one, `verify_started` confirms the recorded PID is alive AND is the one `ss` reports bound to the port. `e2e-down.sh` mirrors this — a missing or stale PID file now also checks whether the port is live and names who's holding it, rather than silently reporting "not running"/"stale" and exiting clean. `e2e-up.sh` also preflights `psql`/`createdb`/`curl`/`jq`/`ss` on PATH — a missing `jq`, in particular, used to make the `dev_auth_enabled` check read as empty output and print a flatly false "something else is on your port" diagnosis for a backend the script had just confirmed it started.

**`make e2e-up` rebuilds both Next apps (~1-2 minutes total) whenever their PID files are absent — even if nothing changed.** This is expected, not a bug: there is no cheap, reliable way to detect "nothing under `apps/admin`(`-chat`) or a workspace package it depends on changed" without risking the opposite failure (serving a stale build silently), so this harness always rebuilds rather than guess. Concretely: `make e2e-down` followed immediately by `make e2e-up` pays this cost again in full, `make e2e-up` run twice in a row (nothing torn down in between) does not (idempotent — see below), and iterating on a spec against an unchanged app is exactly the case `e2e-down`/`e2e-up` should be avoided for — leave the environment up between runs and just re-run the suite.

`playwright.config.ts`'s `globalSetup` checks the database exists (see below), then that the backend and admin portal are reachable, before running anything, and fails fast with the fix rather than letting every spec time out one at a time; it also mints a throwaway session and confirms the backend accepts it, so a `WEB_SESSION_SIGNING_KEY` mismatch (see below) is caught there too instead of surfacing mid-suite as a confusing `401`. `E2E_BASE_URL`/`E2E_BACKEND_URL` override the `:3000`/`:8000` defaults. One worker, no parallel files — the tests create and delete their own admin entities (roles, skills, servers, providers) against a single live backend instance, and a second worker would race on shared state. The same applies across whole SEPARATE harness runs, not just within one: `system_config` is a single row, so two concurrent `npm run test:e2e` invocations against the same `collhive_e2e` database (e.g. two agents running the harness at once) will stomp each other — both the mock LLM fixture's `base_url` repoint (whichever run's ephemeral port loses) and `globalTeardown.ts`'s FK-nulling backstop (which NULLs `system_config` unconditionally, mid-run, from the other invocation's point of view) are per-database, not per-run. Give each concurrent run its own database (`createdb collhive_e2e_<something>`), same as the backend pytest suite's `TEST_DATABASE_URL*` convention.

**A missing OR unmigrated database fails with one message, not a wall of connection errors.** Both `globalSetup.ts` files check, in order, that the target database exists (`fixtures/db.ts::checkDatabase`, a direct `psql` query against `pg_database`) AND that it's been migrated (`checkSchema`, `SELECT to_regclass('public.alembic_version')` — the one table every migration leaves behind) *before* any HTTP probe (`checkDatabaseReady`) — a bare `createdb`'d database (exactly what this doc's own manual recipe below does on its `createdb ... # once` line) would pass an exists-only check and produce the identical wall of `relation "..." does not exist` errors this paragraph otherwise claims to have eliminated, both from the psql-based fixtures and from every `globalTeardown.ts` sweep step. Both `globalTeardown.ts` files check both conditions again before running their sweep, as a backstop for the `globalSetup.ts` checks that still `throw` rather than `fail()` (`checkSigningKeyMatches`'s psql call, the inline `dev_auth_enabled` check, and the employee web app's `checkRewriteMatchesBackend`) — Playwright still runs `globalTeardown` after a thrown exception, just never after a `fail()`-triggered `process.exit(1)`. Each of these checks — database-exists, database-migrated, and the pre-existing backend/portal reachability checks — reports via a single `console.error` + `process.exit(1)` (not `throw`), so the failure is one paragraph naming `make e2e-up`, never a stack trace; and each also distinguishes a genuine "not found" from a `psql`-level ERROR (Postgres not running, `psql` missing, a permissions error), since reporting both identically sends an operator chasing the wrong fix.

**Auth:** dev-bypass only (`loginAsDevAdmin` in `e2e/fixtures/login.ts` drives the real "Sign in as dev admin" button), never a real IdP. Where a test needs to authenticate as an employee who *isn't* the single fixed dev-admin identity (e.g. the RBAC-listing test), `e2e/fixtures/db.ts` mints a `users` row + a bearer `web_sessions` row directly via `psql` — there is no admin REST endpoint that assigns a role to an arbitrary user (role assignment happens at SSO login time; see the idp-role-mapping epic note), so this is the one place the harness reaches around the API instead of through it. Its signing key **must** match whatever `WEB_SESSION_SIGNING_KEY` the backend above was started with — `fixtures/db.ts`'s `DEFAULT_SIGNING_KEY` (the exact literal used in the command above: `e2e-dev-session-signing-key-not-for-production-use-only-local`) is what it signs with unless you set `E2E_WEB_SESSION_SIGNING_KEY` to match a different value you started the backend with instead. `globalSetup` verifies this pairing before any spec runs (see above) — don't pick an arbitrary value for `WEB_SESSION_SIGNING_KEY` and expect it to work.

**Spec file names:** a spec is named for what it checks, a descriptive slug (`last-admin-guard.spec.ts`), never led by a ticket number: the name shows in every listing and stack trace, and a number points at a tracker the reader may not see. `backend/tests/unit/test_no_ticket_refs.py` fails on any tracked file or directory whose name starts with a number and a dash (`123-some-check.spec.ts`), anywhere in the tree. Entity names a spec seeds use the spec's slug in place of a number (`E2E last-admin-guard Persona`).

**Naming convention + cleanup:** every entity a spec/fixture creates is named with a prefix — `e2e-` for slug-like `name` columns (roles, providers), `E2E ` for human-readable `display_name`/`name` columns (skills, personas, servers, models, blocks). Each spec cleans up its own entities in a `finally`, seeded from *inside* the `try` so a mid-seed throw still triggers whatever cleanup it can reach. `e2e/globalTeardown.ts` is the backstop for what a per-test `finally` can't reach (a throw before a variable was even assigned, an interrupted run) — it runs once at the end of the whole suite and deletes anything still matching the prefix convention. Keep using the prefix on anything new you add here, or the sweep won't find it.

**Typechecking the specs (runs on every `git push`, not by hand):** `apps/admin/e2e/**` is excluded from vitest collection and `next build`'s typecheck step doesn't reach it either (Next only typechecks files reachable from a page/route) — so nothing catches a broken spec until someone runs the harness against live servers, which nobody does on every change. `apps/admin/e2e/tsconfig.json` (extends the app's `tsconfig.json`, scoped to `e2e/**` only) plus a `tsc-e2e` pre-push hook (`.pre-commit-config.yaml`, seconds, no servers) close that gap: `git push` now fails on a type error in a spec or fixture. Run it by hand with `npm run typecheck:e2e` (or `npm run typecheck:e2e --workspace apps/admin`) — this also typechecks the shared mock LLM server below (`e2e/tsconfig.json`, root-level, separate from `apps/admin`'s own).

**Mock LLM provider — a real turn with no LLM cost.** `e2e/mock-llm/server.ts` (root-level, `node:http` only, no new npm dependency) is a small, deterministic, OpenAI-compatible `POST /v1/chat/completions` server. `npm run test:mock-llm` runs it directly as `.ts` via `node --test` with no build/transpile step, relying on Node's unflagged native TypeScript type-stripping — the root `package.json`'s `"engines": {"node": ">=22.18"}` records that floor. It exists so a spec can drive a REAL turn through the REAL backend — real routing/tool-selection, a real confirm gate, real `navigate_to`/`focus_element` actions — with no real model call: register it as a real `llm_provider` (`base_url` pointed at the mock) + `llm_model`, point whichever system model setting the turn under test resolves at that model (e.g. `admin_agent`; each setting is a model list, `<setting>_models`, and the fixture sets the whole list to that one model), and the backend talks to "a provider" exactly as it always does, unmodified. It is root-level, not under `apps/admin/`, because it is **shared** — this branch's `apps/admin` admin harness is the first consumer, `apps/web`'s chat-shell harness is the second.

- **Why this works:** `backend/providers/registry.py::_build_model` builds the model from the provider row's explicit `kind` (never its name), and `openai_compatible` is `pydantic_ai.models.openai.OpenAIChatModel` + `OpenAIProvider` on the row's `base_url`: plain OpenAI-compatible chat completions. The fixture creates the mock's provider with `kind: "openai_compatible"` (under the stable name `e2e-mock-llm` — see the next bullet on why it's stable, not timestamp-suffixed). Previously the SDK was derived from the name, so the name had to avoid `anthropic`/`google`/`gemini`; it no longer matters.
- **Scripting it:** `server.script([...])` queues `ScriptedResponse`s FIFO — `{type: "text", content}` or `{type: "tool_calls", calls: [{name, arguments}]}` — one consumed per `/v1/chat/completions` request the backend makes (a tool-calling turn needs one scripted response per model round-trip: the tool-call response, then the post-tool-result text response). `server.requests()` returns every request's full decoded body in order, so a spec can assert what the backend actually sent — e.g. that a given tool was in the offered `tools` list, proving the backend really made a tool-calling request rather than the test just being handed a scripted reply with nothing behind it. Running out of queued responses is a loud `500`, not a hang — deterministic by construction.
- **The `apps/admin` fixture, and why the provider/model rows are STABLE, never deleted:** the first version of `apps/admin/e2e/fixtures/mockLlm.ts` created a fresh, timestamp-suffixed provider+model on every call and deleted both in `cleanup()`. That was broken two ways (history; the columns named here were replaced by model lists, whose entry FK is `ON DELETE RESTRICT`, which only strengthens the point): the then `system_config.supervisor_model_id`/`admin_agent_model_id` carried no `ondelete` on their FK, so an interrupted run that never reached `restore()` left `system_config` pointing at a model that could then never be deleted — silently wedging the DB behind `cleanup()`'s own `.catch(() => {})`; and once a spec drives a real turn against the mock, the turn's `audit_tool_calls` row references the model, and audit is append-only (`_check_model_delete_blockers` in `backend/services/llm_models.py` refuses the delete outright), so `deleteModel` would 409 forever the first time any spec actually used it. (`audit_tool_calls` only carries `supervisor_model_id`/`subagent_model_id` — there's no `admin_agent_model_id` column, and only `chat.py`/`automations/runner.py` ever write the table — so this second blocker isn't reachable through *this branch's* `admin_agent_model_id`-only usage; it becomes live once a future caller points `supervisor_model_id` at the mock and drives a real chat turn, e.g. `apps/web`'s persona-selection harness. The stable-row fix has to hold for both fields regardless, which is exactly why `pointModelAtMockLlm` is generic over which field(s) it targets.) Fixed by registering-or-reusing ONE stable provider (`name: "e2e-mock-llm"`) and ONE stable model (`display_name: "E2E Mock LLM"`) by name instead — `pointAdminAgentModelAtMockLlm(client)` (a thin wrapper over the generic `pointModelAtMockLlm(client, fields)`, so a future consumer needing `supervisor_model_id` instead — e.g. `apps/web`'s persona-selection harness — doesn't need a third near-duplicate fixture) points the `admin_agent` model list at it (then the `admin_agent_model_id` column) and returns `{script, requests, restore}` — call `restore()` in a `finally`, always; it puts the prior model id(s) back (including `null`) and tears down only the ephemeral mock HTTP server, never the provider/model rows. Every run still gets a fresh mock server on a fresh ephemeral port, so the stable provider row's `base_url` is repointed to the current run's port on every call. These two rows still follow the harness's `e2e-`/`E2E ` naming convention (so they read as e2e infrastructure), but `globalTeardown.ts` now explicitly excludes them BY NAME from its general prefix sweep, and separately NULLs any `system_config` FK still pointing at the mock model, before its other sweeps, as a backstop for a run killed before its own `restore()` ran — see that file's docstring.
- **Streaming status:** the mock supports BOTH the non-streaming `agent.run` shape (`backend/admin_agent/agent.py`'s tool loop, `backend/agents/llm.py::run_agent_with_retry`, the Supervisor's routing call) and the SSE-streamed `agent.run_stream` shape pydantic-ai's OpenAI adapter uses (`run_agent_streaming`, which the Supervisor's `_answer_directly`/`_synthesise` use for the final user-facing chat answer — always sent with `stream_options: {include_usage: true}`, so the mock always emits a trailing usage-only chunk before `data: [DONE]`). Both were verified directly against this repo's pinned `pydantic-ai`/`openai` versions (constructing the real `openai` SDK's own response pydantic models against this server's JSON, not assumed from the docs) — see `e2e/mock-llm/server.ts`'s module docstring for the exact facts and how they were confirmed. The admin-assistant consumer in this branch only needed non-streaming; a future chat-shell spec exercising `_synthesise` gets the streaming path for free. **Pinned by its own test, independent of the browser harness:** `e2e/mock-llm/server.test.ts` (`node --test`, wired as `npm run test:mock-llm`, run before `npm run test:e2e`) starts the real server and drives both the text and the tool-call streaming shapes over real HTTP, parsing the raw SSE frames itself (indexed `delta` chunks, the trailing usage-only `choices: []` chunk, `[DONE]`) and reassembling the result — plus the empty-queue-is-a-500 case. This branch added a sibling `e2e/tsconfig.json` (root-level, scoped to `e2e/mock-llm/**/*.ts`, distinct from `apps/admin/e2e/tsconfig.json`) so `tsc-e2e` typechecks this test file too — it needed its own config, not a free ride off the existing one, because `server.test.ts` imports `./server.ts` with the literal `.ts` extension (so `node --test` can run it directly without a build step), which `tsc` only accepts under `allowImportingTsExtensions`; the new config sets that, `apps/admin/e2e/tsconfig.json` does not (nothing under `apps/admin/e2e/` imports with an extension).
- **Build-time gotcha if you run the harness against non-default ports:** `next.config.ts`'s `rewrites()` reads `BACKEND_URL` at `next build` time (baked into `.next/routes-manifest.json`), not at `next start` time — see the correction on the run command above.

**Every admin-portal slice adds its own e2e cases to this harness** — that's the standing rule, not a one-off. A new admin page or a new cross-seam affordance (another `AgentAction`, another route) is exactly the class of bug this harness exists to catch; don't let it go stale by only touching it when review finds the next one by hand.

### e2e (web) — the employee chat shell, on the shared mock LLM

`apps/web/e2e/` is the SECOND consumer of the mock-LLM harness above (the FIRST browser-level e2e for the employee chat shell) — built ahead of the persona-selection specs (which need the `conversation_personas` schema, not on master yet) so that work has a proven harness to drop specs into rather than building both at once. Same posture as the admin harness in every way not called out below: not wired into `turbo test`/pre-commit (only `tsc-e2e` typechecks it on push), run in CI by the non-blocking `e2e.yml`, one worker/no parallel files, dev-bypass-only auth, `e2e-`/`E2E `-prefixed entity naming with a `globalTeardown.ts` backstop sweep.

**(one model list per setting):** the `system_config.*_model_id` columns named in the history above are gone. `pointModelAtMockLlm(client, fields)` takes setting names (`supervisor`, `admin_agent`, `guard`, `title_generator`), writes each `<setting>_models` list as the one mock model, and `restore()` puts each whole prior list back (an empty list is the unconfigured state). The model-entry tables' `model_id` FK is `ON DELETE RESTRICT`, so a model any list holds cannot be deleted at all: one more reason the mock provider and model rows stay stable and are never deleted.

**Chaining and the mock:** pointing the `supervisor` list at the mock (`pointModelAtMockLlm`) also sets the workspace's most personas per turn (`chat_max_personas_per_turn`) to 1 and `restore()` puts it back, because the mock plays one scripted response per request: with two personas selected and the default cap, a second persona's step would take the next scripted response (or find none, a loud 500) instead of what the spec scripted. A spec that tests the chained turn passes `{ chaining: true }` and scripts the router's `route`/`done` itself (`chained-personas.spec.ts`).

**What's reused by IMPORT, not copied, and why that's safe:** `apps/web/e2e/fixtures/` imports `adminApiClient` (`../../admin/e2e/fixtures/adminApi`), `psql`/`E2E_DB`/`DEFAULT_SIGNING_KEY` (`../../admin/e2e/fixtures/db`), and the whole mock-LLM wiring — `setUpMockLlmProvider`/`pointModelAtMockLlm`/`MOCK_PROVIDER_NAME`/`MOCK_MODEL_DISPLAY_NAME` (`../../admin/e2e/fixtures/mockLlm`) — directly across the app boundary rather than duplicating them. None of the three carries anything admin-specific: `adminApiClient` is a plain bearer-`"dev"` REST client, `psql`/`E2E_DB` are parameterized by `E2E_DATABASE` (unset only defaults to `collhive_e2e`, never hardcoded), and `pointModelAtMockLlm`'s docstring explicitly anticipated this exact second consumer (`fields: readonly MockTargetField[]` already listed the Supervisor's setting alongside the Studio Assistant's; the values are setting names, `"supervisor"`, `"admin_agent"`, `"guard"`). `apps/web/playwright.config.ts` sets `process.env.E2E_DATABASE = process.env.E2E_DATABASE ?? "collhive_e2e_chat"` at config-module load time — before `globalTeardown.ts`'s static import of `db.ts` ever evaluates that module's own `E2E_DB = process.env.E2E_DATABASE ?? "collhive_e2e"` — so this harness never touches the admin harness's database, PROVIDED `E2E_DATABASE` is left unset in the calling shell (the documented way to run it); an explicit `E2E_DATABASE=collhive_e2e` would defeat the default and is the caller's mistake to avoid, not something the config can override (own `login.ts`, `seedChatSkill.ts`, and `wsCapture.ts` are new, chat-specific, not shared).

**Its own dedicated database — `collhive_e2e_chat`, never `collhive_e2e`.** The two harnesses are never meant to run against the same database (`collhive_e2e` is the admin harness's own, with its own accumulated entities and — per its docstring — possibly other concurrent runs against it); `createdb collhive_e2e_chat` once, `DATABASE_URL=postgresql+asyncpg:///collhive_e2e_chat alembic upgrade head` always (same "fresh DB has no tables" reasoning as the admin harness).

**How to run it — two commands, same as the admin harness:**

```bash
make e2e-up             # (if not already up for the admin harness above)
npm run test:e2e:web    # from the repo root, or `npm run test:e2e --workspace apps/web`
make e2e-down
```

`make e2e`/`make e2e-up` deliberately run **both** suites against **one** shared database and **one** backend (default `collhive_e2e`, not a separate `collhive_e2e_chat`) — a departure from this section's own documented default of two separate databases, made deliberately for this one turnkey path: the split below exists so independent/concurrent harness runs (e.g. two agents) don't stomp each other's single-row `system_config`, but `make e2e` runs the two suites sequentially against one environment it just brought up itself, so sharing is safe and simpler. `E2E_DB=collhive_e2e_mine make e2e` still gets you an isolated pair if you want one; nothing stops you from running `make e2e-up`, then `npm run test:e2e:web` by hand with your own `E2E_DATABASE` pointed at a second, already-migrated database instead, if you specifically want the classic split.

**What `make e2e-up` actually does for this harness** (same script as the admin harness — see `scripts/e2e-up.sh`; shown here against the classic separate-database shape for reference):

```bash
# 1. Backend, against its own dedicated database.
createdb collhive_e2e_chat   # once
DATABASE_URL=postgresql+asyncpg:///collhive_e2e_chat alembic upgrade head   # always
DATABASE_URL=postgresql+asyncpg:///collhive_e2e_chat \
DEV_AUTH_BYPASS=true PUBLIC_URL=http://localhost:8000 ENVIRONMENT=dev \
PGCRYPTO_KEY=dev-pgcrypto-key-change-in-prod \
WEB_SESSION_SIGNING_KEY=e2e-dev-session-signing-key-not-for-production-use-only-local \
uvicorn backend.main:app --port 8000
# WEB_SESSION_SIGNING_KEY here is the ADMIN harness's own literal
# (`fixtures/db.ts`'s `DEFAULT_SIGNING_KEY`), not a web-app-specific one
# (no code in this tree signs with a distinct "-chat-" literal; this
# harness's own specs never call `seedEmployeeSession`). `make e2e-up` starts ONE shared backend for both
# harnesses by default, so it can only be started with one signing key —
# use the admin harness's literal here too if you run this by hand against
# a SEPARATE `collhive_e2e_chat` backend, so a future employee-web-app spec that DOES
# call `seedEmployeeSession` (imported from the admin harness's fixtures,
# see below) signs and verifies against the same key.
# MESSAGE_ENCRYPTION_KEY is deliberately OMITTED here too — see the admin
# harness's own note on this above (backend/constants.py's dev default
# applies on both sides as long as it's left unset everywhere).

# 2. employee web app, built for production. BACKEND_URL must be set at BUILD time,
#    not just start time — see the admin harness's own "Build-time gotcha"
#    bullet above (the identical next.config.ts shape, same trap; verified
#    again live on this slice — a build without BACKEND_URL silently bakes
#    in the :8000 fallback, and a mismatched `next start BACKEND_URL=...`
#    has no effect at all). Leave NEXT_PUBLIC_BACKEND_URL UNSET — the
#    client must reach the backend through this app's own /api and /ws
#    rewrites, same-origin, not directly (packages/chat-core's
#    `getWorkspaceUrl()` falls back to `window.location.origin` exactly
#    for this).
cd apps/web && BACKEND_URL=http://localhost:8000 npx next build --webpack && BACKEND_URL=http://localhost:8000 npx next start -p 3001

# Then, from apps/web (or `npm run test:e2e:web` from the repo root):
npm run test:e2e
```

`globalSetup.ts` does everything the admin harness's does (reachability, `dev_auth_enabled`) PLUS two things new to this harness: (1) `checkRewriteMatchesBackend` reads the running app's OWN `.next/routes-manifest.json` and fails fast, by name, if it was built against a different `BACKEND_URL` than this run is using — an automated version of the admin harness's documented-but-unenforced build-time gotcha, added here because this slice hit it live before adding the guard (confirmed by inspecting the manifest before/after a mismatched rebuild, and confirmed the guard itself fires correctly under the same mismatch before being fixed); (2) idempotently patches `tenant_config.frontend_url` to `baseURL` and `tenant_config.detailed_view_mode` to `locked_on`, PERMANENTLY for this dedicated database (never restored — a fact about the environment, not per-test state, same posture as the admin harness's `dev_auth_enabled` check) — both required for this harness to work at all, not merely convenient:

- **`frontend_url`:** `GET /api/auth/web/dev-login` (`backend/api/auth_web.py::dev_login`) redirects the browser to `{frontend_url}/` after minting the session cookie. Unset, it falls back to `public_url` (the BACKEND's own origin) — every spec's login would land on the backend, not the app, and break silently.
- **`detailed_view_mode: locked_on`:** makes `backend/api/chat.py`'s `_should_stream` return True unconditionally, independent of the client's own detailed-view toggle state — every spec in this harness needs `trace_event` frames (`group_routed` first among them) to actually stream over `/ws/chat`.

**Auth is cookie-based, not the admin portal's Bearer/localStorage token** — `collhive_web_session` (HttpOnly) + `collhive_csrf`, set by a real navigation through `/login`'s "Sign in as dev admin" button (`fixtures/login.ts::loginAsDevAdmin`, mirrors the admin harness's `loginAsDevAdmin` in shape and in the same reasoning for driving the real button over hitting the endpoint directly — see that function's own docstring for the two options weighed and why).

**Seeding a persona for a chat turn (`fixtures/seedChatSkill.ts`, `fixtures/seedPersonas.ts`):** a chat turn needs a REAL persona the dev admin is connected to. `seedPersonaForDevAdmin` creates a `local`-kind MCP server (a static, admin-declared `declared_manifest` — no live process needed, since `backend/mcp_client/tool_resolver.py`'s `LOCAL` branch reads it directly; its tools carry `readOnlyHint: true`, so a dispatch the browser cannot relay is fed back to the model under the default `retry_read_only` policy instead of ending the turn), a persona whose model list (`models`) holds the SAME mock model the `supervisor` list was pointed at, one skill on that server offered by it (`persona_id`), and a connection from the dev-admin user (created lazily on first dev-bypass auth, so log in before seeding). Pass `attachServer: true` to also attach the server to the persona (`persona_servers`). A turn goes to the persona: with ONE selected persona there is no routing call, so the mock's first scripted response is the persona's own run (plain text, or a `tool_calls` response naming an attached tool by its MCP name); with two or more the first response is the routing call (`route` with `persona_id`); an invoked skill (`/` picker) skips routing too. A persona attaching nothing runs tool-less (one call, no tools).

**Reading trace events off the real `/ws/chat` socket (`fixtures/wsCapture.ts`):** `installChatSocketCapture` wraps `window.WebSocket` (an `addInitScript`, mirroring `apps/admin/e2e/fixtures/wsAction.ts`'s capture half) so every frame the real socket receives lands in `window.__e2eChatFrames`, read back via `getCapturedChatFrames`/`getCapturedTraceEvents`. Deliberately READ-ONLY, unlike `wsAction.ts` (which also INJECTS a frame, because the admin harness has no LLM to make the backend push anything real) — this harness has a real, scripted turn behind it, so there's nothing to inject; only `addEventListener("message", ...)` is added, so the app's own `ws.onmessage` handling is completely undisturbed.

**Naming convention:** `E2E Chat ` on every `display_name`/`name` (skills, personas, local MCP servers) — deliberately distinct from the admin harness's own `E2E `/`e2e-` prefixes, though the margin this buys holds only ONE WAY (an earlier draft here overclaimed "can never collide"): `'E2E Chat foo'` still matches the admin sweep's own `LIKE 'E2E %'` pattern, so if the two harnesses were ever pointed at the same database by mistake, the ADMIN sweep would delete this harness's rows too, while this harness's narrower `'E2E Chat %'` pattern would not touch the admin harness's non-"Chat" rows. The real guarantee is the two harnesses running against separate databases by design; the prefix is a readability convention on top of that, not a second, symmetric safety net. `globalTeardown.ts` sweeps by this prefix, in FK-safe order, plus every conversation belonging to the `dev-admin` identity (conversations carry no `display_name` to prefix-match), plus a step-0 backstop that NULLs any `system_config` field left pointing at the stable mock model — mirroring the admin harness's own backstop, because a killed process never reaches its own `finally`-based `restore()`. It deliberately does NOT touch the mock provider/model rows themselves (shared, stable infrastructure — same exclusion the admin harness's own teardown makes).

**Run both e2e suites against real servers before merge:** `apps/admin/e2e`'s own suite and this harness's own smoke spec, not just a typecheck; put the verbatim output in the PR. A non-default backend port fails the admin suite for exactly the build-time `BACKEND_URL` reason documented above, so verify on the default port. A failing admin suite is never the expected baseline: root-cause it or fix it separately before merging.

**Persona-selection specs drop directly into this harness** — same standing rule as the admin harness's own requirement for later specs, extended here for the chat shell now that it has somewhere to land.

**`handoff.spec.ts`** — the `consult_persona` handoff: one spec seeds two granted personas (`fixtures/seedPersonas.ts::seedPersonaForDevAdmin`) and scripts the mock through a real 5-call chain (route → A's `consult_persona` tool call → B's nested plain-text answer → A's own tool-loop end → the Supervisor's final relay), asserting the resolved `ConsultDivider`, the `TracePanel` trace line, the pill staying A's own (I6), and the captured `persona_consulted` WS frames (`started` then `success`); a second spec seeds a THIRD granted persona as a positive control and asserts an ungranted persona is absent from `consult_persona`'s own JSON-schema `enum` in the captured request, not merely denied at dispatch time.

**`persona-selection.spec.ts`** — five independent specs covering all three `GroupRoutedPayload.selection` values, plus RBAC listing. Each seeds and sweeps its own personas via a new sibling fixture, `fixtures/seedPersonas.ts::seedPersonaForDevAdmin` (parameterized over a `label`, so a spec can seed several personas by name in one test without colliding, and `grantGroup`, so a spec can seed a deliberately UNGRANTED persona — `seedChatSkillForDevAdmin` above always grants, by design, and stays untouched/reused as-is for the "automatic" spec, which needs exactly its one-always-granted-persona shape). What each spec drives, through the real `PersonaSelector` UI and the Workforce sidebar and a real turn on the mock LLM:

- **pinned** — clicks exactly one persona, then asserts something the OTHER specs don't need to: `Supervisor.run` SKIPS the routing call entirely for a pinned selection (`if selection_mode == "pinned" and pinned_group is not None: group = pinned_group`, no `_route`), so the spec scripts the mock with exactly ONE queued response (not the usual routing-call-then-answer pair) and asserts `mockLlm.requests().length === 1` as direct proof no routing call happened — alongside `group_routed.selection === "pinned"` and, past the reply, that the `/` skill picker still lists the persona's skill (`pickerSelectionIds` reads `conversationPersonas`, the server-authoritative selection carried on the `conversation_created` frame itself, not a value that could go stale mid-turn) alongside the persona's open Workforce card (`Collapse persona X`, `aria-expanded`). The card alone is NOT a guard of that behaviour: the open set only ever grows, so it stays open whatever the branch returns. The pinned-persona strip that used to be the anchor was.
- **an ungranted persona is offered nowhere** — asserts absence in TWO independent places for one ungranted persona (`GET /api/personas` via the node-side `dev`-bearer client, and the real `PersonaSelector`'s buttons in the browser), then a negative control: granting the group afterward makes it appear in both, on the same seeded persona, so the test can't pass on a persona that was simply broken some other way.
- **automatic** — reuses `seedChatSkillForDevAdmin` unmodified (no persona selection made at all); asserts `selection === "automatic"` (a value the smoke spec deliberately left unasserted) and that no strip renders.
- **unavailable after pin** — pins a persona, sends a turn, disconnects the user from the persona, reloads the page (forcing a `ConversationDetail.personas` refetch with the server-computed `available` flag, since `conversationCreatedRef` resets on reload) and asserts the disabled composer's `persona-block-notice` (and its placeholder), then the re-pick flow. There is no per-persona "(unavailable)" marker to assert; the notice is the one place that says so.
- **scoped** — multi-selects two personas (`PersonaSelector`'s `onToggle` accumulates ids; no separate multi-select affordance exists or was needed), scripts the mock to route to the SECOND of the two, and — beyond `selection === "scoped"`/`group_name` — inspects the routing request's own captured `tools[].function.parameters.properties.group_name.enum` and asserts it equals exactly the two scoped groups' names AND excludes a THIRD, enabled, deliberately-unselected distractor persona's group seeded alongside the other two (without a distractor, the only enabled groups in the harness's isolated database at routing time ARE the selected ones, so the restricted and unrestricted enums are identical and the assertion cannot fail; see the backend-mutation rule below), proving the closed-set enum that reached the model was actually restricted, not merely that the model happened to pick a group that was also in the unrestricted (automatic) set.

Every persona-by-name locator in this spec is scoped to `page.getByTestId("persona-selector")` (a stable `data-testid` on `PersonaSelector`'s root, `packages/chat-ui/src/components/PersonaSelector.tsx`), not a bare `page.getByRole("button", { name })` — the bare form becomes a Playwright strict-mode violation the moment a sidebar rendering the same persona names by a substring-matching accessible name (e.g. an `aria-label="Expand persona <name>"` row) is on the page at the same time; the fix is scoping to the selector's root, not `exact: true` (the sidebar's own accessible name is not an exact match either).

**Mutation proofs, and which kind of mutation each one is (a standing rule for every spec added here from now):** a spec's "this can actually fail" proof must mutate the BACKEND behaviour the spec exists to guard — patch the real production code, restart the backend against the unmodified spec — not the spec's own expected value or a fixture's seed flag. Mutating the test proves only that the assertion is live (it can be made to fail by *some* edit); it does not prove the assertion detects the bug class it claims to guard against, since the test and the code under test were edited together. Concretely, per spec in this file, these backend-side mutations go red on the unmodified spec (restart the backend between each): **pinned**'s `selection` assertion (disabling `chat.py`'s first-turn pin → red on `selection`, while the `automatic` spec stays green as the control; the `conversationCreatedRef` branch of `pickerSelectionIds` is guarded by the `/`-picker assertion in `ChatScreen.personaSelection.test.tsx`, red when that branch returns `[]` — and NOT by the open Workforce card, which stays green under that mutation; the separate expand-target branch (`currentConversationPersonaIds`) is guarded by `ChatScreen.teachSkill.test.tsx`'s "a closed home card stays closed across those round trips", red when it returns `[]`), **ungranted persona**'s listing assertion (removing the group-grant gate in `list_accessible_personas` → red), and **unavailable after pin**'s assertion (forcing `available=True` unconditionally → red) — these mutations are the pattern to follow for every spec's real proof, not just these three. **scoped**'s enum-exclusion assertion is proven the same way: `backend/agents/supervisor.py`'s scoped branch was mutated to `routing_groups = groups` (route over every enabled group while leaving `selection_mode` at `"scoped"`) with the spec itself untouched and the backend restarted, the spec goes red on the enum assertion; reverted, green again. Record the exact failure output of each proof in the PR comments, not the PR description.

## Testing

**Prove a new or changed test actually catches its bug before trusting it.** Revert the fix (or the specific guard/detector), run the test, confirm it goes red for the right reason, then restore and confirm green. A test — or a gate/completeness-checker script — that has never been observed to fail is not evidence it works.

You own the tests for the code you write. Backend = pytest (`backend/tests/`); frontend = vitest (see the sociable strategy above).

### Running them

- **Dev loop:** run the single file you're editing — `pytest backend/tests/integration/<file>.py -v`. Cheap, fast, iterate until green.
- **Before reporting done:** run the broader suite once to catch cross-test regressions, then `pre-commit run --files <modified files>`.
- **Use the test database you were assigned.** The integration suite reads `TEST_DATABASE_URL_ASYNC` (default `postgresql+asyncpg:///collhive_test` — a database that no longer exists locally, on purpose: an unconfigured run fails fast rather than colliding; see the push section). When your dispatch names a database, export **BOTH** URLs for **every** pytest invocation — the suite uses two: `TEST_DATABASE_URL` (sync/psycopg2, used by the fixture's `DROP SCHEMA`) and `TEST_DATABASE_URL_ASYNC` (asyncpg, used by the fixture's own in-process `alembic upgrade head` and by the tests; the alembic CLI does NOT read it, see below). ⚠️ **Set both, always**: with only one set, the fixture drops the schema through one URL and migrates through the other — since the shared default no longer exists that now fails fast with `database "collhive_test" does not exist` (before 2026-09-05 it silently wrecked the shared database for everybody, verified the hard way on 2026-08-27); with only the sync URL set, your own database is left schema-less — re-run `DATABASE_URL=postgresql+asyncpg:///<it> alembic upgrade head` against it. Export both:
  ```bash
  export TEST_DATABASE_URL=postgresql+psycopg2:///collhive_test_b
  export TEST_DATABASE_URL_ASYNC=postgresql+asyncpg:///collhive_test_b
  ```
  That is what lets several agents run suites at the same time; two agents sharing one database tear each other's schema down mid-run and produce a blizzard of unrelated failures. If you were not assigned one and another agent may be active, create your own (`createdb collhive_test_<something>`) rather than serialising behind them. ⚠️ The **pre-push hook** runs pytest with the ambient environment, so it fails fast on the missing default `collhive_test` unless you export your assigned URLs in the same shell as the push.
  ⚠️ **Running `alembic` yourself? Also export `DATABASE_URL` to the same test database** (`DATABASE_URL=postgresql+asyncpg:///collhive_test_b alembic upgrade head`). Alembic's `env.py` reads `DATABASE_URL`, not the `TEST_*` vars, and otherwise falls back to the **dev** database `collhive` (the thinker migrated it by mistake this way on 2026-10-13). Never hide alembic output, and read back `alembic_version` on the database you meant.
- **A wave of `relation "roles" does not exist` failures is the ENVIRONMENT, not your change.** The integration suite's session-scoped fixture drops and re-applies the schema; an interrupted run (a killed turn, an abandoned background job, an OOM) or *another agent sharing your database* can leave it mid-migration, after which everything fails at once and looks catastrophic. Restore it with `DATABASE_URL=postgresql+asyncpg:///<your test db> alembic upgrade head` and re-run. **Before reporting any failure, re-run that test in isolation** (`pytest path::test_name -q`) — if it passes alone, it was the box.
- **Never** `pytest.skip()` / `xfail` a failing test to make a report green. A failing zero-tolerance gate (RBAC redaction, the admin confirm gate) means the *production code* is wrong, not the test.
- On a memory-tight machine, a vitest run that dies with `JavaScript heap out of memory` is usually **not** machine pressure — suspect an infinite render loop in the test (an unstable mock identity in a `useMemo`/`useEffect` dependency chain is the classic cause). Diagnose it; don't paper over it with `NODE_OPTIONS`.
- **A frontend change is not done until `turbo run build` passes — vitest alone is not a type-check.** `vitest`/`vitest run` transpiles TS with esbuild and never runs `tsc`, so a green `npm run test` proves behavior, not types; the pre-push hook's `turbo test` doesn't build every package either. The only thing in this repo that actually type-checks a `packages/chat-ui` (or any shared package) change against its real consumers is `next build`'s own TypeScript pass in `apps/admin`/`apps/web` (`apps/desktop`'s `build` script does NOT — it only runs `tsc` on `tsconfig.main.json`/`tsconfig.preload.json`, then `vite build`, which is esbuild-only and never type-checks the renderer against `tsconfig.renderer.json`, so a chat-ui type error can ship clean through that build too; check with `npx tsc --noEmit -p apps/desktop/tsconfig.renderer.json` if you need real signal there). This is exactly how a real bug shipped past a green local report: `EmployeeSkill.tools` is optional in the generated types (the Pydantic field has a default), `editingSkill.tools.filter(...)` compiled fine under vitest and passed 18/18 tests, and CI's Build job caught `'editingSkill.tools' is possibly 'undefined'` only when `next build` for `apps/web` actually type-checked it. Run `npx turbo run build` (or at minimum `npm run build --workspace apps/admin` and `--workspace apps/web`) before reporting a frontend change done, not just `npm run test`.

### Test concurrency caps are env-var-overridable

`npm run test` (used by the Makefile and the `turbo-test` pre-commit hook) caps worker oversubscription on small boxes — see the comment in `vitest.shared.ts`. Two knobs, both optional, both default to the current tuned values:

- **`TEST_CONCURRENCY`** (default `2`) — how many `turbo run test` package tasks run in parallel. Read at `npm run test` invocation time via shell parameter expansion in the root `package.json` `test` script (`turbo run test --concurrency=${TEST_CONCURRENCY:-2}`) — turbo itself has no env var for this, only the `--concurrency` CLI flag, so the substitution has to happen before turbo is invoked.
- **`VITEST_MAX_FORKS`** (default `max(1, floor(cores/2))`) — the per-package vitest fork pool cap, read in `vitest.shared.ts`. Must be a positive integer; unset or garbage (non-numeric, non-integer, `<= 0`) falls back to the default rather than crashing.

On a bigger CI runner or dev box, raise either (e.g. `TEST_CONCURRENCY=4 VITEST_MAX_FORKS=8 npm run test`) for a faster run. Leave them unset for the safe default.

### Mocking — patch where the symbol is *imported*, not where it's defined

The highest-value rule in this file. A wrong patch path **silently no-ops: your test passes while the real call fires.**

```python
# If groups/base.py does `from backend.mcp_client import client as mcp_client`:
patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mock_mcp_result)

# If groups/base.py does `from backend.mcp_client.client import call_tool`:
patch("backend.agents.groups.base.call_tool", side_effect=mock_mcp_result)
```

Read the actual import in the module under test and pin the path accordingly. Same discipline applies to LLM mocks: patch `resolve_model` / the pydantic-ai `Agent` in **both** `backend.agents.supervisor` and `backend.agents.groups.base` where relevant, and use `side_effect` lists for sequential calls.

### Env-var isolation (or your auth tests pass for the wrong reason)

Tests must not inherit dev env vars from the developer's shell. The big one is `DEV_AUTH_BYPASS=true`, which would make **every** auth test pass for the wrong reason. `backend/tests/integration/conftest.py` scrubs these autouse:

```python
@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    for var in ("DEV_AUTH_BYPASS", "DEV_AUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
```

`PGCRYPTO_KEY` and `DATABASE_URL` stay set — those are intentional.

### Patterns

- **Transactional DB fixture** — a per-test `AsyncSession` bound to a connection whose transaction is rolled back on teardown.
- **Migrations fixture** — session-scoped, drops/recreates `public` and runs `alembic upgrade head` once per run. `backend/db/migrations/env.py` applies `alembic.ini`'s logging only in a fresh CLI process (no root handlers yet) and never disables existing loggers, so an in-process `alembic upgrade` leaves app loggers and `caplog` alone. Run log-assertion tests in any order; there is no need to re-enable loggers.
- **FastAPI routes** — drive them via `httpx.AsyncClient` over `ASGITransport(app=app)`. No real port, no real network. Mint test JWTs with the shared `mock_oidc_idp` fixture; never hardcode a JWT string.
- **Shared fixtures live in `backend/tests/fixtures/`** (`mock_mcp.py`, `mock_oidc.py`, …). Look there first; if what you need doesn't exist, add it there rather than inlining a one-off the next test has to reimplement.
- **When your own change breaks an existing test's fixture assumption, fix the fixture, never relax the assertion.** Confirm the test still fails for its *original* reason afterward — temporarily neuter only your new logic and check the old assertion still holds/fails correctly on its own.
- **When your change makes pre-existing tests wrong because they were asserting the bug, change them — and list every one explicitly in the PR, never silently.** A silent rewrite of a defect-asserting test reads, to a reviewer, identically to quietly weakening coverage.
- **A committed-session ASYNC test never needs a hand-rolled teardown drain — the conftest fixture does it.** `backend/tests/integration/conftest.py`'s autouse `_drain_pending_audit_writes` fixture awaits every outstanding fire-and-forget audit/trace write task, on that test's own event loop, after every `async def test_*`, so a test that commits outside the transactional `db` fixture can no longer leak a pending write into the next test file's `_clean_slate` TRUNCATE. A `def test_*` (sync) test is NOT covered — the fixture still runs but on a different loop than any `TestClient` request the test made, so it drains nothing for that test; don't write a sync test that triggers a mutating endpoint and rely on this fixture. This is also a teardown-only safety net, not a substitute for a mid-test drain you need for your own assertions — a test that reads back a row the write just produced still awaits `backend.telemetry.writer.drain_pending_writes()` (or its own equivalent) itself, at the point it needs the row to already exist, same as before.

- **Two independent `asyncio.wait(..., timeout=X)` calls armed at nearly the same instant do not resolve in a guaranteed order, even with the same `X`.** A nested bounded wait one coroutine frame deeper than an outer one (e.g. an inner cancellation-handler's own bounded cleanup, awaited from inside a task the outer wait is itself waiting on) can log its own WARNING a real, non-negligible amount of time AFTER the outer one's — confirmed by instrumenting both with `time.monotonic()`, not assumed. Two consequences for a test asserting on both: use `caplog.set_level(...)` for the rest of the test rather than a `with caplog.at_level(...):` block scoped tightly around the `async with lifespan(app):` — the context-manager form reverts capture the moment that block exits, which can be BEFORE the slower-firing inner warning is even logged, so it silently never lands in `caplog.records` (while still showing up in pytest's own end-of-test "Captured log call" section, which uses a separate, unscoped mechanism — a passing-looking log dump next to a failing assertion is the tell); and add a short real `await asyncio.sleep(...)` after the outer wait returns before asserting on both, rather than assuming same-duration timers fire together.

### Asserting on audit rows

`audit_tool_calls` columns are NULL or populated **based on `status`** — see the "Field population by status" matrix in `ARCHITECTURE.md`, which is canonical. A test that asserts "a row exists" without asserting the right NULL profile is wrong. Trace-event and audit-status enums are closed sets in `backend/db/constants.py`; read them there rather than from any doc — they grow.

**When in doubt about schema, read `backend/db/models/` directly and trust the code over any spec.**

## Backend Rules

Follow all conventions in `CLAUDE.md` — constants files, no hardcoded defaults, append-only audit tables, RBAC enforced in infrastructure not prompts.

### All database access goes through `backend/services/`

**The rule:** `sqlalchemy` and `backend.db.models` may be imported **only** under `backend/services/`, `backend/db/`, and `backend/tests/`. Nothing else — no route, no agent, no middleware, no background task — imports either.

There are **no other exceptions**. If you think you need one, you need a service function instead.

> **Migration complete, enforced in CI.** The migration moved every pre-existing violator (89 at the start) domain by domain; the count reached zero, and `python3 scripts/check-db-access.py --strict` now runs in CI's `lint` job and as a pre-commit hook (`check-db-access`), and fails on any violation. A type-only import (`db: AsyncSession`) goes under `if TYPE_CHECKING:`, which the checker skips. If you're reading old code and see a raw `sqlalchemy`/`backend.db.models` import outside the allowed directories, that's a regression, not a historical artifact — don't copy it.

#### What a service looks like

```python
# backend/services/skills.py
async def list_skills(group_id: UUID | None, *, actor: Actor) -> list[SkillResponse]:
    async with session() as db:
        ...
```

Four properties, all load-bearing:

- **It opens its own session.** Callers never pass `db`. Use the `session()` seam (below), never `AsyncSessionLocal` directly.
  - **Named exceptions: fire-and-forget and turn-concurrent writers.** The four insert primitives in `backend/services/audit.py` (`insert_audit_event`, `insert_trace_event`, `insert_admin_action`, `insert_audit_tool_call_step`) call `AsyncSessionLocal()` directly and are right to. `backend/telemetry/writer.py` schedules them with `asyncio.create_task`, so they routinely outlive the coroutine that scheduled them and need a genuinely independent connection. In **production** the seam and `AsyncSessionLocal()` are the same thing; the difference is in **tests**, where the integration conftest points the seam at the test's transactional session — so a fire-and-forget write routed through the seam would join that transaction and be rolled back, making "the audit row landed" unassertable. `backend/tests/integration/conftest.py::patch_writer_session` patches `backend.services.audit.AsyncSessionLocal` for exactly this reason. Do not "fix" these four to use the seam. **The running-turn heartbeat** (`backend/services/turn_heartbeat.py`) is the same kind of exception: its writes run **concurrently with the turn** in their own task, so they must never share the turn's session. It opens `AsyncSessionLocal()` per beat, and the integration conftest's `patch_writer_session` patches that module too. `backend/conversations/reaper.py` also opens its own sessions. Do not "fix" any of these back to the `session()` seam.
- **It raises domain errors** from `backend/services/errors.py` — never `HTTPException`, never anything transport-specific. Each caller translates at its own boundary. The same function is called by a REST handler *and* by an Admin Control MCP tool; a service that raises HTTP concerns breaks the second caller.
- **It takes an `Actor`, not a `User`.** See below.
- **It is the only place queries are written** for its domain.

#### Callers inject nothing

A consumer passes **domain values only** — no session, no ORM object:

```python
async def list_skills(args, *, actor: Actor) -> list[SkillResponse]   # good
async def list_skills(args, *, db: AsyncSession, actor: User)         # the old shape
```

`backend/auth/jwt.py`'s `get_current_user()` returns a frozen `Actor` value object (id, email, display name, role id/name, admin flag) with the caller's role already resolved — **never an ORM `User`** (nothing ORM escapes the auth boundary's own session). That `Actor` is what travels into services: consumers cannot import `backend.db.models`, so they could not even name `User` to pass one.

This is deliberate beyond tidiness: a service that receives a whole `User` row can read anything on it, including lazy-loading relationships. An `Actor` states exactly what a service is allowed to know about its caller.

The role resolution has a known, chosen cost: every authenticated request issues one extra `SELECT FROM roles` (a `db.get` on the same connection, inside the session auth already owns). That is the price that let `get_admin_user` become a pure `actor.is_admin` check with no `Depends(get_db)` — which is what dropped admin routes from two held connections per request to one (`test_connection_per_request.py`).

**`Actor` or bare `user_id`?**

- **`Actor`** — anything that reads the caller's identity or role (`is_admin`, `role_name`, email for logs) or writes an admin-audit row.
- **`user_id: UUID`** — user-scoped services where the id is genuinely all the service should know (e.g. `services/conversations.py`).

The auth boundary hands every route an `Actor`, so neither choice costs a query — the criterion is **what the service needs to know about its caller**, not query cost. Both satisfy the actual rule: no ORM object crosses the boundary. Pick by what the service reads, not by habit — and don't "fix" a `user_id` service to `Actor` without checking it needs more than the id.

#### The session seam — do not patch `AsyncSessionLocal` per module

Services get their session from one place:

```python
from backend.services._session import session

async with session() as db:
    ...
```

Tests that need to avoid a real database override the factory **once** in a fixture (`set_session_factory`), and restore it on teardown.

This exists specifically to defuse the highest-value rule in this file (see *Mocking — patch where the symbol is imported*). Per-module `AsyncSessionLocal` imports would mean ~20 distinct patch targets, each of which **silently no-ops when spelled wrong — your test passes while the real call fires.** One seam, one substitution point, no patch string to get wrong.

#### Two accepted costs — chosen, not overlooked

- **Read consistency within a request.** A route calling three services gets three sessions and three MVCC snapshots, not one. Fine today: nothing does cross-domain reads needing a consistent point-in-time view. If you write something that does, it belongs in **one** service function, not composed across three.
- **Connection-pool pressure.** More checkouts per request, most noticeably on the chat path. If you add a service call to a hot path, think about pool sizing.

#### ⚠️ In tests, `session()` and `get_db()` return the SAME session

`backend/tests/integration/conftest.py`'s `patch_app_db_session` points **both**
`backend.db.session.AsyncSessionLocal` and the service seam at the *same*
`_AppSessionFactory`. When a test publishes its transactional session, both hand
back the **identical** `AsyncSession` object.

**In production they are two connections with two independent transactions.**

So the suite is structurally blind to one specific bug: a route that does
`db.add(x)` / `await db.flush()` **without committing** and then calls a
migrated service expecting to see `x`. Green in CI, 404 in production.

Nothing is exposed today — no migrated route both holds a `db` and calls a
service — but **do not write one.** If a handler needs to persist something and
then have a service read it, the whole operation belongs in **one** service
function.

#### The layer assumes a transactional relational store

Recorded as a deliberate constraint, not an accident. Services rely on transactions, FK enforcement, `ON DELETE CASCADE`, `FOR UPDATE SKIP LOCKED`, and pgcrypto — encryption is implemented *in SQL*. This rule is about **ownership and testability**, not portability; it does not make the database swappable, and shouldn't be described as if it does.

#### Where atomicity is needed, it is one service function

Multi-statement atomicity lives **inside** a single service function, never composed by a caller across several. Role deletion is the worked example: `DELETE role_skill_assignments` → `await db.flush()` → `DELETE roles` must be one transaction, or SQLAlchemy's unit of work emits `DELETE roles` first and violates the FK. That requirement used to live implicitly in a route handler's session scope, which is exactly why it broke once.

#### Checking your work: `npm run lint:db-access`

Reports every file importing `sqlalchemy` or `backend.db.*` outside the allowed
directories, grouped by folder, with a total.

**CI gate.** CI's `lint` job runs
`python3 scripts/check-db-access.py --strict`, which exits 1 on any
violation and fails the build. It was deliberately report-only (always exit
0) while the pre-existing violators (89 at the start) were migrated
domain by domain — failing the build early would just have made
`--no-verify` routine. The count reached zero, so the gate went
live in the same slice.

Use it as a scoreboard: **the number must not go up.** If your change adds a
file to that list, you needed a service function instead — and CI will now
say so.

### Testing the service layer

- **`backend/tests/unit/`** — never touches a real database. Use the seam. Importing an ORM class to build an in-memory value object is fine and is not a DB touch.
- **`backend/tests/integration/`** — where database assertions belong, against a real Postgres.
- **Tests are exempt from the import rule.** They may query directly, and must be able to: verifying that `messages.content` is genuinely ciphertext, that an audit row carries the right actor, or that a cascade removed its children is not expressible through a service interface. The rule governs *runtime* ownership; tests are not runtime.
- **Assert on rows and observable behaviour, never on how a service built its query.** That is what keeps a test valid across the refactor — the schema does not change, so "a `skills` row exists with these values" passes identically regardless of which module wrote it.

### N+1 fix pattern: hoist the listing side, don't weaken the per-call helper

When a *listing* endpoint's N+1 comes from calling a *per-call, deliberately-fresh* helper in a loop, add a new sibling function for the batch case instead — never change the fresh helper to accept/reuse a caller-supplied value "just for this one caller." A fresh-at-dispatch invariant that only *usually* holds because nothing currently reuses a stale value is not the same invariant, and the next caller added to that helper won't know which promise it's relying on.

### pydantic-ai: a per-run prompt goes in `instructions=`, never `system_prompt=`

pydantic-ai adds an agent's `system_prompt` parts only when `message_history` is empty (`_agent_graph.py`), while `instructions` is sent on every request. Our stored history has no system part, so a `system_prompt=` agent loses its prompt from a conversation's second turn on. Every agent with a per-run prompt uses `instructions=` (a static test, `backend/tests/unit/test_no_system_prompt.py`, rejects `system_prompt=` and `@x.system_prompt` in `backend/`); a test that reads the prompt a `FunctionModel` received uses `backend/tests/fixtures/prompt_capture.py::prompt_of`.

### pydantic-ai: read a retry through `_retry_feedback_of`, never `isinstance(part, RetryPromptPart)`

pydantic-ai 2.60 replaced `RetryPromptPart` with `RetryFeedbackPart` and `ToolReturnPart(outcome='retried')`, and a stored `retry-prompt` loads as one of those. A `FunctionModel` fixture sees the messages after `prepare_messages`, so a test or reader that matches only the old class silently finds nothing. That is how the `output_validation_retry` trace event stopped on a bare bump. Use `backend/agents/debug_payload.py::retry_feedback_of(part)`. Before any pydantic-ai bump, pin the behaviour you depend on with a test that passes on the old version first.

### Prefer a required parameter over a silently-defaulted optional one

**Prefer a required parameter over an optional one with a guessed/silent default whenever getting the default wrong is a correctness or security issue.** Make a miswiring a loud `TypeError` at the call site, not a silently narrower guard that stays "not currently reachable" only until it is.

### Process roles — a new background loop registers with a role

`backend/main.py`'s lifespan and `backend/worker.py` no longer start every background loop unconditionally — which loops run is `PROCESS_ROLE`/`WORKER_ROLES`-driven (see ARCHITECTURE.md §Process Roles). **A new `asyncio.create_task`-backed background loop must be added to one of the two existing loop groups** (`housekeeping` — `backend/housekeeping.py`, leader-locked, for anything that must run on exactly one instance; `scheduler` — `backend/automations/scheduler.py`, for anything already safe on N instances via its own claim/lock discipline) **or, if it fits neither, get a documented decision on a third role before landing** — never add a loop directly to `backend/main.py`'s `lifespan` the way the older code did, since that bypasses the role gating entirely and silently reintroduces "runs unconditionally regardless of `PROCESS_ROLE`."

Run `npm run lint:imports` (`lint-imports --config .importlinter`, also a pre-commit hook, fast stage — no servers, no DB) after touching anything under `backend/`. It enforces every contract in `.importlinter`: the package-boundary contracts that keep dependencies pointing one way (e.g. `backend.automations` must not import `backend.api`/`backend.main`/`backend.worker`; `backend.api` must not import `backend.worker`), and the adapter contracts in the next section. A violation fails loudly and names the exact import chain; fix the direction, don't add an exception to `.importlinter` without a documented reason.

### An external system is reached through one adapter behind an interface (maintainer, 2026-10-22)

**Code that talks to an external system goes through ONE adapter module behind a protocol.** That covers a vendor SDK, a message bus, a store, a transport, or a container runtime. Nothing else in `backend/` touches the library or its wire format directly.
- **Scope:** it applies to a new external system, and to every system already behind an adapter (the mcp SDK, aiodocker, blob storage). Three are not adapter-bounded today and are out of scope:
  - the primary database (SQLAlchemy), whose boundary is `backend/services/` (the rule above);
  - general-purpose HTTP (httpx);
  - the LLM providers, reached through pydantic-ai.

  A documented exception to an existing boundary, such as `backend.oauth.discovery`'s plain-httpx `initialize` probe that goes around the mcp SDK, gets a comment in `.importlinter` and a test that pins it, never silence.
- **More than one backend plausible:** the backend is chosen by a closed-set setting, validated at startup like `BLOB_STORE` (an unknown value refuses to boot), and a contract test suite is written against the protocol and run for every backend.
- **The same PR adds the enforcement:**
  1. An **import-linter contract** in `.importlinter`, saying only the adapter imports the library. Tests that fake the client at the seam go in its `ignore_imports`. Examples: "only `backend.mcp_client.transport` imports the mcp SDK", "only `backend.sandbox_runner.docker_backend` imports aiodocker".
  2. When the access is a string an import can't see (SQL such as `pg_notify`/`LISTEN`, shell commands), a **static guard test** in `backend/tests/unit/test_no_*.py`, built like `test_no_bare_env_reads.py`.

`backend/storage/` (`BlobStore`, `BLOB_STORE`) is the model to follow for selecting a backend and for conformance tests.

Why: a library called from everywhere is expensive to swap, audit or harden. The mcp SDK, aiodocker and blob storage boundaries are cheap to change only because each has one adapter and something enforcing it: an import-linter contract for the mcp SDK and aiodocker, and the closed-set setting plus conformance suite for blob storage. The live bus (Postgres LISTEN/NOTIFY now, maybe Redis later) was designed this way from the start, rather than retrofitted.

## Docs ship with the code, not after it

If your dispatch includes an ARCHITECTURE / doc edit to make (the thinker will hand you the exact text, or point at the section), it is **part of this change** — commit it on the **same branch**, before the final commit, not in a follow-up. A schema/endpoint/behaviour change whose doc lands in a later branch is the anti-pattern. If you spot a design-surface change that clearly needs a doc update and none was specified, flag it in your report so the thinker can hand you the text rather than chase it afterward.

## Task tracking

Work is tracked as **GitHub issues**, not in-repo task files. You'll be dispatched with the spec inline (and usually a referenced issue number) by the thinker. Don't create or look for task files in the repo. When you finish, **report what shipped back to the thinker** (files changed, verification results) — the thinker verifies, propagates docs, and updates/closes the GitHub issue. You don't touch issues yourself.

## General

- Run `ruff check --fix` and `ruff format` on any Python file you touch before reporting done.
- Run `biome check --write` on any TS/TSX file you touch before reporting done.
- Do not skip pre-commit hooks.
