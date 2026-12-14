"use client";

import { Btn } from "@/app/admin/_components/Btn";

/**
 * The Save button under a settings tab, with the "Unsaved changes" hint, the
 * server's error and a note about what the save did. Settings saves apply at
 * once (no new version), so each tab has its own button rather than a page
 * bar that would also cover the Code tab.
 */
export function TabSaveRow({
  dirty,
  saving,
  onSave,
  label = "Save",
  error,
  note,
  agentId,
}: {
  dirty: boolean;
  saving: boolean;
  onSave: () => void;
  label?: string;
  error?: string | null;
  note?: React.ReactNode;
  agentId: string;
}) {
  return (
    <div className="flex flex-col gap-2">
      <div className="flex items-center gap-3">
        <Btn data-agent-id={agentId} disabled={!dirty || saving} onClick={onSave}>
          {saving ? "Saving…" : label}
        </Btn>
        {dirty && (
          <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            Unsaved changes
          </span>
        )}
      </div>
      {error && (
        <p
          role="alert"
          data-testid="service-tab-error"
          className="text-xs"
          style={{ color: "var(--color-error)" }}
        >
          {error}
        </p>
      )}
      {note && (
        <p
          role="status"
          data-testid="service-tab-note"
          className="text-xs"
          style={{ color: "var(--color-text-secondary)" }}
        >
          {note}
        </p>
      )}
    </div>
  );
}
