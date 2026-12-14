"use client";

import type { AccessSourceOut } from "@collhive/types";
import Link from "next/link";
import { Fragment } from "react";
import { groupSourcesOf } from "../_lib/accessSources";

/** The Groups page has no per-group deep link, so every group name goes to the page. */
const GROUPS_HREF = "/admin/groups";

/**
 * Where one part of a user's access comes from, as a phrase: "direct", "via the Finance group",
 * "via the Finance group and the Support group", "direct, via the Finance group".
 * `through` swaps the word for the "Still on through the Finance group" note; it lists groups only.
 * Group names link to the Groups page.
 */
export function AccessSources({
  sources,
  word = "via",
}: {
  sources: readonly AccessSourceOut[];
  word?: "via" | "through";
}) {
  const groups = groupSourcesOf(sources);
  const direct = word === "via" && sources.some((s) => s.kind === "direct");
  return (
    <span data-testid="access-sources">
      {direct && <span>direct</span>}
      {direct && groups.length > 0 && ", "}
      {groups.length > 0 && (
        <>
          {word}{" "}
          {groups.map((g, i) => (
            <Fragment key={g.group_id ?? g.group_name ?? i}>
              {i > 0 && " and "}the{" "}
              <Link
                href={GROUPS_HREF}
                className="underline"
                style={{ color: "var(--color-text-primary)" }}
              >
                {g.group_name ?? "unnamed"}
              </Link>{" "}
              group
            </Fragment>
          ))}
        </>
      )}
    </span>
  );
}
