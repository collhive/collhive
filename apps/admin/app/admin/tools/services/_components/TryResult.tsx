"use client";

import type { ServiceTryResponse } from "@collhive/types";
import { formatBytes } from "@/lib/runningSandboxes";
import { outcomeText, prettyJson } from "@/lib/services";
import { TryFilesSent } from "./TryFilesSent";
import { TryResultBlock } from "./TryResultBlock";

/** A file sent with the run, as the Input block names it (never its bytes). */
export interface SentFileInfo {
  token: string;
  name: string;
  size: number;
}

const BLOCK_STYLE = {
  border: "1px solid var(--color-border-dark)",
  background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
} as const;

/**
 * What a Try it run came to, in order: the Input that was sent, the Output
 * (the result, or the error in an alert with the outcome in plain words),
 * the files the tool sent (a download each, from the response itself), the Logs the run wrote with context.log, the crash with its traceback, the
 * last of stderr, and how long it took and on which version. Nothing here is
 * stored: it exists only on this screen.
 */
export function TryResult({
  response,
  sentArguments,
  sentFiles = [],
}: {
  response: ServiceTryResponse;
  sentArguments: Record<string, unknown>;
  sentFiles?: SentFileInfo[];
}) {
  const logs = response.logs ?? [];
  const dropped = response.logs_dropped ?? 0;
  const mono = "whitespace-pre-wrap break-words p-3 font-mono text-[11px] leading-relaxed";
  return (
    <div className="flex flex-col gap-4" data-testid="try-result" data-outcome={response.outcome}>
      <TryResultBlock title="Input" testId="try-input">
        <pre className={mono} style={{ ...BLOCK_STYLE, color: "var(--color-text-secondary)" }}>
          {prettyJson(sentArguments)}
        </pre>
        {sentFiles.length > 0 && (
          <ul aria-label="Files sent with this run" className="text-xs">
            {sentFiles.map((f) => (
              <li key={f.token} className="font-mono" style={{ color: "var(--color-text-muted)" }}>
                {f.token} - {f.name} ({formatBytes(f.size)})
              </li>
            ))}
          </ul>
        )}
      </TryResultBlock>

      <TryResultBlock title="Output" testId="try-output">
        {response.ok ? (
          <pre className={mono} style={{ ...BLOCK_STYLE, color: "var(--color-text-primary)" }}>
            {prettyJson(response.result)}
          </pre>
        ) : (
          <div
            role="alert"
            className="flex flex-col gap-1 p-3 text-xs"
            style={{
              border: "1px solid color-mix(in srgb, var(--color-error) 40%, transparent)",
              color: "var(--color-error)",
            }}
          >
            <span className="font-semibold">{outcomeText(response.outcome)}</span>
            {response.error && (
              <span className="whitespace-pre-wrap break-words font-mono">{response.error}</span>
            )}
          </div>
        )}
      </TryResultBlock>

      {response.ok && (response.files ?? []).length > 0 && (
        <TryResultBlock title="Files the tool sent" testId="try-files-sent">
          <TryFilesSent files={response.files ?? []} />
        </TryResultBlock>
      )}

      <TryResultBlock title="Logs" testId="try-logs">
        {logs.length === 0 ? (
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            No log lines.
          </p>
        ) : (
          <pre className={mono} style={{ ...BLOCK_STYLE, color: "var(--color-text-secondary)" }}>
            {logs.join("\n")}
          </pre>
        )}
        {dropped > 0 && (
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            {dropped} more {dropped === 1 ? "line was" : "lines were"} dropped.
          </p>
        )}
      </TryResultBlock>

      {response.crash && (
        <TryResultBlock title="Crash" testId="try-crash">
          <p className="text-xs" style={{ color: "var(--color-error)" }}>
            <span className="font-mono">{response.crash.type}</span>: {response.crash.message}
          </p>
          <details>
            <summary
              className="cursor-pointer text-xs"
              style={{ color: "var(--color-text-muted)" }}
            >
              Traceback
            </summary>
            <pre className={mono} style={{ ...BLOCK_STYLE, color: "var(--color-text-secondary)" }}>
              {response.crash.traceback}
            </pre>
          </details>
        </TryResultBlock>
      )}

      {response.stderr_tail && (
        <TryResultBlock title="Standard error" testId="try-stderr">
          <pre className={mono} style={{ ...BLOCK_STYLE, color: "var(--color-text-secondary)" }}>
            {response.stderr_tail}
          </pre>
        </TryResultBlock>
      )}

      <p className="text-xs" data-testid="try-footer" style={{ color: "var(--color-text-muted)" }}>
        {response.duration_ms} ms
        {response.revision_number != null && <> · Ran version {response.revision_number} as you</>}
      </p>
    </div>
  );
}
