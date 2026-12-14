"use client";

import { Download, X } from "lucide-react";
import { formatBytes } from "@/lib/runningSandboxes";

const wash = "color-mix(in srgb, var(--color-text-primary) 6%, transparent)";

interface Props {
  name: string;
  size: number;
  /** A file the admin is still attaching, one that failed, or one past its retention. */
  state?: "uploading" | "error" | "expired";
  detail?: string;
  /** Present: the name downloads the file. Never offered for an expired or failed file. */
  onDownload?: () => void;
  /** Present: a take-back control (the composer). */
  onRemove?: () => void;
}

/** A file of the Admin Assistant's conversation: name, size, and what can be done with it. */
export function FileChip({ name, size, state, detail, onDownload, onRemove }: Props) {
  const canDownload = onDownload !== undefined && state === undefined;
  return (
    <span
      className="inline-flex max-w-full items-center gap-1.5 rounded-none px-2 py-1 text-xs"
      style={{ background: wash, color: "var(--color-text-primary)" }}
    >
      {canDownload ? (
        <button
          type="button"
          onClick={onDownload}
          aria-label={`Download ${name}`}
          className="inline-flex min-w-0 items-center gap-1.5"
          style={{ color: "var(--color-accent-text)" }}
        >
          <Download size={12} aria-hidden="true" />
          <span className="truncate">{name}</span>
        </button>
      ) : (
        <span className="truncate">{name}</span>
      )}
      <span style={{ color: "var(--color-text-muted)" }}>{formatBytes(size)}</span>
      {state === "uploading" && (
        <span style={{ color: "var(--color-text-muted)" }}>Uploading…</span>
      )}
      {state === "expired" && <span style={{ color: "var(--color-text-muted)" }}>Expired</span>}
      {state === "error" && (
        <span role="alert" style={{ color: "var(--color-error)" }}>
          {detail ?? "Failed"}
        </span>
      )}
      {onRemove && (
        <button
          type="button"
          onClick={onRemove}
          aria-label={`Remove ${name}`}
          style={{ color: "var(--color-text-muted)" }}
        >
          <X size={12} aria-hidden="true" />
        </button>
      )}
    </span>
  );
}
