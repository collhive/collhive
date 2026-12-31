#!/usr/bin/env node

/**
 * check-no-timing-asserts.mjs
 *
 * scripts/test-collhive-sh.sh must not expect an exact elapsed time in an assertion: "(3 s)",
 * "3 seconds", "after 3 s". The seconds a step takes depend on the machine's speed, so such a
 * check passes locally and fails on a slower runner. Assert the shape of the line instead
 * (a regex with [0-9]+), or drive a fake clock.
 *
 * A line whose expected time does not come from the wall clock carries the marker
 * `# timing-ok: <why>` on the same line or the line above.
 */

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const FILES = ["scripts/test-collhive-sh.sh"];
// An assertion (an assert_* call, or a check that ends in `|| fail`) ...
const ASSERTION = /^\s*(assert_\w+|.*\|\|\s*fail\b)/;
// ... that names an exact number of seconds.
const EXACT_TIME = /\(\d+(\.\d+)? ?s\)|\b\d+(\.\d+)? (seconds?|secs?)\b|\bafter \d+ ?s\b/;
const MARKER = /#\s*timing-ok:\s*\S/;

let bad = 0;
for (const file of FILES) {
  const lines = readFileSync(join(root, file), "utf8").split("\n");
  lines.forEach((line, i) => {
    if (!ASSERTION.test(line) || !EXACT_TIME.test(line)) return;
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
