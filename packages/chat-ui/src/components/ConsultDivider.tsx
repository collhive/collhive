import type { ConsultMarker } from "@collhive/chat-core";

export type { ConsultMarker };

interface Props {
  /** The consulted persona's display name (already collision-decorated server-side
   * if it collided with another consultable persona this turn). */
  personaName: string;
  /** `PersonaConsultedPayload.status` of the MOST RECENT `persona_consulted` event
   * seen for this turn's one handoff (`MAX_HANDOFFS_PER_TURN = 1` — never more than
   * one marker per turn). `"started"` with `interrupted` false means still in
   * flight. */
  status: ConsultMarker["status"];
  /**
   * True when the turn has already ended (any terminal `Turn.status`) while
   * `status` is still `"started"` — a `persona_consulted` "started" event with no
   * terminator by the end of the turn. Reachable today only via an OAuth consent
   * escape mid-consult (the nested dispatch's `OAuthConsentRequired`/
   * `OAuthTransientError` propagate out of the whole turn without a terminal
   * `persona_consulted` event — see `_execute_consult_call`'s docstring), which
   * replays the turn from scratch rather than resuming it, so this consult never
   * gets a second chance to resolve. Caller-computed (from `turn.status` +
   * `turn.consult.status`) rather than inferred here, so this component stays a
   * pure function of already-resolved state.
   */
  interrupted: boolean;
}

function describeConsult(
  personaName: string,
  status: ConsultMarker["status"],
  interrupted: boolean
): { label: string; color: string } {
  if (interrupted) {
    return { label: `consulting ${personaName}… interrupted`, color: "var(--color-attention)" };
  }
  switch (status) {
    case "started":
      return { label: `consulting ${personaName}…`, color: "var(--color-info)" };
    case "success":
      return { label: `consulted ${personaName}`, color: "var(--color-info)" };
    case "limit":
    case "error":
      return { label: `consult with ${personaName} incomplete`, color: "var(--color-attention)" };
    case "rbac_denied":
      // Not reachable in practice today — a guard-level `rbac_denied` writes
      // only its own terminal event, never a preceding `started`, so no
      // `ConsultMarker` (and therefore no divider) is ever created for it (see
      // `useChatEngine.ts`'s `persona_consulted` handling). Handled anyway so
      // this stays a total function of `ConsultMarker["status"]`.
      return { label: `consult with ${personaName} denied`, color: "var(--color-error)" };
    default:
      return { label: `consulting ${personaName}…`, color: "var(--color-info)" };
  }
}

/**
 * Mid-turn "consulting <Persona>…" divider chip — the visible marker for a consult_persona handoff.
 *
 * Placement is the caller's job (`MessageBubble.tsx`): rendered between the
 * pre-consult and post-consult assistant text when the outer persona streamed
 * text before the handoff started, else preceding the single response bubble.
 * In practice today the outer model's own tool loop that leads up to a
 * `consult_persona` call is never itself streamed (only the two `_synthesise`
 * calls — the nested persona's and, later, the outer's own final relay — are),
 * so the "preceding the single bubble" shape is what actually renders; the
 * split is still computed generically rather than hardcoded, so a future
 * architecture change that DOES stream pre-consult text is handled for free.
 *
 * Stays visible once resolved (`status` moves from `"started"` to a terminal
 * value) — it is a structural marker of where the handoff happened in this
 * turn, not a spinner that disappears. See `UX.md` "Chat — Handoff" for
 * the full rendering + interrupted-state rule.
 */
export default function ConsultDivider({ personaName, status, interrupted }: Props) {
  const { label, color } = describeConsult(personaName, status, interrupted);
  return (
    <div
      data-testid="consult-divider"
      data-status={interrupted ? "interrupted" : status}
      style={{
        display: "flex",
        justifyContent: "center",
        padding: "2px 0",
        // The parent column
        // (`MessageBubble.tsx`) lays out with `align-items: flex-start`, so
        // without an explicit `alignSelf` this root shrink-wraps to the
        // chip's own width and `justifyContent: "center"` becomes a no-op —
        // the chip renders flush-left instead of centred (measured live:
        // divider centre 401 vs column centre 740). `alignSelf: "stretch"`
        // makes this root span the column's full width again so centering
        // is real. See `MessageBubble.consultPersona.test.tsx`'s inline
        // style assertion, which pins this so it can't silently regress.
        alignSelf: "stretch",
      }}
    >
      <div
        style={{
          display: "inline-flex",
          alignItems: "center",
          gap: 8,
          padding: "4px 12px",
          border: "1px solid var(--color-border-dark)",
        }}
      >
        <svg
          aria-hidden="true"
          width="12"
          height="12"
          viewBox="0 0 24 24"
          fill="none"
          stroke={color}
          strokeWidth="2"
          strokeLinecap="round"
          strokeLinejoin="round"
        >
          <polyline points="17 1 21 5 17 9" />
          <path d="M3 11V9a4 4 0 0 1 4-4h14" />
          <polyline points="7 23 3 19 7 15" />
          <path d="M21 13v2a4 4 0 0 1-4 4H3" />
        </svg>
        <span
          style={{
            fontSize: 10,
            fontFamily: "var(--font-mono)",
            letterSpacing: "0.06em",
            color: "var(--color-text-secondary)",
            whiteSpace: "nowrap",
          }}
        >
          {label}
        </span>
      </div>
    </div>
  );
}
