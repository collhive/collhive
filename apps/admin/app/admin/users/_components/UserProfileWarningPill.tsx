"use client";

import type { UserProfileWarning } from "@collhive/types";
import { AlertTriangle } from "lucide-react";
import { useId, useRef, useState } from "react";
import { useClient } from "@/lib/client";
import { Pill } from "../../_components/Pill";
import { useAnchorRect } from "../../_components/useAnchorRect";

/**
 * The users-list warning for a user's security profile: a
 * pill with the count; hovering or focusing it loads the details
 * (`GET /api/admin/users/{id}/profile-warnings`) into a tooltip naming the
 * offending entries — the profile allows only listed servers and the list
 * is empty, or it has a tool deny entry that no longer resolves against
 * its server's manifest. (Profiles restrict servers and tools only.)
 */
export function UserProfileWarningPill({ userId, count }: { userId: string; count: number }) {
  const client = useClient();
  const tooltipId = useId();
  const [open, setOpen] = useState(false);
  const [warnings, setWarnings] = useState<UserProfileWarning[] | null>(null);
  const [failed, setFailed] = useState(false);
  const anchorRef = useRef<HTMLSpanElement>(null);
  // Placed `fixed` beside the pill: the users table's scroll frame would clip an absolute tooltip.
  const rect = useAnchorRect(anchorRef, open);
  const tipWidth = rect ? Math.min(320, window.innerWidth - 16) : 320;
  const tipLeft = rect ? Math.max(8, Math.min(rect.left, window.innerWidth - tipWidth - 8)) : 0;

  function show() {
    setOpen(true);
    if (warnings !== null) return;
    client.admin
      .listUserProfileWarnings(userId)
      .then(setWarnings)
      .catch(() => setFailed(true));
  }

  return (
    <span ref={anchorRef} className="relative inline-flex">
      <button
        type="button"
        data-agent-id={`user-profile-warnings-${userId}`}
        aria-describedby={open ? tooltipId : undefined}
        aria-label={`${count} security profile ${count === 1 ? "warning" : "warnings"}`}
        onMouseEnter={show}
        onMouseLeave={() => setOpen(false)}
        onFocus={show}
        onBlur={() => setOpen(false)}
        className="inline-flex"
      >
        <Pill variant="warn">
          <AlertTriangle size={11} /> {count}
        </Pill>
      </button>
      {open && (
        <span
          id={tooltipId}
          role="tooltip"
          className="z-[100] border px-3 py-2 text-xs"
          style={{
            position: "fixed",
            top: rect ? rect.bottom + 4 : 0,
            left: tipLeft,
            width: tipWidth,
            background: "var(--color-surface-elevated)",
            borderColor: "var(--color-border-dark)",
            color: "var(--color-text-primary)",
          }}
        >
          {failed ? (
            "The warnings could not be loaded."
          ) : warnings === null ? (
            "Loading…"
          ) : (
            <span className="flex flex-col gap-1">
              {warnings.map((w) => (
                <span key={`${w.kind}-${w.mcp_server_id ?? ""}-${w.mcp_tool ?? ""}`}>
                  {w.message}
                </span>
              ))}
            </span>
          )}
        </span>
      )}
    </span>
  );
}
