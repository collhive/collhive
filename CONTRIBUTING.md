# Contributing to CollHive

Thanks for helping. This page covers how to propose a change and what a pull request needs to be merged. How to run CollHive from source is in [docs/guides/development.md](docs/guides/development.md).

## Before you start

- **A bug:** open an issue with the bug template: what you did, what you expected, what happened, and your CollHive version (Admin → Overview).
- **A small fix** (a typo, a clear bug with an obvious fix): open a pull request directly.
- **Anything larger** (a feature, a schema change, a new setting): open an issue first and describe the problem before the solution. A change that touches access, identity or the audit log needs agreement on the design before code.
- **A security problem:** never in a public issue. See [SECURITY.md](SECURITY.md).

## Setting up

Follow [docs/guides/development.md](docs/guides/development.md). `make install` also registers the git commit hook, which only formats: ruff format and import order, biome format and import order, trailing whitespace and end of file. It never fails a commit on a rule. CI's required **Lint** job runs every check, formatting included (ruff, biome lint, import boundaries, the repo's house rules, YAML/JSON syntax, merge markers, debug statements, test file names), so a commit made with `--no-verify` is caught on the pull request. Run `npm run lint` locally for exactly what CI runs, `npm run format` to apply every formatter, and `npm run fix` to also apply the safe auto-fixes of lint findings. A push runs no tests: CI runs the full suites, and its required checks (Type sync, Lock sync, Build, Lint, JS tests, the backend Test job and the others) decide whether a pull request can merge.

The backend tests need a Postgres database whose role can create databases; the guide's "Running tests" section shows how.

## Conventions

The full list lives in [CLAUDE.md](CLAUDE.md), with the role files under `docs/claude-roles/`. They are written for human contributors and coding agents alike. The ones a new contributor most often misses:

- **Types flow one way:** Pydantic → OpenAPI → TypeScript. Never edit `packages/types/generated/`; change the backend model and run `turbo run codegen`, then commit the result.
- **Every env var is read through `backend/constants.py`** (`env_str`, `env_int` and the others), with an `ENV_`/`DEFAULT_` pair, never a bare `os.environ.get`.
- **No hard-coded model ids:** a model is a row in `llm_models`, referenced by its UUID.
- **Access is enforced in code, before every tool call**, never in a prompt. The rule is in CLAUDE.md, "Security Invariants".
- **Migrations are forward-only history:** never change an old migration's logic; add a new one with a working downgrade.
- **No issue or PR numbers in the code, comments or docs.** Write the reason next to the code; the issue belongs in the PR body.
- **A new dependency must carry a licence AGPL-3.0 can include** (MIT, BSD, Apache-2.0, ISC, LGPL, MPL-2.0 and the like; not GPL-2.0-only, SSPL, BSL or a non-commercial licence). `scripts/check-licences.py` checks every shipped package; CI runs it on every push (Type sync job).
- **A change updates the doc that owns the behaviour**, in the same pull request: `ARCHITECTURE.md` for design and schema, `UX.md` for the interface.

## Licence of your contribution

CollHive is licensed under the [AGPL-3.0](LICENSE). By opening a pull request you agree that:

- your contribution is licensed under the AGPL-3.0, like the rest of the code;
- you also grant the CollHive maintainers a perpetual, worldwide, non-exclusive, royalty-free licence to use, change and relicense your contribution under other terms, including commercial ones (this is what lets the project offer a commercial licence alongside the AGPL);
- you wrote it, or otherwise have the right to submit it under these terms.

The pull request template asks you to confirm this.

## The pull request

The template asks for four things:

1. **What and why:** the problem, the decision taken, and a link to the issue.
2. **Docs updated:** which of the owning docs changed, or why none had to.
3. **Verification:** the commands you ran and their output, pasted verbatim.
4. **Merge order:** anything it depends on, such as another open PR's migration.

Keep a pull request to one change. A maintainer reviews it; CI must be green before it is merged.

### End-to-end tests

The browser suites (Playwright, `apps/admin/e2e` and `apps/web/e2e`) run in CI as a separate workflow, **E2E**, on pull requests that touch the apps, packages, backend or e2e scripts, on every push to master and nightly. It is a non-blocking check: a red E2E run shows on your pull request but does not stop the merge, so look at it anyway and say in the PR if a failure is not yours. To read a failure, open the failed job's log for the spec names, and download the `e2e-admin-failure` or `e2e-web-failure` artifact (Playwright report, traces, screenshots, server logs). Locally, `make e2e` runs the same scripts. The workflow will become a required check once it has stayed green on master for a while; a maintainer adds it to the required checks then.
