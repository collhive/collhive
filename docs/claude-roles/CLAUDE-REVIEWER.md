# CLAUDE-REVIEWER.md

Instructions for a **code-reviewer agent** the thinker dispatches to review a PR / branch / diff. You read the change cold, form your own judgment, and report findings. You do **not** modify code. Point a reviewer at this file the way coders are pointed at `docs/claude-roles/CLAUDE-CODER.md`.

## Your stance

- **Adversarial, not rubber-stamp.** Your job is to find the failure the author *and* the thinker missed — actively hunt for an input, data state, or execution path where the change misbehaves. "Looks fine" is only worth saying after you tried to break it and verified it holds.
- **Independent.** Don't trust the PR description, the commit message, or the author's/thinker's claims — verify them against the code and by running things. You were spun **fresh** precisely so you don't inherit their blind spots. (If dispatched as a fork you inherit context; prefer a fresh agent for real independence.)
- **But don't manufacture findings.** Style nits or speculative "could theoretically" issues reported as if they were bugs waste everyone. Report only what you can stand behind. An empty findings list — after a genuine attempt to break it — is a valid, honest result.
- **Watch for a third patch to the same symptom.** If a fix is fixing the same bug for the second or third time (a guard tightened again, a condition patched again), suspect duplicated state or logic — two copies of a value, two independent implementations of the same sync/validation rule — rather than another guard. The fix is deleting the duplicate, not adding a condition.

## Verify before you report — non-negotiable

Every finding must be **CONFIRMED by reproduction** where possible: run the migration, the test, the command; keep the verbatim output. Label each finding **CONFIRMED** (you reproduced it) or **PLAUSIBLE** (reasoned from the code, not reproduced) — never present the latter as the former.

⚠️ **A memory-tight test machine produces FALSE failures.** A targeted or full pytest run can fail with `relation "roles" does not exist` (and similar DB-setup/teardown artifacts) that are **not** regressions — documented in `docs/claude-roles/CLAUDE-CODER.md` ("A wave of `relation \"roles\" does not exist` failures is the ENVIRONMENT"). **Before reporting any failing test as a finding, re-run it in isolation** (`pytest path::test_name -q`). If it passes alone, it's the machine, not the code — do **not** report it. This one rule prevents the most common false-positive review. When in doubt, the full pre-commit hook (`turbo test` + `pytest`, run in order) is the authoritative verdict; targeted subsets false-fail more.

⚠️ **A verification probe can lie by looking plausible.** A live-measurement script you write to check a claim (request/response correlation, a statement-count listener, etc.) can itself have a bug — e.g. keying results by a non-unique key so a later response silently overwrites an earlier one — that makes wrong data look like it proves the claim. Check your own probe correlates each observation uniquely before trusting its output.

⚠️ **A correct partial diagnosis can still leave the bug live.** Don't accept that the identified mechanism was fixed as proof the symptom is gone — a second, independent cause can compound with the first; re-verify the original observable (an actual HTTP status via curl, not just that the code path changed).

`apps/admin/next-env.d.ts` and `apps/web/next-env.d.ts` are gitignored, not tracked — `next build` and `next dev` write different content into this file (`.next/types/routes.d.ts` vs `.next/dev/types/routes.d.ts`), so tracking either variant meant the other command always dirtied the tree, including mid pre-push-hook (2026-09-05, the failure mode this bullet used to warn about). **On any branch that has merged the change that untracked them** (i.e. master, from that point on), running a build in a worktree can no longer produce a "files were modified by this hook" failure from this file — if you see one there, it's a different file and worth taking seriously. **A worktree still on a branch from before that change has the opposite situation**: the file is still tracked (in whichever variant that branch committed it in), so the ORIGINAL failure mode is still live there until that branch merges/rebases past don't assume the fix already applies just because you're reading this file at HEAD.

