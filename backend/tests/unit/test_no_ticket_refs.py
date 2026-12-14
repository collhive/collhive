"""No issue or PR numbers in the codebase (CLAUDE.md, "No issue or PR numbers").

A `#9871` in a comment, a doc or a message points at a tracker the reader may not see and
that outlives the repo it cites; the reason belongs next to the code, the ticket in the PR
body. Scans every tracked text file. The allowlist holds the few lines whose `#NNN` is data:
a colour, or a sample the colour linter's own tests feed it.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]

# `#` plus 2-4 digits as a word, optionally `owner/repo#N`; not an HTML entity (`&#8217;`).
TICKET = re.compile(r"(?<![&\w])(?:[\w.-]+/[\w.-]+)?#\d{2,4}\b")

# A link anchor carrying a heading's old ticket (`#the-bus-issue-9876-slice-2`, `id="x-epic-77"`).
TICKET_ANCHOR = re.compile(r"[#\"][\w-]*-(?:issues?|epic)-\d{2,4}\b")

# A review finding's code (`MINOR-2`, `MAJOR-1`, `NIT-3`) points at a PR review the same way.
REVIEW_CODE = re.compile(
    r"\b(?:BLOCKER|MAJOR|MEDIUM|MINOR|NIT)[-\s]#?[A-Z]?\d+\b"
    # `review F4`, `review round 2, F4`, `review fix N1`, `review finding 5`, `review finding #2`:
    # a code for a finding in a review, which means nothing without the review itself.
    r"|\b[Rr]eview(?:\s+round\s+\d+)?,?\s+(?:(?:finding|fix)\s+)?(?:#|[FMNPRL]-?)\d"
    r"|\b[Rr]eview\s+finding\s+[A-Z]?-?#?\d"
    r"|\b[Rr]eview,?\s+\(?finding\s+[A-Z]?-?#?\d"
    r"|\b[Rr]eview\s+\(?[mMnN]\d\b"
    # `finding 2`, `findings 1-4`, `(finding #6)`; not prose such as "finding 2 rows".
    r"|\b[Ff]indings?\s+#?\d+(?!\d*\s+[a-z])"
    r"|\bresidual\s+r\d"
    # A parenthetical lowercase code after a space (`(m1)`, `(n3)`, `(r2)`), not a call
    # like `str(m1)`.
    r"|(?<=\s)\([a-dmnr]\d\)"
    # A review code opening a docstring or comment (`"""N1: ...`, `# N2, the ...`).
    r"|^[ \t]*(?:\"\"\"|#|//|\*)?[ \t]*N[1-9][:,]"
    r"|\b(?:closure|review)\s+round\b"
    r"|\b(?:Slice\s+\d+\s+)?review\s+closure\b"
    # A lettered severity (`MAJOR A`, `MINOR B`): the same kind of review code as `MAJOR-1`.
    r"|\b(?:BLOCKER|MAJOR|MEDIUM|MINOR|NIT)\s+[A-Z]\b"
    # A branch named for its ticket (`origin/9876-some-slug`, `branch 332-some-slug`).
    r"|\borigin/\d{2,4}-[a-z]"
    r"|\bbranch\s+`?(?!20\d\d-)\d{2,4}-[a-z]"
    r"|\b(?:HIGH|LOW)\s+#\d"
    r"|\bround-\d\s+review\b"
    r"|\bP3f\+"
    # `review Fix 2`, `Fix 1 (HIGH ...)`, `Epic-level review`, `MINOR-A`, `Review NIT`, `(MAJOR)`.
    r"|\b[Rr]eview\s+Fix\s+\d"
    r"|\bFix\s+\d+\s+\((?:CRITICAL|HIGH|MEDIUM|LOW)\b"
    r"|\b[Ee]pic-level[- ]review\s+Fix\b|\b[Ee]pic-level-review\b"
    r"|\b(?:MINOR|MAJOR|NIT)-[A-Z]\b"
    r"|\b[Rr]eview\s+NIT\b"
    r"|\((?:MAJOR|MINOR)\)"
    r"|\bround-\d\s+fix\b"
    r"|\bRound\s+\d\s+\([A-Za-z0-9]\)"
    # A slice or phase code in front of "review" (`R2a review`, `P1c-2b-1 review`, `E2 review`).
    r"|\b[A-Z]\d[a-z]?(?:-[0-9a-z]+)*\s+review\b"
    # A strip that cut a name out of a sentence leaves `('s ...)` or `(/S5b)` behind.
    r"|\('s\s"
    r"|\(/[A-Z]\d[a-z]?(?:-\d+)?\)"
    # Stories about a review's own work: "the reviewer's probe", "a review found ...".
    r"|\b[Rr]eviewer's\s+(?:(?:own|exact|precise|live)\s+)*(?:probes?|repros?|reproduction|scenario|shape)\b"
    r"|\b[Rr]eview(?:'s)?\s+(?:found|flagged|caught)\b"
    r"|\breview's\s+own\b"
    # An e2e spec's test data named for its ticket (`E2E Chat 9876 reply`, `E2E Env 9876b`).
    r"|\bE2E (?:Chat|Env) \d{3,4}[a-z]?\b"
    # A review's severity or origin written into the text: `(nit)`, `Nit:`, `slice-3 review`,
    # `found in review`.
    r"|\([Nn]it\)|\bNit:"
    r"|\b[Ss]lice-\d+\s+review\b"
    r"|\bfound\s+(?:in|by|after)\s+review\b"
    # Pointers at an agent's own report or a PR thread a reader of the repo cannot open.
    r"|\b(?:PR/)?final\s+report\b"
    r"|\bthis\s+slice's\s+dispatch\b"
    r"|\b[Ss]ee\s+the\s+coder's\s+report\b"
    r"|\b[Ss]ee\s+(?:the\s+)?PR\s+(?:body|description|thread)\b"
    # A lowercase review code opening a comment or section label (`# m1: ...`, `# -- m3 - ...`,
    # `// n2, the ...`); a variable such as `m1 = ...` after the marker is not one.
    r"|^[ \t]*(?:\"\"\"|#|//|\*|--)[ \t-]*[mn]\d(?:[:,]|\s+[\u2014\u2013-]\s)"
    # A comment line that starts with an orphaned `.`: a ticket reference was cut at a wrap.
    r"|^[ \t]*(?:#|//|\*)[ \t]*\.(?:[ \t]|$)",
    re.MULTILINE,
)

