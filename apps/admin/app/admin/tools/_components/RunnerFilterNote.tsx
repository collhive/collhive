"use client";

import Link from "next/link";

/**
 * The line above a list opened from System -> Sandbox runners' "In use" links: `?runner=<id>` shows only the records on that runner, and this says so with a way back.
 */
export function RunnerFilterNote({
  kind,
  runnerName,
  allHref,
}: {
  kind: "environments" | "services";
  runnerName: string;
  allHref: string;
}) {
  return (
    <p
      className="text-[13px]"
      data-testid="runner-filter-note"
      style={{ color: "var(--color-text-secondary)" }}
    >
      Showing only the {kind} on {runnerName}.{" "}
      <Link href={allHref} className="underline">
        Show all
      </Link>
    </p>
  );
}