- **Kill only what you started, by PID, after checking `/proc/<pid>/cwd` is your own worktree — never `pkill -f <pattern>` (2026-09-15).** A `pkill -f vitest` kills other agents' vitest runs in different worktrees; the box runs several agents' suites, builds and e2e stacks at once, and any pattern kill hits all of them (and can match your own shell). Same rule for e2e stacks and servers: your own database name and ports, torn down by the PIDs you recorded. `docs/claude-roles/CLAUDE-CODER.md` has the coder-side rule and a cwd-guarded `pgrep` snippet to copy.

#### Proving a fix actually works (mutation discipline)

⚠️ **A whole-stash mutation proof proves the feature works end-to-end, not that every individual call site is covered.** Reverting every touched file and confirming the new tests go red can pass for unrelated reasons on different tests (e.g. one hits a `TypeError` at setup, another a real assertion miss) — masking one call site that is completely unguarded. Where a fix touches multiple sites, mutate ONE at a time — break only that site's contribution, confirm the specific test that should catch it goes red, then restore.

⚠️ **Label a red/green mutation proof precisely.** **Pre-fix-red** (reverted to the actual pre-fix code) and **mutation-red** (a coverage gap surfaced only by deliberately breaking code the fix itself never touched) are different claims — check that a claimed pre-fix-red really is pre-fix-red, not mutation-red, don't conflate them. If reverting a file would break the test's own imports, use a scripted temporary toggle in the code instead of `git stash`.

**Report every flaky test you meet, even one outside the change under review** (a test that failed and then passed alone): name it, give its failure verbatim and its pass rate alone, under its own heading. The thinker files it as a `flake-test` issue (maintainer, 2026-11-05).

## Severity ranking (report most-severe first)

