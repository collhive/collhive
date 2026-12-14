import { useState } from "react";
import ConfirmModal from "./ConfirmModal";

interface Props {
  /** The group being cleared — its name as the sidebar shows it. */
  groupName: string;
  /** How many conversations the delete removes (the group's pinned ones and
   * automation run logs are kept and not counted). */
  count: number;
  /** A persona's group: its automation result threads are kept
   * too (the card lists them under Automations), so the dialog says so. */
  keepsResultThreads?: boolean;
  /** Why the last attempt failed — shown in the dialog, which stays open. */
  error?: string | null;
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

/**
 * Confirm for the per-group "delete all" icon: names the group
 * and the number of conversations, and says what is kept. Type-DELETE gate
 * unchanged from the former global delete-all.
 */
export default function DeleteGroupConfirmModal({
  groupName,
  count,
  keepsResultThreads = false,
  error = null,
  busy = false,
  onConfirm,
  onCancel,
}: Props) {
  const [value, setValue] = useState("");
  const confirmed = value === "DELETE";

  return (
    <ConfirmModal
      title="Delete conversations"
      description={
        <>
          This permanently deletes {count} {count === 1 ? "conversation" : "conversations"} in{" "}
          <strong>{groupName}</strong> and {count === 1 ? "its" : "their"} messages. Pinned
          conversations and automation run logs
          {keepsResultThreads ? ", and automation result threads," : ""} are kept. Type{" "}
          <strong style={{ color: "var(--color-error)" }}>DELETE</strong> to confirm.
        </>
      }
      onCancel={onCancel}
      onConfirm={onConfirm}
      confirmLabel="Delete all"
      confirmDisabled={!confirmed}
      busy={busy}
      error={error}
      variant="danger"
    >
      <input
        // biome-ignore lint/a11y/noAutofocus: intentional for modal confirmation
        autoFocus
        value={value}
        onChange={(e) => setValue(e.target.value)}
        placeholder="Type DELETE"
        style={{
          background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
          border: "1px solid var(--color-border-dark)",
          borderRadius: 0,
          padding: "8px 10px",
          fontSize: 13,
          color: "var(--color-text-primary)",
          outline: "none",
          fontFamily: "monospace",
        }}
      />
    </ConfirmModal>
  );
}
