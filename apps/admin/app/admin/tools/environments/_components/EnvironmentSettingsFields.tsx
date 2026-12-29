"use client";

import { Input } from "@/app/admin/_components/Input";
import { Toggle } from "@/app/admin/system/_components/Toggle";
import {
  draftTakesSecrets,
  ENVIRONMENT_HELPER_MAX_BYTES_MAX,
  ENVIRONMENT_HELPER_MAX_BYTES_MIN,
  ENVIRONMENT_HELPER_MAX_COUNT_MAX,
  ENVIRONMENT_HELPER_MAX_COUNT_MIN,
  ENVIRONMENT_IDLE_TIMEOUT_MAX_SECONDS,
  ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS,
  ENVIRONMENT_MAX_INSTANCES_MAX,
  ENVIRONMENT_MAX_INSTANCES_MIN,
  ENVIRONMENT_MAX_LIFETIME_MAX_SECONDS,
  ENVIRONMENT_MAX_LIFETIME_MIN_SECONDS,
  ENVIRONMENT_STREAM_MAX_FPS_MAX,
  ENVIRONMENT_STREAM_MAX_FPS_MIN,
  ENVIRONMENT_STREAM_MAX_FRAME_BYTES_MAX,
  ENVIRONMENT_STREAM_MAX_FRAME_BYTES_MIN,
  type EnvironmentDraft,
  type EnvironmentErrors,
  WORKSPACE_TAKES_SECRETS_NOTICE,
} from "@/lib/executionEnvironments";

type SettingsPatch = Partial<
  Pick<
    EnvironmentDraft,
    | "idleTimeout"
    | "maxLifetime"
    | "maxInstances"
    | "helperMaxCount"
    | "helperMaxBytes"
    | "streamMaxFps"
    | "streamMaxFrameBytes"
    | "execToolEnabled"
    | "internetAccess"
  >
>;

/** The note under "Internet access" (egress): what it allows. */
export const INTERNET_ACCESS_NOTE =
  "Through CollHive's egress proxy: public addresses on ports 80 and 443 only.";

/**
 * An environment's session settings: idle timeout, maximum lifetime (the
 * idle timeout may not exceed it), the instance ceiling, the helper library's
 * two limits, the built-in `exec` tool and "Internet access" (through CollHive's egress proxy only).
 */
