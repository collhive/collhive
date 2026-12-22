"use client";

import { useState } from "react";
import type { PendingConfirm } from "../_lib/adminTurn";

// Token aliases — this used to be a private hard-coded
// palette (`#C8AB6B`, `#FFFFFF`, `#5C5C5C`, `#4CAF7D`, and an 8% literal
// white wash) that never repainted for the light theme.
const gold = "var(--color-accent-text)";
// Exported wash percentages: named
// so ConfirmPrompt.contrast.test.ts can import the REAL numbers this file
// uses, rather than a hand-copied duplicate that could silently drift out
// of sync with a future edit here.
export const GOLD_WASH_PCT = 10;
export const SUCCESS_WASH_PCT = 13;
export const SURFACE_WASH_PCT = 4;
const goldSubtle = `color-mix(in srgb, var(--color-warm-authority) ${GOLD_WASH_PCT}%, transparent)`;
const textPrimary = "var(--color-text-primary)";
const textMuted = "var(--color-text-muted)";
const successSubtle = `color-mix(in srgb, var(--color-success) ${SUCCESS_WASH_PCT}%, transparent)`;
const surfaceSm = `color-mix(in srgb, var(--color-text-primary) ${SURFACE_WASH_PCT}%, transparent)`;

export function ConfirmPrompt({
  pending,
  onApprove,
  onDecline,
}: {
  pending: PendingConfirm;
  onApprove: () => void;
  onDecline: () => void;
}) {
  const [responded, setResponded] = useState(false);
  const fields = Object.entries(pending.arguments);

  function handleApprove() {
    if (responded) return;
    setResponded(true);
    onApprove();
  }

  function handleDecline() {
    if (responded) return;
    setResponded(true);
    onDecline();
  }

  return (
    // No border: --color-border-accent
    // failed 3:1 in light when this was decided (it has cleared 3:1 since). The wash is the sole visual boundary, bumped 6% ->
    // 10% to stay legible without it.
    <div className="mt-2 rounded-none p-3 text-xs" style={{ background: goldSubtle }}>
      <div className="mb-2 flex items-center justify-between">
        <span className="font-semibold uppercase tracking-wider" style={{ color: gold }}>
          Confirm action
        </span>
      </div>
      <div className="space-y-1">
        <div className="flex gap-2">
          <span className="w-16 shrink-0 font-mono" style={{ color: textMuted }}>
            tool
          </span>
          <span className="min-w-0 break-all font-mono" style={{ color: textPrimary }}>
            {pending.tool}
          </span>
        </div>
        {fields.map(([k, v]) => (
          <div key={k} className="flex gap-2">
            <span className="w-16 shrink-0 font-mono" style={{ color: textMuted }}>
              {k}
            </span>
            <span className="min-w-0 break-all" style={{ color: textPrimary }}>
              {String(v)}
            </span>
          </div>
        ))}
      </div>
      {pending.details && (
        <div className="mt-2 overflow-x-auto">
          <table aria-label="What will change" className="w-full text-left">
            <thead>
              <tr style={{ color: textMuted }}>
                {pending.details.columns.map((c) => (
                  <th key={c} className="py-0.5 pr-3 font-semibold">
                    {c}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {pending.details.rows.map((row, i) => (
                // biome-ignore lint/suspicious/noArrayIndexKey: a static, display-only list
                <tr key={i} style={{ color: textPrimary }}>
                  {row.map((cell, j) => (
                    // biome-ignore lint/suspicious/noArrayIndexKey: a static, display-only list
                    <td key={j} className="py-0.5 pr-3 font-mono">
                      {cell}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
          {pending.details.notes.map((n) => (
            <p key={n} className="mt-1" style={{ color: textMuted }}>
              {n}
            </p>
          ))}
        </div>
      )}
      {/* --color-text-primary, not --color-success/--color-text-muted
          (kept through a rebase — see below): this div's own gold wash (goldSubtle)
          sits on TOP of the panel's message list (--color-ink), and each button's
          own wash sits on top of THAT — a two-layer composite.
          --color-success/--color-text-muted as literal button text
          measured 3.62-4.19:1 across both themes against the real
          composited background (below the 4.5 floor in every case) — a
          same-hue-wash problem one layer deeper than the single-layer
          cases handled elsewhere. Same shape as
          UserAvatar.tsx/PersonaAvatar.tsx: --color-text-primary as the
          literal text colour, the wash stays background-only —
          verified 13.5-15.1:1 against the real two-layer composite in
          both themes (ConfirmPrompt.contrast.test.ts). Sized to the
          design's small button (30px, 0 12px padding, 11px text) — same
          swatch `ConfirmModal.tsx` restyles to, applied here by hand
          since Approve/Decline aren't a Cancel/Confirm pair (`Btn.tsx`
          has no "success" variant for an affirmative, non-primary
          action). The n-1 colour fix and the sizing are BOTH
          load-bearing — this is the merge of the two, not a choice
          between them. */}
      <div className="mt-3 flex h-[30px] gap-2">
        <button
          type="button"
          onClick={handleApprove}
          disabled={responded}
          className="rounded-none px-3 text-[11px] font-semibold uppercase tracking-wider transition-opacity disabled:opacity-40"
          style={{ color: textPrimary, background: successSubtle }}
        >
          Approve
        </button>
        <button
          type="button"
          onClick={handleDecline}
          disabled={responded}
          className="rounded-none px-3 text-[11px] font-semibold uppercase tracking-wider transition-opacity disabled:opacity-40"
          style={{ color: textPrimary, background: surfaceSm }}
        >
          Decline
        </button>
      </div>
    </div>
  );
}
