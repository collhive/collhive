"use client";

import type { VersionInfo } from "@collhive/types";
import { useEffect, useState } from "react";
import { useClient } from "@/lib/client";
import { Pill } from "./Pill";

/** "2 Nov 2026" in the viewer's local time zone. */
function localDate(d: Date): string {
  return d.toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });
}

/** "2026-11-02 12:00 UTC", for the hover text. */
function utcTime(d: Date): string {
  return `${d.toISOString().slice(0, 16).replace("T", " ")} UTC`;
}

/**
 * The muted "which build is this?" line under the platform status pill
 * (first slice). Read once when it mounts; renders nothing while
 * loading and nothing if the call fails - the version is a label, not a status.
 */
export function RunningVersion() {
  const client = useClient();
  const [info, setInfo] = useState<VersionInfo | null>(null);

  useEffect(() => {
    let cancelled = false;
    client.admin
      .getCollHiveVersion()
      .then((v) => {
        if (!cancelled) setInfo(v);
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [client]);

  if (!info) return null;

  const builtAt = info.built_at ? new Date(info.built_at) : null;
  const env = info.environment.toLowerCase();
  const showEnv = env !== "production" && env !== "prod";

  return (
    <p
      className="flex flex-wrap items-center gap-x-1.5 text-xs text-[var(--color-text-muted)]"
      data-testid="overview-version"
    >
      <span>{info.version ? `CollHive ${info.version}` : "CollHive · unreleased build"}</span>
      {info.commit && (
        <span>
          · commit{" "}
          <span className="font-mono" title={info.commit}>
            {info.commit.slice(0, 12)}
          </span>
        </span>
      )}
      {builtAt && (
        <span>
          · built <span title={utcTime(builtAt)}>{localDate(builtAt)}</span>
        </span>
      )}
      {showEnv && <Pill variant="muted">{info.environment}</Pill>}
    </p>
  );
}