export function EnvironmentSettingsFields({
  draft,
  onChange,
  errors,
}: {
  draft: EnvironmentDraft;
  onChange: (patch: SettingsPatch) => void;
  errors: EnvironmentErrors;
}) {
  const takesSecrets = draftTakesSecrets(draft);
  return (
    <div className="flex flex-col gap-4">
      <div
        className="grid gap-4"
        style={{ gridTemplateColumns: "repeat(auto-fit, minmax(200px, 1fr))" }}
      >
        <Input
          id="environment-idle-timeout"
          label="Idle timeout (seconds)"
          type="number"
          min={ENVIRONMENT_IDLE_TIMEOUT_MIN_SECONDS}
          max={ENVIRONMENT_IDLE_TIMEOUT_MAX_SECONDS}
          value={draft.idleTimeout}
          helper="A session unused this long is ended. At most the maximum lifetime."
          error={errors.idle_timeout_seconds}
          onChange={(e) => onChange({ idleTimeout: e.target.value })}
        />
        <Input
          id="environment-max-lifetime"
          label="Maximum lifetime (seconds)"
          type="number"
          min={ENVIRONMENT_MAX_LIFETIME_MIN_SECONDS}
          max={ENVIRONMENT_MAX_LIFETIME_MAX_SECONDS}
          value={draft.maxLifetime}
          helper="A session ends this long after it starts, used or not."
          error={errors.max_lifetime_seconds}
          onChange={(e) => onChange({ maxLifetime: e.target.value })}
        />
        <Input
          id="environment-max-instances"
          label="Maximum instances"
          type="number"
          min={ENVIRONMENT_MAX_INSTANCES_MIN}
          max={ENVIRONMENT_MAX_INSTANCES_MAX}
          value={draft.maxInstances}
          helper="How many sessions of this environment may run at once."
          error={errors.max_instances}
          onChange={(e) => onChange({ maxInstances: e.target.value })}
        />
      </div>
      <div
        className="grid gap-4"
        style={{ gridTemplateColumns: "repeat(auto-fit, minmax(200px, 1fr))" }}
      >
        <Input
          id="environment-helper-max-count"
          label="Helpers per user"
          type="number"
          min={ENVIRONMENT_HELPER_MAX_COUNT_MIN}
          max={ENVIRONMENT_HELPER_MAX_COUNT_MAX}
          value={draft.helperMaxCount}
          helper="Scripts the model may keep for each user, per persona, in this environment. When full, saving a new one is refused until it replaces or deletes one. Lowering this never deletes: existing helpers are kept, and new saves are refused until the user is under the count."
          error={errors.helper_max_count}
          onChange={(e) => onChange({ helperMaxCount: e.target.value })}
        />
        <Input
          id="environment-helper-max-bytes"
          label="Helper size (bytes)"
          type="number"
          min={ENVIRONMENT_HELPER_MAX_BYTES_MIN}
          max={ENVIRONMENT_HELPER_MAX_BYTES_MAX}
          value={draft.helperMaxBytes}
          helper="The largest one saved helper script may be. Lowering this keeps existing helpers; replacing one that is over the new size fails until it fits."
          error={errors.helper_max_bytes}
          onChange={(e) => onChange({ helperMaxBytes: e.target.value })}
        />
      </div>
      <div
        className="grid gap-4"
        style={{ gridTemplateColumns: "repeat(auto-fit, minmax(200px, 1fr))" }}
      >
        <Input
          id="environment-stream-max-fps"
          label="Live view: pictures per second"
          type="number"
          min={ENVIRONMENT_STREAM_MAX_FPS_MIN}
          max={ENVIRONMENT_STREAM_MAX_FPS_MAX}
          value={draft.streamMaxFps}
          helper="For the tools with a live view. Faster pictures are dropped."
          error={errors.stream_max_fps}
          onChange={(e) => onChange({ streamMaxFps: e.target.value })}
        />
        <Input
          id="environment-stream-max-frame-bytes"
          label="Live view: largest picture (bytes)"
          type="number"
          min={ENVIRONMENT_STREAM_MAX_FRAME_BYTES_MIN}
          max={ENVIRONMENT_STREAM_MAX_FRAME_BYTES_MAX}
          value={draft.streamMaxFrameBytes}
          helper="A larger picture is dropped."
          error={errors.stream_max_frame_bytes}
          onChange={(e) => onChange({ streamMaxFrameBytes: e.target.value })}
        />
      </div>
      <div className="flex flex-col gap-1">
        <Toggle
          id="environment-exec-tool"
          label="Exec tool"
          checked={draft.execToolEnabled && !takesSecrets}
          disabled={takesSecrets}
          describedBy={takesSecrets ? "environment-secrets-note" : undefined}
          onChange={(v) => onChange({ execToolEnabled: v })}
        />
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          Adds the built-in exec tool, which lets the model run any command inside the sandbox.
        </p>
        {takesSecrets ? (
          <p
            id="environment-secrets-note"
            data-testid="environment-secrets-note"
            className="text-xs"
            style={{ color: "var(--color-text-muted)" }}
          >
            {WORKSPACE_TAKES_SECRETS_NOTICE}
          </p>
        ) : null}
      </div>
      <div className="flex flex-col gap-1">
        <Toggle
          id="environment-internet-access"
          label="Internet access"
          checked={draft.internetAccess}
          onChange={(v) => onChange({ internetAccess: v })}
        />
        <p
          className="text-xs"
          data-testid="environment-internet-note"
          style={{ color: "var(--color-text-muted)" }}
        >
          {INTERNET_ACCESS_NOTE}
        </p>
      </div>
    </div>
  );
}
