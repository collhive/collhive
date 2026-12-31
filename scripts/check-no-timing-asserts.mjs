#!/usr/bin/env node

/**
 * check-no-timing-asserts.mjs
 *
 * scripts/test-collhive-sh.sh must not expect an exact elapsed time in an assertion: "(3 s)",
 * "3 seconds", "after 3 s", "took 3s", "[3s/60s]". The seconds a step takes depend on the
 * machine's speed, so such a check passes locally and fails on a slower runner. Assert the
 * shape of the line instead (a regex with [0-9]+), or drive a fake clock.
 *
 * What is looked at: the quoted needles of an assert_* call (everything but the last quoted
 * argument, which is the failure message) and the test of a `... || fail` check (what comes
 * before `|| fail`). Inputs such as PROGRESS_INTERVAL_SECONDS=1 and descriptions are not.
 *
 * A line whose expected time does not come from the wall clock carries the marker
 * `# timing-ok: <why>` on the same line or the line above.
 *
 * The checker tests itself first (SELF_TEST below): a line it must flag and a line it must not.
 */

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const FILES = ["scripts/test-collhive-sh.sh"];
const MARKER = /#\s*timing-ok:\s*\S/;
const QUOTED = /\$?'[^']*'|"(?:[^"\\]|\\.)*"/g;
// An exact number of seconds, in the forms the suite has used or could use.
const EXACT_TIME = [
  /\(\d+(\.\d+)? ?s\)/, // (3 s)
  /\b\d+(\.\d+)? ?(seconds?|secs?)\b/, // 3 seconds
  /\bafter \d+ ?s\b/, // after 3 s
  /(?<![\w.$/-])\d+(\.\d+)? ?s\b/, // 3 s, 3s, took 3s
  /\[\d+s\//, // [3s/60s]
];

export function expectedTimeIn(line) {
  const failAt = line.search(/\|\|\s*fail\b/);
  let scanned;
  if (/^\s*assert_\w+/.test(line)) {
    const quoted = line.match(QUOTED) ?? [];
    scanned = quoted.slice(0, -1).join(" "); // the last one is the failure message
  } else if (failAt >= 0) {
    scanned = line.slice(0, failAt);
  } else {
    return false;
  }
  return EXACT_TIME.some((re) => re.test(scanned));
}

const MUST_FLAG = [
  'assert_contains "$OUT" "  [ok] Pulled the new images (3 s)" "the finished line"',
  'assert_contains "$OUT" "waited 3 seconds" "waits"',
  'assert_contains "$OUT" "after 3 s" "waits"',
  'assert_eq "$TOOK" "3 s" "the time"',
  'assert_contains "$OUT" "took 3s" "the time"',
  'assert_contains "$OUT" "[3s/60s] backend health: ok" "the poll"',
  'assert_contains "$OUT" $\'\\033[K  ... Pulling (0 s)\' "painted"',
  'grep -q "(3 s)" <<<"$OUT" || fail "no time"',
];
const MUST_PASS = [
  'run_plain "$dir" PROGRESS_INTERVAL_SECONDS=1 LC_ALL=C',
  'assert_contains "$OUT" "PROGRESS_INTERVAL_SECONDS must be a positive integer" "named"',
  'assert_contains "$OUT" "number of seconds (got 0)" "the message"',
  'assert_contains "$OUT" "  [ok] Pulled the new images (" "the prefix"',
  'assert_eq "$CODE" "0" "finishes within 60s"',
  'grep -qE \'^  \\[ok\\] Pulled \\([0-9]+ s\\)$\' <<<"$OUT" || fail "the time (3 s) is wrong"',
  'assert_contains "$OUT" "owned by 10001:10001" "the owner"',
  "printf '3\\n' > \"$DOCKER_STUB_DIR/pull-sleep\"",
];

function selfTest() {
  let ok = true;
  for (const l of MUST_FLAG) {
    if (!expectedTimeIn(l)) {
      console.error(`self-test: should flag, did not: ${l}`);
      ok = false;
    }
  }
  for (const l of MUST_PASS) {
    if (expectedTimeIn(l)) {
      console.error(`self-test: should not flag, did: ${l}`);
      ok = false;
    }
  }
  return ok;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  if (!selfTest()) process.exit(1);
  const root = join(dirname(fileURLToPath(import.meta.url)), "..");
  let bad = 0;
  for (const file of FILES) {
    const lines = readFileSync(join(root, file), "utf8").split("\n");
    lines.forEach((line, i) => {
      if (!expectedTimeIn(line)) return;
      if (MARKER.test(line) || (i > 0 && MARKER.test(lines[i - 1]))) return;
      bad += 1;
      console.error(`${file}:${i + 1}: asserts an exact elapsed time: ${line.trim()}`);
    });
  }
  if (bad > 0) {
    console.error(
      `\n${bad} assertion(s) expect an exact elapsed time, which depends on the machine's speed.\n` +
        "Assert the shape (a [0-9]+ regex) or drive a fake clock; if the time is not measured, add\n" +
        "`# timing-ok: <why>` on that line or the one above (scripts/check-no-timing-asserts.mjs)."
    );
    process.exit(1);
  }
  console.log("check-no-timing-asserts: ok");
}
