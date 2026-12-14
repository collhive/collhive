"use client";

import { X } from "lucide-react";
import { formatBytes } from "@/lib/runningSandboxes";
import type { FileParameter } from "@/lib/services";

export const FILE_NOTE = "Sent to the tool for this run only. CollHive does not store it.";

/**
 * One file input per parameter of the chosen tool that takes a file (marked
 * `x-collhive-attachment`): the admin picks a file, the tab sends it with the run as
 * the argument's `<attachment:N>` token and the file. A chosen file shows its name
 * and size with a Remove button; a refusal (too large) shows under its input.
 */
export function TryFileInputs({
  parameters,
  chosen,
  errors,
  onChoose,
}: {
  parameters: FileParameter[];
  chosen: Record<string, File>;
  errors: Record<string, string>;
  onChoose: (name: string, file: File | null) => void;
}) {
  return (
    <div className="flex flex-col gap-3" data-testid="try-files">
      {parameters.map((p) => {
        const file = chosen[p.name];
        const error = errors[p.name];
        return (
          <div
            key={p.name}
            data-testid={`try-files-${p.name}`}
            className="flex flex-col gap-1 p-3 text-xs"
            style={{ border: "1px solid var(--color-border-dark)" }}
          >
            <span>
              <span className="font-mono" style={{ color: "var(--color-text-primary)" }}>
                {p.name}
              </span>{" "}
              <span style={{ color: "var(--color-text-muted)" }}>
                {p.required ? "required" : "optional"}
              </span>
              {p.description && (
                <span style={{ color: "var(--color-text-secondary)" }}> - {p.description}</span>
              )}
            </span>
            {file ? (
              <span className="flex items-center gap-2">
                <span style={{ color: "var(--color-text-primary)" }}>{file.name}</span>
                <span style={{ color: "var(--color-text-muted)" }}>{formatBytes(file.size)}</span>
                <button
                  type="button"
                  aria-label={`Remove ${file.name}`}
                  className="inline-flex items-center"
                  style={{ color: "var(--color-text-muted)" }}
                  onClick={() => onChoose(p.name, null)}
                >
                  <X size={13} />
                </button>
              </span>
            ) : (
              <input
                type="file"
                aria-label={`File for ${p.name}`}
                onChange={(e) => {
                  const next = e.target.files?.[0] ?? null;
                  if (next) onChoose(p.name, next);
                }}
              />
            )}
            {error && (
              <span role="alert" style={{ color: "var(--color-error)" }}>
                {error}
              </span>
            )}
            <span style={{ color: "var(--color-text-muted)" }}>{FILE_NOTE}</span>
          </div>
        );
      })}
    </div>
  );
}
