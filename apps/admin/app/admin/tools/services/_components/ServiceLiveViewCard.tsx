"use client";

import type { ServiceResponse } from "@collhive/types";
import { Card } from "@/app/admin/_components/Card";
import { Input } from "@/app/admin/_components/Input";
import { CheckboxField } from "@/app/admin/tools/environments/_components/CheckboxField";
import {
  type ServiceErrors,
  type ServiceSettingsDraft,
  STREAM_MAX_FPS_MAX,
  STREAM_MAX_FPS_MIN,
  STREAM_MAX_FRAME_BYTES_MAX,
  STREAM_MAX_FRAME_BYTES_MIN,
} from "@/lib/services";
import { ServiceLiveViewToolRow } from "./ServiceLiveViewToolRow";

const MUTED = { color: "var(--color-text-muted)" } as const;

/**
 * The Settings tab's "Live view" card of a service whose code the admin wrote: which tools show
 * the employee a live view while they run (a switch per tool, saved at once), the limits
 * (pictures per second, the size of one picture; saved with the tab) and, for a service that
 * keeps daemons, the statement that none of them feeds the view. A tool cannot be switched on
 * for a service with daemons until that statement is saved. Not part of a version, apart from
 * the tool names a definition lists; the model is not told about the view.
 */
export function ServiceLiveViewCard({
  service,
  draft,
  errors,
  onChange,
  onToolChanged,
}: {
  service: ServiceResponse;
  draft: ServiceSettingsDraft;
  errors: ServiceErrors;
  onChange: (patch: Partial<ServiceSettingsDraft>) => void;
  onToolChanged: () => void;
}) {
  // The server says whether the draft or the published version has daemons: the statement is
  // shown exactly when it may refuse.
  const hasDaemons = service.stream_needs_daemon_statement === true;
  const blocked = hasDaemons && service.stream_daemon_safe !== true;
  return (
    <Card header={{ title: "Live view" }}>
      <div className="flex flex-col gap-4" data-testid="service-live-view">
        <p className="text-xs" style={MUTED}>
          A tool with a live view shows the employee a stream of pictures and status lines while it
          runs. The last picture stays with the answer. The model is not told about it. Off by
          default, per tool.
        </p>
        {service.tools.length === 0 ? (
          <p className="text-xs" style={MUTED} data-testid="service-live-view-empty">
            No tools yet: they are read from the code when a version is built.
          </p>
        ) : (
          <ul
            aria-label="Live view per tool"
            className="flex flex-col"
            style={{ border: "1px solid var(--color-border-dark)", borderBottom: "none" }}
          >
            {service.tools.map((tool) => (
              <ServiceLiveViewToolRow
                key={`${tool.name}:${tool.streams ?? false}`}
                serviceId={service.id}
                tool={tool}
                blockedByDaemons={blocked}
                onChanged={onToolChanged}
              />
            ))}
          </ul>
        )}
        {hasDaemons && (
          <CheckboxField
            id="service-stream-daemon-safe"
            label="No daemon of this service produces or is shown in what is streamed"
            checked={draft.streamDaemonSafe}
            onChange={(streamDaemonSafe) => onChange({ streamDaemonSafe })}
            helper={
              blocked
                ? "This service keeps daemons, shared by every employee's calls. Confirm this and save the settings before you switch a tool on."
                : "This service keeps daemons, shared by every employee's calls."
            }
            error={errors.stream_daemon_safe}
          />
        )}
        <div className="grid gap-4 md:grid-cols-2">
          <Input
            id="service-stream-max-fps"
            label="Pictures per second"
            inputMode="numeric"
            value={draft.streamMaxFps}
            helper={`${STREAM_MAX_FPS_MIN} to ${STREAM_MAX_FPS_MAX}. Faster pictures are dropped.`}
            error={errors.stream_max_fps}
            onChange={(e) => onChange({ streamMaxFps: e.target.value })}
          />
          <Input
            id="service-stream-max-frame-bytes"
            label="Largest picture (bytes)"
            inputMode="numeric"
            value={draft.streamMaxFrameBytes}
            helper={`${STREAM_MAX_FRAME_BYTES_MIN} to ${STREAM_MAX_FRAME_BYTES_MAX}. A larger picture is dropped.`}
            error={errors.stream_max_frame_bytes}
            onChange={(e) => onChange({ streamMaxFrameBytes: e.target.value })}
          />
        </div>
      </div>
    </Card>
  );
}
