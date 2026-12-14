"use client";

import type { EnvironmentSessionDetail } from "@collhive/types";
import Link from "next/link";
import { Pill } from "@/app/admin/_components/Pill";
import { relativeTime } from "@/app/admin/_lib/relativeTime";
import {
  END_REASON_TITLE,
  endedReasonLabel,
  limitLabel,
  OLDER_VERSION_MESSAGE,
  ownerLabel,
  sandboxEnd,
  timeLabel,
  untilLabel,
} from "@/lib/runningSandboxes";
import { SandboxFallbackNote as FallbackNote } from "./SandboxFallbackNote";
import { SandboxOverviewRow as Row } from "./SandboxOverviewRow";
import { SandboxSection } from "./SandboxSection";

const muted = { color: "var(--color-text-muted)" } as const;

/**
 * The sandbox View page's Overview: the environment and its
 * version, internet on or off and the two limits (the environment's current
 * settings unless the runner reports the running sandbox's own, each field
 * labelled when it is the fallback), when it started, was last used and ends (the same wording as the
 * list), whose it is, what uses it (the kind only, never the content) and its
 * status; once ended, when and why.
 */
export function SandboxOverview({ detail }: { detail: EnvironmentSessionDetail }) {
  const ended = detail.status === "ended";
  // A running sandbox's own limits and network, when the runner said them;
  // else (ended, starting, runner unreachable) the environment's current
  // settings, and each of those fields says so.
  const own = ended ? null : (detail.live?.settings ?? null);
  const end =
    detail.idle_expires_at && detail.lifetime_expires_at
      ? sandboxEnd({
          idle_expires_at: detail.idle_expires_at,
          lifetime_expires_at: detail.lifetime_expires_at,
        })
      : null;
  return (
    <SandboxSection title="Overview" testId="sandbox-overview">
      <dl className="grid grid-cols-1 gap-x-8 sm:grid-cols-2 lg:grid-cols-3">
        <Row label="Environment">
          <Link
            href={`/admin/tools/environments/${detail.environment.id}`}
            className="hover:underline"
            style={{ color: "var(--color-accent-text)" }}
          >
            {detail.environment.display_name}
          </Link>
        </Row>
        <Row label="Version">
          <span className="flex flex-wrap items-center gap-2">
            <span className="font-mono text-xs" title={detail.definition_hash}>
              {detail.definition_hash.slice(0, 12)}
            </span>
            {detail.on_older_version && <Pill variant="warn">{OLDER_VERSION_MESSAGE}</Pill>}
          </span>
        </Row>
        <Row label="Internet access">
          {own ? (own.internet_access ? "On" : "Off") : detail.internet_access ? "On" : "Off"}
          {!own && <FallbackNote />}
        </Row>
        <Row label="Idle limit">
          {limitLabel(own ? own.idle_timeout_seconds : detail.idle_timeout_seconds)}
          {!own && <FallbackNote />}
        </Row>
        <Row label="Lifetime limit">
          {limitLabel(own ? own.max_lifetime_seconds : detail.max_lifetime_seconds)}
          {!own && <FallbackNote />}
        </Row>
        <Row label="Status">
          <Pill
            variant={
              detail.status === "running"
                ? "success"
                : detail.status === "starting"
                  ? "accent-outline"
                  : "muted"
            }
          >
            {detail.status === "running"
              ? "Running"
              : detail.status === "starting"
                ? "Starting"
                : "Ended"}
          </Pill>
        </Row>
        <Row label="Started">
          <span title={timeLabel(detail.started_at)}>{relativeTime(detail.started_at)}</span>
        </Row>
        <Row label="Last used">
          <span title={timeLabel(detail.last_used_at)}>{relativeTime(detail.last_used_at)}</span>
        </Row>
        {ended ? (
          <Row label="Ended">
            {detail.ended_at ? (
              <span title={timeLabel(detail.ended_at)}>{relativeTime(detail.ended_at)}</span>
            ) : (
              "Unknown"
            )}
            <span className="ml-2 text-xs" style={muted}>
              {endedReasonLabel(detail.ended_reason)}
            </span>
          </Row>
        ) : (
          <Row label="Ends">
            {end ? (
              <span title={END_REASON_TITLE[end.because]}>{untilLabel(end.at)}</span>
            ) : (
              "Unknown"
            )}
          </Row>
        )}
        <Row label="User">
          <span className="flex flex-col">
            <span>{detail.user.display_name}</span>
            <span className="text-xs" style={muted}>
              {detail.user.email}
            </span>
          </span>
        </Row>
        <Row label="Used by">{ownerLabel(detail.owner_kind)}</Row>
      </dl>
    </SandboxSection>
  );
}
