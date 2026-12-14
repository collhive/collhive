"use client";

import type { InstalledPackagesResponse } from "@collhive/types";
import { SubHeading } from "./SubHeading";

/**
 * The package versions the last succeeded build installed: the
 * packages asked for and what they pulled in, pip then npm, each as
 * `name version`. Renders nothing before such a build, or when it installed
 * nothing.
 */
export function EnvironmentInstalledPackages({
  installed,
}: {
  installed: InstalledPackagesResponse | null | undefined;
}) {
  const pip = installed?.pip ?? [];
  const npm = installed?.npm ?? [];
  if (pip.length === 0 && npm.length === 0) return null;
  const groups = [
    { key: "pip", title: "Python packages", rows: pip },
    { key: "npm", title: "npm packages", rows: npm },
  ].filter((g) => g.rows.length > 0);
  return (
    <section className="flex flex-col gap-2" data-testid="environment-installed-packages">
      <SubHeading>Installed packages</SubHeading>
      {groups.map((g) => (
        <div
          key={g.key}
          className="flex flex-col gap-1"
          data-testid={`environment-installed-${g.key}`}
        >
          <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            {g.title} ({g.rows.length})
          </span>
          <ul
            className="grid gap-x-4 gap-y-0.5 font-mono text-xs"
            style={{
              gridTemplateColumns: "repeat(auto-fill, minmax(200px, 1fr))",
              color: "var(--color-text-secondary)",
            }}
          >
            {g.rows.map((p) => (
              <li key={p.name} className="break-all">
                {p.name} {p.version}
              </li>
            ))}
          </ul>
        </div>
      ))}
    </section>
  );
}