# An e2e spec's test data labelled with its ticket: a quoted string that opens with 3-4 digits
# glued to letters (`"9876skill"`, `'4567save'`, `` `9876A` ``). Unit suffixes (`"2048MB"`,
# `"9750ms"`, `"9750px"`) are quantities, not labels.
E2E_LABEL = re.compile(
    r"[\"'`]\d{3,4}(?!(?:ms|s|px|kb|mb|gb|kib|mib|gib|k|m|b|em|rem|vh|vw|x|st|nd|rd|th)[\"'`\s])"
    r"[A-Za-z]",
    re.IGNORECASE,
)
# An e2e tool or env-var name with the ticket in the middle (`e2e_9876_lookup`, `E2E_9876_SHOT`).
E2E_IDENT = re.compile(r"\be2e_\d{3,4}_", re.IGNORECASE)

E2E_LABEL_PATH = re.compile(r"^(?:apps/[^/]+/)?e2e/.*\.tsx?$")

# A colour literal is not a reference: `color: #777`, `shadowColor: "#000"`, `#0008;`.
COLOUR = re.compile(r"(?:[Cc]olou?r\s*[:=]\s*[\"']?|box-shadow:[^;]*\s)#\d{3,4}\b|#\d{3,4}[;\"']")

# This file names the shapes it looks for.
SELF = "backend/tests/unit/test_no_ticket_refs.py"

BINARY_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".ico", ".icns", ".woff", ".woff2", ".pdf")

# (path, a substring of the line) — every line here is data, not a reference.
ALLOWED: set[tuple[str, str]] = {
    # The colour linter explains which strings it must NOT read as colours.
    ("apps/admin/scripts/check-colors.cjs", '"#239"-style false positives'),
    # The colour linters' tests feed them a reference-shaped sample to prove they skip it.
    ("apps/admin/scripts/check-colors.rules.test.ts", '"to #297."'),
    ("packages/brand/src/no-hand-copies.test.ts", '"  // closes #172, "'),
    ("packages/brand/src/no-hand-copies.test.ts", '"  // see #122 "'),
    # A link to a numbered heading: the anchor is the heading's own number, not a ticket.
    ("docs/architecture/web-chat-events.md", "[Debug payloads](#12-debug-payloads)"),
    # The rule itself, and the reviewer's check of it, show the shape they forbid.
    ("CLAUDE.md", "**No issue or PR numbers in the codebase.**"),
    ("docs/claude-roles/CLAUDE-REVIEWER.md", "**A ticket number in the diff is a finding**"),
}


def _tracked_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files"], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout
    return [f for f in out.split("\n") if f and not f.endswith(BINARY_SUFFIXES)]


