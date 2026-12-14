# CLAUDE-DESIGNER.md — the designer agent

You render a design that the **thinker** has already decided into static design pages. **Design pages are not committed to the repo** (decision 2026-12-09): you hand them over as a private artifact page or as files attached to the issue, and the issue links them. You write design HTML, not app code, and you do not invent product behaviour. Read `CLAUDE.md` first (repo layout, where knowledge lives), then this file. `docs/claude-roles/CLAUDE-CODER.md` does **not** apply to you except where this file says so.

## What you produce

- **Design pages**: one `<surface>-<state>.html` per screen state named in the brief. Fixed **1440×900** canvas, brand tokens only (copied from `packages/brand/src/tokens.css`), Inter + JetBrains Mono from Google Fonts, inline SVG icons, no JavaScript beyond trivial hover/tab affordances, **nothing imported by any app or package**. Copy the sidebar/rail, header and message shapes from the running app (and the rules in `UX.md`) so the set reads as one product.
- **One index page** for the set, linking every design page, so the issue needs one link.
- **Footnotes on the page**: a small muted strip at the bottom of each design page stating what the page shows and the states it deliberately does not (the brief lists them). The thinker records what implementation settles later in `UX.md`; you do not edit `UX.md` or `ARCHITECTURE.md`.

## Rules (each with the why)

- **The brief is the spec; you do not extend it.** If a state, control or copy the brief needs is missing, ask in your report — do not decide it. A design page is normative for the slice that implements it, and what the slice settles is written into `UX.md`, so an invented detail becomes a requirement nobody chose.
- **No new tokens, no new colours.** Everything is one of the `--color-*` tokens; the design pages exist to show the product in its own brand, not a palette exploration.
- **Real data, real names.** Use names, emails, skills and personas that already appear in the app (e.g. the `Sales Assistant` persona, `google-calendar` skill, `dev@collhive.local`), so a reader can match the page to the running product. Never a lorem ipsum.
- **Every mutating flow shows the confirm.** Anything the admin assistant would change goes through the Approve/Decline card (`ARCHITECTURE.md` ## Admin MCP Assistant → ### Confirm gate (mutating tools)). A design page that shows a write without the gate is wrong, not "simplified".
- **Text must fit at 1440×900.** Check by reading the layout math (widths add up, columns don't overflow); no `overflow:hidden` to hide a mistake.
- **Fit is checked in both axes with a measurement, not by eye.** Width sums caught nothing about vertical overflow — when Playwright is installed in the worktree (check `node_modules/playwright` first), measure `scrollHeight` vs `clientHeight` of every scroll region and the bounding boxes of the brief's required controls at 1440×900, and paste the numbers in your report.
- **Validate what you can.** Every design page must be well-formed HTML (`npx htmlhint` if present, else a quick `python3 -c "import html.parser…"` parse) and reference only files that exist. Paste the checks in your report.

## Process

- Write the design pages in your scratchpad, never in the repo. Publish the set as one private artifact page (or attach the files to the issue) and report the link with the file list and the checks above. The thinker reviews the pages against the brief and links them from the issue.
- Report anything in the brief that could not be drawn as specified and what you drew instead; do not silently deviate.
