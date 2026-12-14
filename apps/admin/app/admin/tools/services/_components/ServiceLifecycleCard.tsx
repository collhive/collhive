"use client";

import type { ServiceResponse } from "@collhive/types";
import { Card } from "@/app/admin/_components/Card";
import { Input } from "@/app/admin/_components/Input";
import { SegmentedControl } from "@/app/admin/_components/SegmentedControl";
import {
  LIFECYCLE_OPTIONS,
  maxCallsForMemory,
  SERVICE_CALL_MEMORY_FLOOR_MIB,
  SERVICE_MAX_WARM_SESSIONS_MAX,
  SERVICE_MAX_WARM_SESSIONS_MIN,
  SERVICE_SESSION_IDLE_MAX_SECONDS,
  SERVICE_SESSION_IDLE_MIN_SECONDS,
  SERVICE_SESSION_MAX_LIFETIME_MAX_SECONDS,
  SERVICE_SESSION_MAX_LIFETIME_MIN_SECONDS,
  type ServiceErrors,
  type ServiceLifecycle,
  type ServiceSettingsDraft,
} from "@/lib/services";

const MUTED = { color: "var(--color-text-muted)" } as const;

const LIFECYCLE_TEXT: Record<ServiceLifecycle, string> = {
  per_call:
    "Every call starts the server and ends it afterwards. Nothing is remembered between calls.",
  per_user:
    "Each employee's calls reuse one running server, so only their first call pays the start-up (one to two seconds). The server may remember things between one employee's calls, never between employees.",
};

/**
 * The Settings tab's "Process lifecycle" card: whether a call starts a
 * fresh process or reuses one kept open per employee. A service whose runtime cannot keep a
 * process (`lifecycle_options` has one entry: a code service) shows the fixed choice and why;
 * an existing MCP server offers both and the three limits of a kept process. None of it is
 * part of a version: a save applies from the next call and ends the kept processes.
 */
export function ServiceLifecycleCard({
  service,
  draft,
  errors,
  onChange,
}: {
  service: ServiceResponse;
  draft: ServiceSettingsDraft;
  errors: ServiceErrors;
  onChange: (patch: Partial<ServiceSettingsDraft>) => void;
}) {
  const options = service.lifecycle_options ?? ["per_call"];
  const offered = LIFECYCLE_OPTIONS.filter((o) => options.includes(o.value));
  const typedMemory = Number.parseInt(draft.memory, 10);
  const allowed = Number.isFinite(typedMemory)
    ? maxCallsForMemory(typedMemory)
    : (service.max_warm_sessions_allowed ?? SERVICE_MAX_WARM_SESSIONS_MAX);

  if (offered.length < 2) {
    return (
      <Card header={{ title: "Process lifecycle" }}>
        <div className="flex flex-col gap-1" data-testid="service-lifecycle-fixed">
          <p className="text-sm" style={{ color: "var(--color-text-primary)" }}>
            Fresh process per call
          </p>
          <p className="text-xs" style={MUTED}>
            A code service starts a fresh process for every call. Only an existing MCP server
            (stdio) can keep a process per employee.
          </p>
        </div>
      </Card>
    );
  }

  return (
    <Card header={{ title: "Process lifecycle" }}>
      <div className="flex flex-col gap-4">
        <div className="flex flex-col gap-2">
          <SegmentedControl
            aria-label="Process lifecycle"
            aria-describedby="service-lifecycle-help"
            options={offered}
            value={draft.lifecycle}
            onChange={(lifecycle) => onChange({ lifecycle })}
          />
          <p id="service-lifecycle-help" className="text-xs" style={MUTED}>
            {LIFECYCLE_TEXT[draft.lifecycle]}
          </p>
        </div>
        <div className="grid gap-4 md:grid-cols-2">
          <Input
            id="service-session-idle"
            label="Kept process idle time (seconds)"
            inputMode="numeric"
            value={draft.sessionIdle}
            helper={`${SERVICE_SESSION_IDLE_MIN_SECONDS} to ${SERVICE_SESSION_IDLE_MAX_SECONDS}. A kept process ends when its employee has not called it for this long.`}
            error={errors.session_idle_seconds}
            onChange={(e) => onChange({ sessionIdle: e.target.value })}
          />
          <Input
            id="service-session-lifetime"
            label="Kept process lifetime (seconds)"
            inputMode="numeric"
            value={draft.sessionLifetime}
            helper={`${SERVICE_SESSION_MAX_LIFETIME_MIN_SECONDS} to ${SERVICE_SESSION_MAX_LIFETIME_MAX_SECONDS}. A kept process ends this long after it started, used or not.`}
            error={errors.session_max_lifetime_seconds}
            onChange={(e) => onChange({ sessionLifetime: e.target.value })}
          />
          <Input
            id="service-max-warm"
            label="Kept processes"
            inputMode="numeric"
            value={draft.maxWarm}
            helper={`${SERVICE_MAX_WARM_SESSIONS_MIN} to ${allowed} with this memory (each needs at least ${SERVICE_CALL_MEMORY_FLOOR_MIB} MiB). When the container is full, the process unused longest is ended to make room; one that is running a call never is.`}
            error={errors.max_warm_sessions}
            onChange={(e) => onChange({ maxWarm: e.target.value })}
          />
        </div>
        <p className="text-xs" style={MUTED}>
          {draft.lifecycle === "per_user"
            ? "A save here ends the kept processes; each employee's next call starts a new one."
            : "These limits apply when processes are kept per employee."}
        </p>
      </div>
    </Card>
  );
}
