"use client";

import { ConfirmModal } from "@collhive/chat-ui";
import { useState } from "react";

/**
 * The "Allow only listed" switch above a security profile's server list. On, the list is a
 * whitelist: only its Allow entries pass, and an EMPTY list allows nothing.
 * Adding an Allow entry turns it on by itself (the list editors do that);
 * turning it off while Allow entries remain asks first — a yes/no confirm,
 * nothing typed — and removes them, since without the switch they would
 * mean nothing.
 */
export function AllowOnlyListedToggle({
  id,
  kindLabel,
  checked,
  allowCount,
  onChange,
}: {
  id: string;
  /** "servers" — used in the copy. */
  kindLabel: string;
  checked: boolean;
  allowCount: number;
  /** `clearAllows` — true when turning off must also drop the Allow entries. */
  onChange: (on: boolean, clearAllows: boolean) => void;
}) {
  const [confirming, setConfirming] = useState(false);

  function toggle(next: boolean) {
    if (!next && allowCount > 0) {
      setConfirming(true);
      return;
    }
    onChange(next, false);
  }

  return (
    <>
      <label className="inline-flex items-center gap-2 text-sm" htmlFor={id}>
        <input
          id={id}
          data-agent-id={id}
          type="checkbox"
          checked={checked}
          onChange={(e) => toggle(e.target.checked)}
          style={{ accentColor: "var(--color-warm-authority)" }}
        />
        <span style={{ color: "var(--color-text-primary)" }}>Allow only listed {kindLabel}</span>
        <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          {checked
            ? `Only the ${kindLabel} marked Allow pass — an empty list allows none.`
            : `Every ${kindLabel.replace(/s$/, "")} not denied passes.`}
        </span>
      </label>
      {confirming && (
        <ConfirmModal
          title={`Stop allowing only listed ${kindLabel}?`}
          description={`The ${allowCount} Allow ${
            allowCount === 1 ? "entry" : "entries"
          } in this list will be removed, and every ${kindLabel.replace(
            /s$/,
            ""
          )} not denied will pass.`}
          onCancel={() => setConfirming(false)}
          onConfirm={() => {
            setConfirming(false);
            onChange(false, true);
          }}
          confirmLabel="Turn off"
          variant="danger"
          maxWidth={384}
          showCloseButton
        />
      )}
    </>
  );
}