def test_no_ticket_references_in_tracked_files():
    found = []
    for rel in _tracked_files():
        if rel == SELF:
            continue
        try:
            text = (REPO / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        if not (
            TICKET.search(text)
            or REVIEW_CODE.search(text)
            or TICKET_ANCHOR.search(text)
            or E2E_IDENT.search(text)
        ):
            continue
        for number, line in enumerate(text.split("\n"), 1):
            if not (
                TICKET.search(COLOUR.sub("", line))
                or REVIEW_CODE.search(line)
                or TICKET_ANCHOR.search(line)
                or E2E_IDENT.search(line)
            ):
                continue
            if any(rel == path and part in line for path, part in ALLOWED):
                continue
            found.append(f"{rel}:{number}: {line.strip()[:120]}")
    assert not found, (
        "Issue/PR numbers in the codebase (CLAUDE.md, 'No issue or PR numbers'): write the "
        "reason instead, and put the ticket in the PR body.\n" + "\n".join(found)
    )


# A file or directory named for its ticket (`9871-some-check.spec.ts`) carries the number into
# every listing and stack trace. Name it for what it holds. (Migrations use `0101_name.py`, an
# underscore, so a leading `\d{2,4}-` on any path component is a ticket-shaped name.)
# A date (`2026-12-09-notes.md`) is not a ticket number.
TICKET_LED_NAME = re.compile(
    r"(?:^|/)(?!\d{4}-\d{2}-\d{2})\d{2,4}-"
    # A slice code leading a name (`r3-users.spec.ts`, `u2-admin.spec.ts`, `r4b-x.spec.ts`).
    r"|(?:^|/)(?!e2e-)[a-z]\d[a-z]?-[^/]*\.(?:spec|test)\.tsx?$"
)


def test_no_e2e_label_is_named_for_a_ticket():
    found = []
    for rel in _tracked_files():
        if not E2E_LABEL_PATH.match(rel):
            continue
        try:
            lines = (REPO / rel).read_text(encoding="utf-8").split("\n")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        found += [
            f"{rel}:{n}: {line.strip()[:120]}"
            for n, line in enumerate(lines, 1)
            if E2E_LABEL.search(line)
        ]
    assert not found, (
        "An e2e label that starts with a ticket number (CLAUDE.md, 'No issue or PR numbers'): "
        "name it for what the spec tests.\n" + "\n".join(found)
    )


def test_no_file_or_directory_is_named_for_a_ticket():
    found = [rel for rel in _tracked_files() if TICKET_LED_NAME.search(rel)]
    assert not found, (
        "Files or directories named `<number>-<slug>` (CLAUDE.md, 'No issue or PR numbers' - "
        "file names count): rename each to a descriptive name without the number.\n"
        + "\n".join(found)
    )


def test_the_pattern_catches_the_shapes_it_is_for():
    for sample in ("see #9871", "(issue #4567)", "PR #89 review", "org/repo#12"):
        assert TICKET.search(COLOUR.sub("", sample)), sample
    for sample in ("review MINOR-2", "MAJOR-1's fix", "(NIT-10)"):
        assert REVIEW_CODE.search(sample), sample
    assert TICKET_LED_NAME.search("apps/admin/e2e/9871-some-check.spec.ts")
    assert TICKET_LED_NAME.search("docs/45-notes/readme.md")
    assert TICKET_LED_NAME.search("apps/admin/e2e/r3-users-access.spec.ts")
    assert TICKET_LED_NAME.search("apps/admin/e2e/u2-admin-users.spec.ts")
    assert TICKET_LED_NAME.search("apps/admin/e2e/r4b-x-y.spec.ts")
    assert not TICKET_LED_NAME.search("apps/admin/e2e/e2e-up.spec.ts")
    assert not TICKET_LED_NAME.search("scripts/e2e-up.sh")
    for sample in ("e2e_9876_lookup", "process.env.E2E_9876_SHOT", "E2E_4567_x"):
        assert E2E_IDENT.search(sample), sample
    assert not E2E_IDENT.search("e2e_blueprint_lookup")
    assert not TICKET_LED_NAME.search("docs/2026-12-09-notes.md")
    assert not TICKET_LED_NAME.search("apps/admin/e2e/some-check.spec.ts")
    assert not TICKET_LED_NAME.search("backend/db/migrations/versions/0101_name.py")
    for sample in (
        "review F4",
        "Review round 2, F4 fix",
        "review fix N1",
        "review finding 5",
        "review finding #2",
        "review m3",
        "(E3b review n2)",
        "(finding #6)",
        "HIGH #4 - clearing a field",
        "LOW #2",
        "round-3 review finding",
        "review MINOR 3",
        "(BLOCKER F1)",
        "P3d+P3e review (finding 5)",
        "review, finding 5",
        "P3f+P5",
        "E2E Chat 9876 which contract",
        "E2E Chat 9876b reply",
        "E2E Env 9876",
        "the review's finding 1",
        "(finding 2)",
        "findings 1-4",
        "residual r2",
        "see the note (n3) there",
        "the closure round",
        "a review round",
        "Slice 2 review closure",
        "E2c review round 3, MAJOR A",
        "MINOR B",
        "a throwaway merge of origin/9876-some-slug",
        "(branch 9876-some-slug)",
        "review Fix 2",
        "P1c-2b-1 review Fix 1",
        "Fix 1 (HIGH - a live 500)",
        "Epic-level review Fix 2.1",
        "Epic-level-review Fix 2.1",
        "MINOR-A",
        "Review NIT",
        "(MAJOR)",
        "the round-2 fix",
        "Round 2 (A):",
        "the R2a review",
        "the S4 review",
        "see ('s rule)",
        "the guard (/S5b) runs",
        "the reviewer's probe",
        "the reviewer's own repro",
        "a review found it",
        "the review's own failure",
        "a small fix (nit)",
        "Nit: rename it",
        "added in slice-3 review",
        "a gap found in review",
        '"""N1: the first case',
        "# -- m3: one failing call",
        "    # m2: an absolute node",
        "# --- m1 - the diff must stay clean",
        "// n2, the second",
        "# N2, the second",
        "fails (a1) is logged",
        "see the PR body for the output",
        "see the coder's report",
        "per this slice's dispatch",
        "see the final report",
        "a comment line\n# . that continues here",
        "a doc line\n * . that continues here",
    ):
        assert REVIEW_CODE.search(sample), sample
    for sample in (
        "a code review of the diff",
        "review the milestone M3 plan",
        "peer review 2024",
        "review manifest 3",
        "review n items",
        "a finding number 6",
        "minor 3D tweak",
        "E2E Chat ask-user reply",
        "E2E Chat 12 items",
        "a MAJOR version bump",
        "the findings are listed below",
        "str(m1) and render(r2)",
        "origin/main and origin/release-2",
        "the branch 2026-dec-cleanup",
        "finding 2 rows in the table",
        "an R2 value and a code review",
        "the fix (MAJOR version) ships",
        "a reviewer reads the diff",
        "a nitpick about spacing",
        "the report below, and a final result",
        "a path like ../x and an ellipsis ... in a comment",
        "# ... elided",
        "an N1 value",
        "    m1 = parse(x)",
        "# the m1 helper reads it",
        "m2 = m1 + 1  # sum",
        "a pair (a1b) here",
    ):
        assert not REVIEW_CODE.search(sample), sample
    assert not REVIEW_CODE.search("UTF-8, SHA-256, HTTP-2")
    for sample in ('label: "9876skill"', "{ label: '4567save' }", "name: `9876A`"):
        assert E2E_LABEL.search(sample), sample
    for sample in ('"2048MB"', '"9750ms"', '"9750px"', 'label: "skill"', '"2026-01"', '"12abc"'):
        assert not E2E_LABEL.search(sample), sample
    assert E2E_LABEL_PATH.match("apps/web/e2e/ask-user.spec.ts")
    assert E2E_LABEL_PATH.match("e2e/helpers.ts")
    assert not E2E_LABEL_PATH.match("apps/web/lib/x.ts")
    for sample in ("[the bus](#the-bus-issue-9876-slice-2)", '<a id="x-epic-77"></a>'):
        assert TICKET_ANCHOR.search(sample), sample
    assert not TICKET_ANCHOR.search("[the bus](#the-bus)")
    for sample in ("color: #777", 'shadowColor: "#000"', "&#8217;", "#1", "x#9871"):
        assert not TICKET.search(COLOUR.sub("", sample)), sample


# A work-slice label (`S6a`, `P1b-2`, `E2c`, `slice 3`, `slice B`, `pre-D3`) means nothing to a
# reader without the plan it came from. Write what it referred to, or nothing.
SLICE_CODE = re.compile(
    r"\b[Ss]lices?[ -]\d"
    r"|\b[Ss]lices?[ -][A-Z]\d?\b"
    # A lowercase letter after "slice" (`slice b`), but not prose such as "slice a list".
    r"|\b[Ss]lices?[ -][b-h]\d?\b"
    r"|\bS[1-9]\d?[a-d](?:-\d+)*\b"
    r"|\bS[1-9]-\d\b"
    r"|\b[BDEFMPRTUWX][1-9]\d?[a-d]\d?(?:-[0-9A-Za-z]+)*\b"
    # A doubled-letter plan code (`CC1`, `BB3`); `CC0` (a licence) starts at 1.
    r"|\b(?:AA|BB|CC|DD)[1-9]\b"
    r"|\bP[0-9]-[A-Z0-9]\w*"
    r"|\b[Pp]re-[BDEMPRSTUW][0-9]\b"
    r"|\b(?:decisions?|since|until|as of) (?:S[124-9]\d?|[BDEMPRTUWX][1-9]\d?)\b"
    # A plan decision named by letters (`decision BB3`, `Locked decision X1`, `decision H`).
    r"|\b[Dd]ecisions? (?:[A-Z]{2}\d|[A-Z]\d|[B-HJ-Z])\b"
    r"|\b[Ll]ocked decisions? [A-Z]{1,2}\d?\b"
)

# A plan code inside a snake_case or CONSTANT identifier (`_p3b1_`, `PRE_D2_FRAMING`,
# `test_decision_m_x`, `t6_get_skill`, `test_x1_mint`); `\b` does not fire between `_` and a
# letter, so use look-arounds. A lowercase `t<digits>_` or `x<digits>_` prefix is a test or
# import-alias code (`t0_` and a bare `x1_px` are a time and a coordinate, not codes); a name
# with a letter or digit before it (`utf8_`, `ipv4_`, `x509_`) or
# another leading letter (`md5_`, `s3_`, `h2_`, `b64_`, `p95_`) is not matched.
IDENT_CODE = re.compile(
    r"(?<![A-Za-z0-9])(?:p\d{1,2}[a-d]\d?|pre_d\d|decision_[a-z])(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])(?-i:t[1-9]\d?_|(?<=test_)x\d{1,2}_)(?=[a-z])",
    re.IGNORECASE,
)

# A file named for its plan code (`test_q12c1_widgets.py`, `test_k4b_widgets.py`,
# `test_widgets_slice5.py`).
SLICE_CODE_NAME = re.compile(r"(?:^|[/_-])(?:[a-z]\d{1,2}[a-d]\d?|p\d{1,2})(?=[_.-])|slice\d")


def test_no_file_is_named_for_a_slice_code():
    found = [rel for rel in _tracked_files() if SLICE_CODE_NAME.search(rel)]
    assert not found, (
        "Files named for a work-slice code: rename each for what it holds.\n" + "\n".join(found)
    )


_WRAP_PREFIX = re.compile(r"^\s*(?:#|//|\*|--)?\s*")


def _wrapped_code(lines: list[str], number: int) -> bool:
    """A code split by a line wrap (`decision` / `H`): the line joined to the next one."""
    if number >= len(lines):
        return False
    first = lines[number - 1].rstrip()
    joined = first + " " + _WRAP_PREFIX.sub("", lines[number])
    return any(m.start() < len(first) < m.end() for m in SLICE_CODE.finditer(joined))


def test_no_slice_codes_in_tracked_files():
    found = []
    for rel in _tracked_files():
        if rel == SELF or rel.endswith("package-lock.json") or "node_modules" in rel:
            continue
        try:
            text = (REPO / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        lines = text.split("\n")
        for number, line in enumerate(lines, 1):
            if SLICE_CODE.search(line) or IDENT_CODE.search(line) or _wrapped_code(lines, number):
                found.append(f"{rel}:{number}: {line.strip()[:120]}")
    assert not found, (
        "Work-slice codes in the codebase: write what they referred to, or drop them.\n"
        + "\n".join(found)
    )


def test_the_slice_code_pattern_catches_the_shapes_it_is_for():
    for sample in (
        "(S6a schema, wired here in S6d)",
        "migration 0181, S4c-1",
        "pre-S6b rows",
        "the P1b-2 runner",
        "slice 3",
        "Slice 1b",
        "(slice B)",
        "the OAuth form (slice b): reading",
        "E2c builds it",
        "T2a projection",
        "P1-B2",
        "pre-D3 name",
        "since S2",
        "decision D1",
        "the P10d-2 dispatch",
        "P10a conversations",
        "F6a's explicit constraint",
        "decision D11",
        "Locked decision X1",
        "decision BB3",
        "decision H",
        "the root (decision H says so)",
        "(decision E, ...)",
        "slice B1",
        "Slice B2",
        "(X4a)",
        "the P2b1 fixture",
        "the CC1 rule and BB3",
    ):
        assert SLICE_CODE.search(sample), sample
    for sample in (
        "test_for_each_p3b1_fields",
        "_P10D1_TAIL",
        "PRE_D2_FRAMING",
        "test_decision_m_x",
        "from tools import get_skill as t7_get_skill",
        "def t7_list_input():",
        "async def test_x2_mint_is_one_time(db):",
    ):
        assert IDENT_CODE.search(sample), sample
    for sample in (
        "md5_sum",
        "http2_client",
        "decision_log",
        "the p95 value",
        "oauth2_flow",
        "s3_store",
        "utf8_text",
        "ipv4_address",
        "x509_name",
        "b64_encode",
        "h2_stream",
        "sha256_hex",
        "test_q_items",
        "t0_start = now()",
        "x1_px = 4",
    ):
        assert not IDENT_CODE.search(sample), sample
    # A code split over two comment lines is caught; unrelated adjacent lines are not.
    assert _wrapped_code(["# root resolution (decision", "# H) and check"], 1)
    assert _wrapped_code(["a decision", "    P's guard"], 1)
    assert not _wrapped_code(["# the decision", "# is final"], 1)
    assert not _wrapped_code(["x = 1", "y = 2"], 1)
    for sample in (
        "S256",
        "E501",
        "F401",
        "B008",
        "Q3",
        "m1",
        "B2B",
        "stored in S3",
        "an S3 backend",
        "`text.slice(0, 80)`",
        "a slice of the list",
        "to slice a list in two",
        "T0 = datetime(2026, 9, 1)",
        "persona P1",
        "S608",
        "F1 key",
        "the decision is final",
        "a decision A or B? no",
        "MD5 and UTF8 and HTTP2",
        "OAuth2 with IPv4",
        "CO2 and CC0-1.0",
        "ID1 and a3",
    ):
        assert not SLICE_CODE.search(sample), sample
    for name in (
        "backend/tests/unit/test_q12c1_widgets.py",
        "backend/tests/integration/test_k4b_widgets.py",
        "backend/tests/integration/test_p8_widgets.py",
        "backend/tests/integration/test_widgets_slice5.py",
        "backend/tests/integration/test_widgets_p11c3.py",
    ):
        assert SLICE_CODE_NAME.search(name), name
    for name in (
        "backend/tests/unit/test_s3_store.py",
        "apps/web/e2e/ask-user.spec.ts",
        "a/md5_sum.py",
    ):
        assert not SLICE_CODE_NAME.search(name), name


# Narrative that points at a tracker or at a planning decision that no reader of the repo can
# open: "this issue", "the issue's design comment", "Decision 4 = B", "decision (A)", and the
# retired in-repo task folders. State the behaviour or the reason itself. The role docs talk
# about GitHub issues themselves ("the issue's decision comments"), so they are not scanned.
NARRATIVE_REF = re.compile(
    r"\b(?:[Tt]his|[Tt]hat)\s+issue\b"
    r"|\bthe\s+issue's\b"
    r"|\b[Dd]ecision\s+\d+\s*=\s*[A-Z]\b"
    r"|\b[Dd]ecision\s+\([A-Z]\)"
    r"|\b[Dd]ecision\s+option\s+[A-Z]\b"
    r"|\bTASKS(?:-TESTER|-THINKER)?/"
    # Pointers at an agent's dispatch or report, which no reader of the repo can open.
    r"|\b[Pp]er\s+the\s+dispatch\b|\bin\s+its\s+report\b"
    # The same agent hand-off told as history: "the dispatch's framing", "the dispatch also
    # named", "the dispatch explicitly asks", "framing from the dispatch".
    r"|\b[Tt]he\s+dispatch's\s+(?:framing|literal|ask\b|\")"
    r"|\b[Tt]he\s+dispatch\s+(?:explicitly|also\s+named|asks\s+for\b)"
    r"|\bframing\s+from\s+the\s+dispatch\b"
    r"|\bcodename\b"
    # Pointers at a spec, handoff or report note that is not in the repo. "spec" alone is
    # legitimate (a Playwright spec file, a stdio launch spec), so only these phrasings count.
    r"|\breport\s+notes\b|\b[Tt]he\s+original\s+spec\b|\bdraft\s+of\s+the\s+spec\b"
    r"|\bspec'd\b|\b[Tt]he\s+spec(?:'s)?\s+(?:calls\s+out|describes|comment)\b"
    r"|\bmatching\s+the\s+spec\b|\bhandoff's\s+\d"
    # A step code of a private plan ("step 4a", "step 5b", "epic step 6"), and a review's own
    # section labels or drafting notes. Plain "step 3" is ordinary prose and is not matched.
    r"|\b[Ss]tep\s+\d[a-z]\b|\b[Ee]pic\s+step\s+\d"
    r"|---\s+nits?\s+-|\bthe\s+nits\b"
    r"|\b[Aa]n\s+earlier\s+draft\s+of\b"
    # A review finding's number used as a label ("minor 3: ...", """Minor 2: ...""") and a
    # step of a private plan told as a parenthesis ("(step 2 re-keyed)").
    r"|\b[Mm]inor\s+\d\s*[:,]|\(step\s+\d+\s+re-keyed\)"
    # A comment correcting its own earlier wording: the fix belongs in git, not in the text.
    r"|\bthis\s+(?:docstring|comment)\s+(?:used\s+to|previously)\s+(?:also\s+)?(?:claim|say|said)"
    r"|\bcorrected\s+here\b"
    # A note labelled as a correction of its own earlier wording, and a note about an earlier
    # version of the same comment, docstring or bullet. State the current fact only.
    r"|(?:^|[#*/\"'>`]|\s{2,})\s*\**[Cc]orrect(?:ed|ion)\b\**\s*[:.]"
    r"|\bCORRECTION:"
    r"|\bthis\s+(?:docstring|comment|note|bullet)\s+(?:previously|was\s+first\s+written)"
    r"|\bwhen\s+this\s+(?:docstring|comment|note|bullet)\s+was\s+first\s+written"
    r"|\b[Aa]n\s+earlier\s+version\s+of\s+this\s+(?:note|docstring|comment|branch|doc|fix|file)\b"
    r"|\([Cc]orrected\s*[:)]|\.\s+Corrected\s*:|\bcorrected\s+docstring\b|\bCORRECTED\s*\("
    r"|\b[Tt]he\s+original\s+claim\s+(?:was|were|is|had)\b"
    # A plan-section label ("(addendum)", "F-addendum", "addendum to issue ...") and its cut-off
    # remnants (", -WS)"), and a note about an unnamed edit ("unchanged by this revision").
    r"|\(addendum\)|\bF-addendum\b|\baddendum\s+to\s+issue\b|\b(?:this|the)\s+addendum\b"
    r"|[,(]\s+-[A-Z]{2,4}\b|\bunchanged\s+by\s+this\s+revision\b"
    r"|(?<![-\w])open\s+branch\b"
)


# A section code of a design spec that is not in the repo, written as a feature label in the UI
# packages and apps: "the branch editor (§1)", "(§2, the fan-in editor)", "a §2 rule",
# "the handoff's §2e vocabulary". A real pointer names its file ("UX.md §Brand Identity") or a
# standard ("RFC 7538 §3"), so a parenthesis that opens on the section sign, a section sign
# right after an article or "handoff's", or the sign with a lettered sub-section is the label.
SECTION_LABEL = re.compile(
    r"\(§\d"
    r"|\b(?:the|a|an|its|this|per)\s+§\d"
    r"|\bhandoff(?:'s)?\s+§\d"
    r"|§\d[a-z]\b"
)
SECTION_LABEL_PATH = re.compile(r"^(?:apps|packages)/")


def test_no_spec_section_labels_in_ui_code():
    found = []
    for rel in _tracked_files():
        if rel == SELF or not SECTION_LABEL_PATH.match(rel) or "node_modules" in rel:
            continue
        if rel.endswith("package-lock.json"):
            continue
        try:
            text = (REPO / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        found += [
            f"{rel}:{n}: {line.strip()[:120]}"
            for n, line in enumerate(text.split("\n"), 1)
            if SECTION_LABEL.search(line)
        ]
    assert not found, (
        "A section code of a spec that is not in the repo: name the feature, drop the code.\n"
        + "\n".join(found)
    )


def test_the_section_label_pattern_catches_the_shapes_it_is_for():
    for sample in (
        "the branch editor (§1)",
        "setEdgeOutcome (§1, the branch editor)",
        "(§3 — the matrix: plain",
        "a §2 last-inbound-edge removal",
        "the handoff's surviving §2e vocabulary",
        "renders the §2e teach-line",
    ):
        assert SECTION_LABEL.search(sample), sample
    for sample in (
        "(RFC 7538 §3) with no Cache-Control",
        "Debian Policy §5.6.1; never ending in `-`",
        "see UX.md §Brand Identity",
        "ARCHITECTURE.md §Static Credential Auth",
        "a section sign § alone",
    ):
        assert not SECTION_LABEL.search(sample), sample


def test_no_tracker_narrative_in_tracked_files():
    found = []
    for rel in _tracked_files():
        if rel == SELF or rel.endswith("package-lock.json") or "node_modules" in rel:
            continue
        if rel.startswith(("docs/claude-roles/", ".github/")) or rel == "CONTRIBUTING.md":
            continue
        try:
            text = (REPO / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        if not NARRATIVE_REF.search(text):
            continue
        for number, line in enumerate(text.split("\n"), 1):
            if NARRATIVE_REF.search(line):
                found.append(f"{rel}:{number}: {line.strip()[:120]}")
    assert not found, (
        "Narrative that points at a tracker or a planning decision: state the behaviour or "
        "the reason itself.\n" + "\n".join(found)
    )


def test_the_narrative_pattern_catches_the_shapes_it_is_for():
    for sample in (
        "closes the bug this issue reports",
        "That issue is about caching",
        "the issue's own example",
        "hidden from admins (Decision 4 = B)",
        "decision 2 = A, as agreed",
        "the signing secret (decision (A), symmetric)",
        "(Decision option A: keep it)",
        "the TASKS/ folder",
        "Covers, per the dispatch:",
        "despite the dispatch's framing of it",
        "The positive case the dispatch explicitly asks for",
        "the MAP alternative the dispatch also named",
        'the "fake root" framing from the dispatch',
        "the dispatch's literal ask",
        "shown failing in its report",
        "the project's codename",
        "TASKS-TESTER/notes.md",
        "see this file's report notes",
        "Adaptation from the original spec",
        "an earlier draft of the spec said",
        "with the spec'd labels",
        "the spec calls out",
        "matching the spec",
        "the spec comment names one",
        "the handoff's 1a carries none",
        "Thin transport adapter (step 4b): every handler",
        "the auth boundary (step 5b)",
        "(epic step 6)",
        "# --- nits ------------",
        "a new prompt, and the nits.",
        "as an earlier draft of this docstring said",
        "An earlier draft of this change left Blocks bare",
        '"""Minor 2: the environment keeps its image',
        "# --- minor 3: the second-prompt lock ---",
        '"""Minor 3, and the always-delete guarantee',
        '**"Load a skill" (step 2 re-keyed).**',
        "this docstring used to also claim a thing",
        "this comment previously said it",
        "(corrected here to match the token file)",
        "CORRECTION: the font-size claim holds",
        "**Corrected:** this docstring is wrong",
        "# Correction: the card reads it",
        "this docstring previously claimed a thing",
        "when this bullet was first written",
        "as an earlier version of this note said",
        "another open branch appends its own test",
        "(Corrected: the first cut was wrong)",
        "retry loop (corrected) - separate",
        "text. Corrected: the entrypoint now branches",
        "(corrected docstring: the previous wording)",
        "Downgrade - CORRECTED (this claim was copied)",
        "an earlier version of this branch introduced it",
        "An earlier version of this doc showed a placeholder",
        "an earlier version of this fix",
        "an earlier version of this file",
        "The original claim was wrong",
        "two (addendum).** On either signal",
        "* F-addendum / fails fast, before",
        '(addendum to issue "some-slug": checks must fail)',
        "The first cut of this addendum ran it",
        "over /api and, -WS, runs the assistant",
        "the assistant (/ws/admin/agent, -WS), and",
        "(locked decision, unchanged by this revision)",
    ):
        assert NARRATIVE_REF.search(sample), sample
    for sample in (
        "the issue marker shows a problem",
        "keep the issue in that list",
        "a graph issue code",
        "decision 2026-12-09",
        "decision 4 is documented in ARCHITECTURE",
        "a decision (maintainer, 2026-09-04)",
        "the tasks/ directory of the sandbox",
        "link the issue in the PR body",
        "a tool dispatch's audit row",
        "the nested dispatch's credential lookup",
        "the dispatch path opens no session",
        "the dispatch loop asks the registry",
        "the dispatch asks the runner for a slot",
        "persona-selection.spec.ts covers it",
        "this spec file mocks the socket",
        "the e2e spec waits for the banner",
        "a stdio launch spec",
        "the spec of the wire format is in docs",
        "operations discovered from the spec of the API",
        "the package the spec names",
        "step 3 of the wizard",
        "Step 2: run migrations",
        "re-sends step 5 of a tool loop",
        "steps 1-4",
        "a minor version bump",
        "a Minor release: 3 changes",
        "minor 3.x of the library",
        "the comment says what the docstring used",
        "a gamma-corrected blend",
        "a corrected value is stored",
        "the correction applied is logged",
        "an earlier version of the schema had one column",
        "a branch of the tree",
        "the fail-open branch has no coverage",
        "ALL NECESSARY SERVICING, REPAIR OR CORRECTION.",
        "ends the turn immediately — no self-correction.",
        "error-corrected memory",
        "an earlier version of the file format",
        "the originally claimed value is stored",
        "a value (corrected 2026-09-03; see the note)",
        "the original claim value is read from the token",
        "the tools served by this revision",
        "an addendum to the contract is signed",
        "a range such as 5, -3 or 7",
        "the offset is (a, -b) here",
    ):
        assert not NARRATIVE_REF.search(sample), sample


# An item number of a private planning list used as a label: "(decision 4)", "Decision 5: ...",
# "decisions 2 and 5", "decisions 1-4". The decision itself belongs in the text, with its date
# where the date matters ("decision 2026-11-08"), never as a number nobody can look up.
DECISION_NUMBER = re.compile(r"\b[Dd]ecisions?\s+\d+[a-z]?\b(?!\d*-\d\d-\d\d)")


def test_no_numbered_decision_labels_in_tracked_files():
    found = []
    for rel in _tracked_files():
        if rel == SELF or rel.endswith("package-lock.json") or "node_modules" in rel:
            continue
        try:
            text = (REPO / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        for number, line in enumerate(text.split("\n"), 1):
            if DECISION_NUMBER.search(line):
                found.append(f"{rel}:{number}: {line.strip()[:120]}")
    assert not found, (
        "A decision cited by its item number in a planning list: say the decision itself, "
        "with its date where it matters.\n" + "\n".join(found)
    )


def test_the_decision_number_pattern_catches_the_shapes_it_is_for():
    for sample in (
        "cut off at the limit (decision 4)",
        "Decision 5: failed tool calls in a row",
        "# Decision 5 - failed tool calls",
        "kept and marked (decisions 2 and 5)",
        "is dropped automatically (decision 3b)",
        "(Decisions 1-4)",
        "the security-relevant case (decision 2, 2026-11-08)",
        "**Webhooks (decision 4).**",
    ):
        assert DECISION_NUMBER.search(sample), sample
    for sample in (
        "decision 2026-11-08",
        "decisions 2026-11-04 and 2026-11-08",
        "Decision 2026-10-22 (maintainer)",
        "the decision is made",
        "decision-making",
        "a decision (maintainer, 2026-09-04)",
        "the decision is the admin's",
        "decision tree 3",
    ):
        assert not DECISION_NUMBER.search(sample), sample


# A choice from a private design discussion cited by its letter: "(option C, decided 2026-10-12)",
# "Option A was rejected". Describe the choice itself (and keep the date where it matters). The
# files below list real options to a reader (a guide offering two ways to set something up).
OPTION_LETTER = re.compile(r"\b[Oo]ptions? [A-D]\b")
OPTION_LETTER_ALLOWED = {"docs/guides/remote-runner.md"}

# A design file the repository does not hold, cited as the source of a rule: "artboard 3",
# "per the mockup", "admin-modern-overview.html", "_admin-modern-shared.css". State the rule itself.
DESIGN_FILE_REF = re.compile(
    r"artboard|\bmockups?\b|_?(?:admin|chat)-(?:modern|light)-|\b(?:chat|admin)-[a-z0-9-]+\.html\b"
    r"|\b(?:admin-(?:skill-editor|blocks-trigger|aistep-[a-z]+|persona-new|attach-skills)"
    r"|chat-(?:automation-(?:view|new)|delivery-thread|handoff|skill-new))\b(?!/)",
    re.IGNORECASE,
)


def _text_lines():
    for rel in _tracked_files():
        if rel == SELF or rel.endswith("package-lock.json") or "node_modules" in rel:
            continue
        try:
            text = (REPO / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        for number, line in enumerate(text.split("\n"), 1):
            yield rel, number, line


def test_no_option_letters_in_tracked_files():
    found = [
        f"{rel}:{number}: {line.strip()[:120]}"
        for rel, number, line in _text_lines()
        if rel not in OPTION_LETTER_ALLOWED and OPTION_LETTER.search(line)
    ]
    assert not found, (
        "A choice from a private design discussion cited by its letter: describe the choice "
        "itself (keep its date where it matters), e.g. '(decided 2026-10-12)' or 'The "
        "alternative, X, was rejected: ...'.\n" + "\n".join(found)
    )


def test_no_design_file_pointers_in_tracked_files():
    found = [
        f"{rel}:{number}: {line.strip()[:120]}"
        for rel, number, line in _text_lines()
        if DESIGN_FILE_REF.search(line)
    ]
    assert not found, (
        "A pointer at a design file (artboard, mockup, design HTML or CSS) that is not in the "
        "repository: write the rule itself ('radius 10px'), not where it came from; if there "
        "was no design, say the change follows the established conventions.\n" + "\n".join(found)
    )


def test_the_option_and_design_patterns_catch_the_shapes_they_are_for():
    for sample in (
        "(option C, decided 2026-10-12)",
        "storage option B",
        "Option A was rejected: personal skills",
        "the maintainer's decision, option B",
    ):
        assert OPTION_LETTER.search(sample), sample
    for sample in (
        "an option for the operator",
        "options a and b",
        "the Option Group",
        "optional",
    ):
        assert not OPTION_LETTER.search(sample), sample
    for sample in (
        "radius 10px (artboard 3)",
        "per the Artboards",
        "no mockup mandated a full page",
        "see `admin-modern-overview.html`",
        "`_admin-modern-shared.css`'s `.pill`",
        "matches chat-new.html's start state",
        "per the `admin-skill-editor` design",
        "`admin-aistep-prompt` / `admin-aistep-skill`",
        "backs `chat-automation-view`'s table",
        "_chat-modern-shared.css draws",
    ):
        assert DESIGN_FILE_REF.search(sample), sample
    for sample in (
        "mockUpload.mockReset()",
        "the original design's 14px",
        "chat-ui and chat-core",
        "admin-agent tools",
        "GET /api/admin/personas",
        "the chat-runner service and chat-runners profile",
        "an admin-users.spec.ts e2e",
    ):
        assert not DESIGN_FILE_REF.search(sample), sample


# A test file named in a comment, docstring or doc must exist in the tree: a pointer at a file
# that was never published or was renamed sends the reader nowhere. A name written with a
# directory is compared as a full repo-relative path; a bare name by its file name. The names
# below are provenance of a file that was split or replaced ("moved from test_migrations.py"),
# allowed only in the files that say so, or a literal used as test data.
_TEST_FILE_NAME = re.compile(r"(?:[A-Za-z0-9_.-]+/)*\btest_[a-z0-9_]+\.py\b")
_TEST_FILE_PROVENANCE = {
    "test_migrations.py": {
        "backend/tests/fixtures/migration_contracts.py",
        "backend/tests/contracts/conftest.py",
        *(f"backend/tests/contracts/test_migrations_part{n}.py" for n in range(1, 9)),
    },
    "test_provider_sdk.py": {"backend/tests/unit/test_provider_kinds.py"},
    "test_supervisor_tool_image_feed.py": {
        "backend/tests/integration/test_tool_loop_image_feed.py"
    },
}
_TEST_FILE_DATA = {"test_migration_9999_x.py", "test_other.py"}
_TEXT_FILE_SUFFIXES = (
    ".py",
    ".md",
    ".ts",
    ".tsx",
    ".js",
    ".mjs",
    ".cjs",
    ".sh",
    ".yml",
    ".yaml",
    ".toml",
    ".css",
    ".txt",
)


def _test_file_is_missing(name: str, rel: str, tracked: set[str]) -> bool:
    base = name.rsplit("/", 1)[-1]
    if base in _TEST_FILE_DATA or rel in _TEST_FILE_PROVENANCE.get(base, ()):
        return False
    if "/" in name:
        # A path in a doc may start below `backend/` ("tests/unit/..."): match whole directory
        # segments from the end, never the bare file name.
        return not any(path == name or path.endswith("/" + name) for path in tracked)
    return not any(path.rsplit("/", 1)[-1] == base for path in tracked)


def test_every_test_file_named_in_text_exists():
    tracked_list = _tracked_files()
    tracked = set(tracked_list)
    found = []
    for rel in tracked_list:
        if rel == SELF or "node_modules" in rel or not rel.endswith(_TEXT_FILE_SUFFIXES):
            continue
        if not rel.startswith(("backend/", "apps/", "packages/", "scripts/")) and not rel.endswith(
            ".md"
        ):
            continue
        try:
            text = (REPO / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        for number, line in enumerate(text.split("\n"), 1):
            for match in _TEST_FILE_NAME.finditer(line):
                name = match.group(0)
                if _test_file_is_missing(name, rel, tracked):
                    found.append(f"{rel}:{number}: {name}")
    assert not found, "A test file that is not in the tree is named:\n" + "\n".join(found)


def test_a_wrong_directory_or_a_stale_provenance_is_caught():
    tracked = {"backend/tests/unit/test_x.py"}
    assert not _test_file_is_missing("backend/tests/unit/test_x.py", "a.md", tracked)
    assert not _test_file_is_missing("test_x.py", "a.md", tracked)
    assert _test_file_is_missing("backend/tests/integration/test_x.py", "a.md", tracked)
    assert _test_file_is_missing("test_y.py", "a.md", tracked)
    assert _test_file_is_missing("test_migrations.py", "backend/tests/unit/test_z.py", tracked)
    assert not _test_file_is_missing(
        "test_migrations.py", "backend/tests/contracts/test_migrations_part3.py", tracked
    )


def test_the_test_file_name_pattern_finds_names():
    assert _TEST_FILE_NAME.findall("see test_audit_stats.py and test_x2.py, not tests.py") == [
        "test_audit_stats.py",
        "test_x2.py",
    ]


# The product's earlier name must not ship: not plain, not in any case, not spaced or dotted
# out, not reversed. Two migrations and their tests name a reserved sandbox path that older
# databases still hold, so they keep it. The name is built from pieces so this file does not
# contain it.
_OLD = "man" + "tle"
OLD_NAME = re.compile(
    r"[ \t._-]?".join(_OLD) + "|" + r"[ \t._-]?".join(reversed(_OLD)),
    re.IGNORECASE,
)
OLD_NAME_ALLOWED = {
    "backend/db/migrations/versions/0189_environment_build_files.py",
    "backend/db/migrations/versions/0202_environment_files_reserved_path.py",
    "backend/tests/contracts/test_migration_0189_environment_build_files.py",
    "backend/tests/contracts/test_migration_0202_environment_files_reserved_path.py",
}


def test_the_old_product_name_is_gone():
    found = []
    for rel in _tracked_files():
        if rel == SELF or rel in OLD_NAME_ALLOWED or "node_modules" in rel:
            continue
        # Lockfiles hold base64 integrity hashes, and a spaced-out pattern matches a few
        # letters of those by chance; their package names are checked through package.json.
        if rel.endswith("package-lock.json") or rel.endswith(".lock"):
            continue
        if OLD_NAME.search(rel):
            found.append(rel)
            continue
        try:
            text = (REPO / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        for number, line in enumerate(text.split("\n"), 1):
            if OLD_NAME.search(line):
                found.append(f"{rel}:{number}: {line.strip()[:120]}")
    assert not found, "The product's earlier name is still in the tree:\n" + "\n".join(found)


def test_the_old_name_pattern_catches_the_shapes_it_is_for():
    for sample in (_OLD, _OLD.upper(), " ".join(_OLD), ".".join(_OLD), _OLD[::-1]):
        assert OLD_NAME.search(sample), sample
    for sample in ("a man in a hat", "mean tale", "manager", "mantra"):
        assert not OLD_NAME.search(sample), sample


def test_the_env_example_banner_is_the_readme_banner():
    """The banner drawn at the top of `.env.example` is README.md's, line for line (as a
    comment), so the two cannot drift apart or keep an earlier drawing."""
    readme = (REPO / "README.md").read_text(encoding="utf-8").split("\n")
    # The banner is the fenced block that holds the tagline, wherever it sits in the README.
    tagline = next(i for i, line in enumerate(readme) if "One AI layer." in line)
    start = max(i for i in range(tagline) if readme[i] == "```") + 1
    banner = readme[start : readme.index("```", start)]
    env = (REPO / ".env.example").read_text(encoding="utf-8").split("\n")
    assert [line.rstrip() for line in env[: len(banner)]] == [
        ("#" + line).rstrip() for line in banner
    ]
