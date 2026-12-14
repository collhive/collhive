import type { BlueprintOut } from "@collhive/types";
import type React from "react";
import { chatButtonStyle } from "../chatControlStyles";

interface Props {
  blueprints: BlueprintOut[];
  onSelect: (blueprint: BlueprintOut) => void;
  onBuildOwn: () => void;
}

const visuallyHiddenStyle: React.CSSProperties = {
  position: "absolute",
  width: 1,
  height: 1,
  padding: 0,
  margin: -1,
  overflow: "hidden",
  clip: "rect(0, 0, 0, 0)",
  whiteSpace: "nowrap",
  border: 0,
};

/**
 * "start from a blueprint:" strip —
 * a composer-toolbar-adjacent row: one pill per
 * admin blueprint the caller can see (`GET /api/automations/blueprints`,
 * published-or-mine — see `BlueprintOut`'s own docstring), "— or build
 * below" trailing text.
 *
 * A non-`enableable` blueprint's pill stays visible (the "grey
 * out the action, don't hide the row" posture) — `enableable_reason` is
 * exposed via `aria-describedby` pointing at a visually-hidden sibling
 * span, not a `title` tooltip on a `disabled`
 * button: a native `disabled` button is unfocusable, so the only
 * explanation of why the pill is dead was unreachable by keyboard and
 * unavailable to AT. Uses `aria-disabled` + a no-op `onClick` guard
 * instead, so the pill (and its description) stay in the tab order.
 *
 * A pill is only truly DEAD (`aria-disabled`, no-op click) when it is
 * BOTH `!enableable` AND `!enabled_for_me`.
 * `enableable=False` alone is not enough: `BlueprintOut.enableable`'s own
 * docstring is explicit that an already-enabled caller's row must stay
 * "visible and manageable" even after the blueprint stops being
 * enableable (unpublished, a disabled block, or a lost
 * grant) — the ONLY route to that still-running instance is this pill's
 * `onSelect` -> `AutomationNewScreen`'s `onOpenExisting` deep link, since
 * the automation drops out of `GET /api/automations` entirely once it's
 * no longer privately owned by the caller. The original fix routed
 * `enabled_for_me` -> `onOpenExisting` INSIDE `onSelect`, but this
 * component's own `!bp.enableable` early return sat in front of it and
 * swallowed the click before `onSelect` ever ran — confirmed live: an
 * admin-unpublished, still-enabled-for-the-caller blueprint kept running
 * on schedule with no UI route left to reach it.
 */
export default function AutomationBlueprintStrip({ blueprints, onSelect, onBuildOwn }: Props) {
  return (
    <div
      data-testid="automation-blueprint-strip"
      style={{
        display: "flex",
        alignItems: "center",
        gap: 10,
        flexWrap: "wrap",
        padding: "8px 16px",
        borderBottom: "1px solid var(--color-border-dark)",
        flexShrink: 0,
      }}
    >
      <span
        style={{
          fontSize: 11,
          fontFamily: "var(--font-mono)",
          color: "var(--color-text-secondary)",
        }}
      >
        start from a blueprint:
      </span>
      {blueprints.map((bp) => {
        const reasonId = `blueprint-pill-reason-${bp.id}`;
        // Dead (unclickable) ONLY when there is
        // neither an enable action NOR an existing instance to deep-link
        // to — an enabled_for_me pill ALWAYS has somewhere to go, even
        // when it is no longer enableable.
        const dead = !bp.enableable && !bp.enabled_for_me;
        return (
          <span key={bp.id} style={{ display: "inline-flex", flexDirection: "column" }}>
            <button
              type="button"
              data-testid={`blueprint-pill-${bp.id}`}
              aria-disabled={dead}
              aria-describedby={bp.enableable_reason ? reasonId : undefined}
              onClick={() => {
                if (dead) return;
                onSelect(bp);
              }}
              style={{
                ...chatButtonStyle("ghost", { small: true }),
                cursor: dead ? "not-allowed" : "pointer",
                opacity: dead ? 0.5 : 1,
              }}
            >
              {bp.display_name}
              {bp.enabled_for_me && " (enabled)"}
              {bp.enabled_for_me && bp.needs_tool_approval === true && (
                <span data-testid={`blueprint-pill-needs-approval-${bp.id}`}>
                  {" · Needs tool approval"}
                </span>
              )}
            </button>
            {bp.enableable_reason && (
              <span id={reasonId} style={visuallyHiddenStyle}>
                {bp.enableable_reason}
              </span>
            )}
          </span>
        );
      })}
      <span style={{ fontSize: 11, color: "var(--color-text-secondary)" }}>— or</span>
      <button
        type="button"
        data-testid="automation-build-own"
        onClick={onBuildOwn}
        style={{
          ...chatButtonStyle("ghost", { small: true }),
          color: "var(--color-accent-text)",
          borderColor: "var(--color-border-accent)",
          background: "color-mix(in srgb, var(--color-warm-authority) 8%, transparent)",
        }}
      >
        build your own
      </button>
    </div>
  );
}