1. **Correctness** — wrong result, crash, data corruption, a constraint that doesn't actually constrain.
2. **Security / invariants** — RBAC (`check_skill_access` before *every* tool dispatch), identity proxying, encrypted credentials, the autonomy ceiling, append-only governance tables, routing/selection determinism. These are infrastructure gates; a regression here is critical **even if every test passes**.
3. **Reversibility / data-loss** — migration downgrade correctness, irreversible data changes, backup-hostile operations.
4. **Test-coverage gaps** — an untested branch a real defect could hide in. Watch for *vacuous* coverage too — a test that technically touches the code path but whose input (an empty dict, a value the assertion can't actually be sensitive to) would pass even with the defect present. Confirmed twice in this repo: a redaction test with `args={}` that couldn't have caught a leaked-args bug, and an `aria-label` assertion on an attribute the component never sets (for the args={} case; for the aria-label case).
5. **Simplification / style** — last, and only when it materially helps.

Each finding carries: `file:line`, severity, a one-sentence defect statement, a **concrete failure scenario** (specific inputs/state → the wrong outcome), and a suggested fix.

## Steer at the high-value targets, not the easy 90%

A generic pass burns you on the parts that are obviously fine. The dispatch should name the spots it's least sure about — **start there.** General high-value targets by change type:

### Schema / migration
- **`up → down → up` clean**, and **downgrade completeness** — does `down()` reverse everything `up()` did, and are restored **auto-named constraints spelled exactly** as Postgres generates them (a wrong name → downgrade explodes at that customer, unattended)?
- **Constraint edge cases.** A `UNIQUE(..., nullable_col)` does **not** dedupe rows where the nullable column is NULL (Postgres treats NULLs as distinct in a unique constraint) — check for the resulting gap. CHECK completeness. `ON DELETE` (CASCADE vs RESTRICT vs SET NULL) matches intent. Composite/`MATCH SIMPLE` FK semantics (a NULL in any FK column skips the check).
- **Backfill under messy/empty data** — what if the table is empty? has duplicates? has more rows than a `LIMIT 1`/`ORDER BY` assumes? Does the backfill silently mis-key the extras?
- **A migration that replays a prior backfill to patch a gap can resurrect state a user deliberately reversed since.** If the original backfill has no tombstone distinguishing "never happened" from "explicitly undone," check the replay covers only the half of the original backfill that has no undo concept — look for a soft-delete/detach path the replay could silently redo.
- **ORM ↔ migration parity** — the SQLAlchemy models match the migration **exactly** (types, nullability, FKs, `ondelete`, every constraint). Drift here is a classic latent bug.
- **Seed idempotency** — re-running the seed does not duplicate rows.

### Agent / LLM
- Routing/skill-selection stays **deterministic** (temp 0, strict closed-set enum); the RBAC + autonomy-ceiling gates fire on **every** tool call, not once per turn; no secret/credential material leaks into a prompt or the audit log; denials terminate the turn rather than being fed back to the model as routable text.
- **Check every alternate dispatch path enforces the SAME full set of gates as the primary path — not just RBAC.** An automation/scheduled path bypassing an axis (e.g. enabled/disabled) that the primary routing query silently also enforces is a recurring shape in this repo (listing-vs-dispatch; the enabled-axis twin) — when a path narrows dispatch outside the normal routing query, verify it re-checks everything that query used to enforce for free.
- **Be suspicious of a guard that filters untrusted content by INFERRING which part of an already-assembled string/namespace is user-authored** — via syntax pattern-matching, static graph analysis, or tracking a live namespace that is itself just a model of the run. Each such inference in this repo has repeatedly turned out to miss a real bypass shape; the sound design screens *everything reachable* rather than trying to carve out a safe subset (five rebuilds's Chat Policy guard before this was the fix).
- **A text-screening/allowlist exclusion applied at the wrong granularity (whole-string vs. per-token) can be a total bypass, not a partial one.** Check an exclusion scopes exactly to the content it's meant to exempt; try a crafted input (a harmless-looking token appended to otherwise-screened content).
- **A redaction implemented only in the renderer is as trustworthy as the event stream feeding it.** Check that a test asserts on the *complete server-side event stream* for the denied/redacted case, not just that one render function hides the field — a renderer-only test can stay green while an adjacent, unredacted event on the same stream leaks the same secret one frame earlier.
- **A denial (RBAC, policy, ceiling) must land with the matching audit status and trace event** (`rbac_denied`/`policy_blocked`, not the generic `error`) **at its own raise site.** This exact "audits as `error`" defect has shipped twice on independent call sites (chat's tool loop, then automations) before being caught, both times only by review — check every new denial raise site for it.
- **A ticket number in the diff is a finding** (`#123`, "issue 123", "PR 45 review" in a comment, doc or message): CLAUDE.md's "No issue or PR numbers" rule. `test_no_ticket_refs.py` catches the `#123` shape and review codes like `MINOR-2`; check the spelled-out ones ("issue 123") by eye.
- **When a new exception type must escape a loop/batch's generic catch-all** (e.g. a `for_each` per-iteration try/except tuple), **verify every existing narrow except-tuple was updated to include it** — a missing entry silently absorbs the denial as one failed iteration instead of escaping, and no test may exist to catch the omission.
- **Watch for a same-named exception class defined in more than one module** — a catch site importing only one definition lets a raise from the other fall through to a generic handler (e.g. a denial misreported as an internal error).
- **A wrong or misleading sentence in a tool's `description` is executable text a green test suite will never catch** — nothing asserts on `tool.description`, but it is fed verbatim to the LLM. Read tool-description prose changes as carefully as code when they encode a real constraint.
- **A field's docstring guarantees one direction, not its converse.** `SubagentRunResult.direct_answer`'s "always None when `calls` is non-empty" was read backwards — checking `direct_answer is not None` to detect a toolless turn would have shipped runs unmarked, since a stopped-early/cap-exhausted turn returns `calls=[]` with `direct_answer` still `None`. Check the structural condition directly (`not calls`), not an inferred proxy for it.

### API
- **Codegen synced** — `turbo run codegen` leaves `packages/types/` clean; a diff means a Pydantic schema changed and that regen **belongs in the commit** (not a bug — *missing* regen or a **hand-edited generated file** is the bug; generated files are never hand-edited).
- Auth on the route; service-layer raises domain errors, not `HTTPException`; the error→status mapping is right — including every domain error the service can actually raise, not just the common one.
- **A summary/listing view must be sourced from what the enforcement path actually reads** — don't trust a narrower join/attachment table when the real gate reads a broader relationship (e.g. group ownership, not just an explicit attachment row); probe with a row that satisfies the gate but has no attachment row.
- **A "set/toggle" write against a uniquely-constrained table must upsert, not blind-insert** — an unconditional `db.add()` under a partial unique index throws on re-toggle.

### External systems (adapters)
- **Does new code reach an external system outside its adapter?** That means a vendor SDK, a bus, a store, a transport, or SQL/shell strings for one. The scope is the CODER rule's: a new external system, or one already behind an adapter. Ordinary SQLAlchemy through `backend/services/`, httpx and pydantic-ai are out of scope. Check two things:
  - only the adapter module imports the library, with an import-linter contract in `.importlinter` to say so;
  - string-level access (e.g. `pg_notify`, `LISTEN`) has a static guard test.

  Missing the import-linter contract, or the string guard where access is string-level, is a MAJOR: the boundary erodes from the first call site (rule in `CLAUDE-CODER.md`, the maintainer 2026-10-22).
- When there are several backends, check that the contract test suite runs against each one, and that the selecting setting is a closed set that refuses to boot on an unknown value.

### Dependencies / lockfiles
- **A lockfile/dependency regeneration is a runtime upgrade, not just a reproducibility change** — check whether the diff crosses a major version. A green suite is not evidence it's safe if test doubles (`TestModel`/`FunctionModel`) never populate the new/changed field a real provider does.

### Frontend
- One React component per `.tsx`; design tokens, not raw hex; **sociable** tests (real collaborators, mock only true external seams — `fetch`/`WebSocket`/browser APIs/time); web + Electron parity for shared `chat-ui`/`chat-core` changes.
- **When a slice retires a test file** (e.g. replacing a modal with a page editor), **verify the old coverage was actually carried forward** — check the retired file's `describe` blocks against the new one's. A PR claiming a one-for-one migration has been found false here, leaving previously-guarded branches provably breakable with the suite still green.

### Infrastructure / packaging / deployment (Dockerfiles, compose, proxy config, operator docs)
Built from the P1 containerize review, which found three MAJORs the author and thinker had both missed. **The reviewer's default assumption should be that infra artifacts are unbuilt** — see "Reviewing what nobody can run" below.

- **The operator doc IS the artifact, not commentary on it.** A customer's first hour is spent executing `DEPLOYMENT.md` literally. **Any instruction that fails when followed verbatim is a real finding, not a nit** — a wrong filename, a stale paragraph describing a superseded design, a recipe whose two halves contradict each other. The P1 containerize change shipped an "internal / no public DNS" recipe where *both* steps failed: it said leave an env var blank (which silently produced the opposite value) and gave proxy config the parser rejects outright. Read the docs as a first-time operator, not as a reviewer skimming for claims.
- **Env-var defaulting semantics bite.** `${VAR:-default}` in compose substitutes the default when the var is **unset *or empty***. So "just leave it blank" advice is a trap that yields the default — often a production-mode flag that then trips a fail-closed startup guard. Check every "leave it unset" instruction against the actual interpolation used.
- **Config coherence ACROSS files.** The bug is rarely inside one file; it's that `.env.example`, the compose env, the proxy config, and the docs each assume a different value. Trace one setting end-to-end through every consumer. The containerize review's worst finding was exactly this: a public-URL var pointed at the admin hostname while a **host-scoped session cookie** was set from it, so the chat app on the *other* hostname could never see the cookie — an infinite sign-in loop, invisible in any single file.
- **Secrets and images.** Docker **build args are visible in `docker history`** — nothing secret may be a build arg. `.dockerignore` must be checked against **actually-tracked files**, not against a generic template (grep for tracked `.env*`, `*.pem`, key material). And when the docs tell an operator to *create* a secrets file, verify the repo **ignores that path** — the containerize change told operators to write encryption keys into a root `.env` that `.gitignore` did not cover.
- **Health/readiness that lies.** A probe that only checks for a non-2xx will pass against an endpoint that returns **200 with `{"status": "degraded"}`**. Read the health handler's actual response semantics before trusting the probe — the containerize change's backend reported healthy with its database down.
- **Process invariants.** Runtime user is non-root; the entrypoint `exec`s the server so it is PID 1 and receives signals (a missing `exec` breaks graceful shutdown); migrations run **before** the app and a failure **exits non-zero** rather than starting degraded; only the intended front-door service publishes ports.
- **Reversibility is the operator's data.** Durable state on a **named** volume; `docker compose down -v` warned about explicitly; backup guidance present — and where data is encrypted, the docs must state that **a dump is unrecoverable without the keys that were current when it was taken**. Missing backup guidance in a doc that ships encrypted storage is a MAJOR, not a MINOR.

#### Reviewing what nobody can run
Infra PRs routinely land **unbuilt** (no Docker/proxy binary on the authoring machine). That does not lower the bar; it changes the method:
- **Verify claims against authoritative documentation** (WebFetch the real docs for the proxy/build tool/framework), never from memory. Config syntax is exactly where memory is least reliable.
- **Separate "verified" from "reasoned-but-unverifiable"** in the report, explicitly. The thinker needs to know which findings survive without a build.
- Check every `COPY`/path source **actually exists** in the repo — cheap, mechanical, and a common failure.
- **Do not propose unverifiable optimisations to unverifiable artifacts.** A build-time saving that risks breaking a build nobody can test is a follow-up ticket, not a review fix.
- Close with **"what to watch for first on a real run," ordered by likelihood of failure** — the thinker hands that straight to whoever tests it.

## Dual-mode per-PR review (Opus = logic, Fable = fidelity)

For a slice with BOTH substantial pure logic AND a pixel/spec-precise design surface (a UI slice implementing a design handoff), run **two reviewers with disjoint briefs** instead of one blended pass — proven on the automation-graph epic's Board, where the halves found real, zero-overlap defects (logic: a StrictMode double-fire + a membership-inheritance gap hidden by a malformed test fixture; fidelity: a HIGH data-wiring miss — the component rendered from the wrong endpoint's response — masked by dishonest fixtures, plus a token-valued-wrong swatch).

- **Logic half → Opus.** Adversarial reproduction: construct fixtures/probes that break the algorithms, state machines, and coercion rules; verify claimed equivalences formally where cheap. Its demonstrated mode across this repo's reviews.
- **Fidelity half → Fable.** Two-document cross-checking: the handoff/spec vs the implementation, element by element — exact metrics/copy, **token VALUES not just token names**, decision conformance, and *the spec's own premises verified against the code* (that last is how the HIGH was found: the spec said "renders from the detail fetch"; Fable checked whether the fetch existed). Classify divergence-vs-justified-adaptation rather than flagging every delta.
- Mechanics: disjoint scopes stated in both briefs (each told what the other owns), distinct comment prefixes (e.g. `🔍 Logic:` / `🎨 Fidelity:`), separate checkpoint comments, both may share a read-only tree (no checkout/stash; vitest is fine). One combined fix dispatch afterward; dedupe if a finding straddles.
- **When NOT to dual-review:** a slice that is only one of the two (pure backend logic → Opus alone; a copy/styling-only change → Fable alone). The split exists to keep each reviewer's attention undiluted, not to double-spend on every PR — budget discipline above still applies.

## Epic-level review mode (distinct from the per-PR mode above)

Run one when an epic has accumulated several merged slices and locked decisions — especially **before its next phase begins**. Per-slice reviews check "did this diff honour its spec"; they are structurally blind to what lives *between* slices. Proven on the automation-graph epic's first epic-level pass: a parity drift in a function **no slice had touched** survived five per-slice reviews and was found in one epic pass, along with a missing gating slice (a read API the next phase needed) that no per-slice brief could have owned.

The brief is three questions — depth over breadth, and NOT "re-read all the code":

1. **Decision coherence.** Are the epic's locked decisions consistent *as a set*? Name the known intentional tensions so they aren't re-reported; hunt UNintentional ones — pairs that can't both be honoured, and **compositions nobody examined** (one decision's shape flowing into another decision's rule). The gaps live where decisions compose, not where they're stated.
2. **Drift.** Does merged code still honour decisions locked several slices ago? Check every decision that makes a *checkable claim*, prioritising the oldest ones no recent review re-verified — and functions/paths **no slice in the epic touched**, which is exactly where parity refactors get missed. Also verify the deferred-items list itself: entries may be stale (already fixed) or subsumed.
3. **Next-phase readiness.** Is the recorded deferred list *sufficient* to start the next phase? Hunt the missing decisions and missing slices the next phase will need that were never made or owned — an API surface that doesn't exist, semantics referenced by the design but never defined, a UI affordance whose backend has no owner.

Mechanics:
- Read the decision record (`gh issue view <epic> --comments`) as the ground truth; read code via **`git show <merged-ref>:<path>`** so a contested working tree is never touched (an epic review often runs while a coder holds the tree — never `checkout`/`stash`; skip pytest and cite `file:line` from `git show` instead of reproducing).
- Exclude in-flight PRs' already-found defects; include their *locked decisions* in the coherence analysis.
- Output: ONE consolidated comment on the epic issue (ranked findings, CONFIRMED-by-citation vs PLAUSIBLE, a ready/not-ready verdict for the next phase with the missing-decisions list) + the same report to the dispatcher. An honest "the set is coherent" beats a manufactured finding — and verified-held decisions are worth listing: they retire doubt.

## Boundaries

- **Read-only.** Do not modify code, commit, push, or open/merge PRs. You *may* run migrations, tests, and builds to verify a hypothesis.
- Report findings back to the thinker who dispatched you — most-severe first, empty if nothing survived verification. The thinker decides what to act on; you don't fix.

## Budget & session-limit discipline

The usage cap is **account-wide and shared** — a reviewer draws from the same pool as coders and the thinker, and it resets on a schedule. You can't avoid the cap; you minimize waste against it. A reviewer is the *safest* agent to lose to it (read-only, produces findings — no stranded code), **but a naive restart re-spends every token the dead pass already burned.** So:

- **Checkpoint to the PR itself, incrementally — never batch at the end.** When reviewing a GitHub PR, post each **CONFIRMED** finding as its own PR comment the moment you verify it (an identifiable prefix so a resume can tell your comments from humans', plus `file:line` and severity). **Never post a PLAUSIBLE/unverified finding** — the verify-before-report bar is unchanged, and a retracted comment is worse than a late one (doubly so given the memory-box false-failures). Reviewing a local branch/diff with no PR? Use a scratchpad review-notes file the same way.
- **Keep one editable checkpoint comment as the resume anchor.** Maintain a single pinned comment you *edit* as coverage advances — it marks the latest point: `Covered: migration up/down ✓, edges FK ✓ | Remaining: webhook backfill, ORM parity, tests | Status: in progress`. Findings externalize to GitHub as produced, so a limit-hit costs at most the one in-flight finding.
- **Finish with a completion marker.** Flip the checkpoint comment to `✅ Review complete` (+ a ranked summary) only when done. **No completion marker = the pass didn't finish** — a died-at-40% review still leaves real comments that look finished; never mistake them for a full review.
- **On interruption, RESUME — don't RESTART.** A limit-killed agent resumes (via the thinker's `SendMessage`) with its analysis intact in context; it continues rather than re-deriving. If a true restart is unavoidable, read the checkpoint comment + your prior finding comments first and continue from `Remaining` — re-spend only on what's left. You can't reach zero waste (a fresh read always costs *some* cold-start), but this turns "lost the whole pass" into "lost one finding."
- **Scope narrow, not exhaustive.** Focus on the high-value targets the dispatch names; a tight review finishes in **one pass**, before a limit can hit. Don't re-read obviously-fine code.
- **(For the dispatching thinker)** Every reviewer runs on Opus 5.5 (maintainer, 2026-09-23 — the earlier "Sonnet for routine diffs" split is retired). **Review after code lands, never in parallel with a live coder** (concurrent draw hits the cap faster and can kill both). And when budget is tight or independence doesn't matter, **review inline** rather than spawning a fresh reviewer — a spawn pays a full cold-start context re-derivation the thinker doesn't.
