/**
 * Persona-selection rules shared by every chat surface (re-pick).
 *
 * A brand-new conversation starts with at least one of the caller's
 * connected personas — there is no "automatic" mode — so when the caller is
 * connected to exactly one persona it is the only possible choice and is
 * pre-selected; with several (or none) nothing is pre-selected and the
 * composer stays disabled until the caller picks.
 *
 * An existing conversation's selection is fixed while any of its personas
 * is still usable. When none is — it never had one (an automation's
 * delivery thread no connected persona offers) or every one dropped out
 * (disconnected or disabled) — the composer is disabled with a notice and
 * a "Pick a persona" affordance (never on an automation's monitoring
 * conversation, which stays read only): the caller picks among their connected
 * personas, `PUT /api/conversations/{id}/personas` replaces the selection,
 * and the conversation takes turns again with its old turns intact
 * (`usePersonaRepick`).
 *
 * Shared by the web/desktop `ChatScreen` (@collhive/chat-ui) and mobile's
 * `ChatScreen`, so every surface applies the same rule and copy.
 */
export function defaultPersonaSelection(personas: readonly { id: string }[]): string[] {
  return personas.length === 1 && personas[0] ? [personas[0].id] : [];
}

/**
 * True when a NEW conversation (no id yet) has no persona selected — the
 * first message cannot be sent in that state (the server would refuse it
 * with `persona_required`). An existing conversation is never "missing" a
 * selection in this sense — one with no usable persona is a
 * {@link ConversationPersonaBlock} instead — so this is always false once a
 * conversation id exists.
 */
export function isPersonaSelectionMissing(
  conversationId: string | null | undefined,
  selectedPersonaIds: readonly string[]
): boolean {
  return !conversationId && selectedPersonaIds.length === 0;
}

/**
 * Why an EXISTING conversation cannot take a new message:
 * `never_selected` / `dropped_out` offer the re-pick;
 * `monitoring` — an automation's run record — is read only and does not.
 */
export type ConversationPersonaBlock = "never_selected" | "dropped_out" | "monitoring";

/**
 * Composer notice when the conversation never had a persona. Points at the re-pick, like the server's `persona_required`
 * detail.
 */
export const NEVER_SELECTED_NOTICE =
  "This conversation has no persona to talk to — pick a persona to continue, or start a new conversation.";

/** Composer notice when every persona of the conversation dropped out. */
export const DROPPED_OUT_NOTICE =
  "None of this conversation's personas is available — pick a persona to continue, or start a new conversation.";

/**
 * Composer notice on an automation's monitoring conversation — the run
 * record the engine appends every run to. Read only: no re-pick is offered
 * (decision 2026-09-29).
 */
export const MONITORING_NOTICE =
  "This conversation is an automation's run record and is read only — start a new conversation to talk to one of your personas.";

/** Label of the notice's re-pick affordance. */
export const REPICK_ACTION_LABEL = "Pick a persona";

/**
 * Whether an EXISTING conversation (one with an id) has no persona the
 * caller can still reach, from its server-computed selection chips
 * (`ConversationPersonaChip.available`): no chip at all → `never_selected`
 * (e.g. an automation's delivery thread nobody could be pinned to); every
 * chip unavailable → `dropped_out`; otherwise null. The server refuses a
 * turn in either state before storing anything (`persona_required`), so the
 * composer is disabled with the matching notice instead of letting the user
 * send into it. An automation's monitoring
 * conversation (`isMonitoring`, the server's `ConversationSummary.is_monitoring`)
 * has no selection either but is `monitoring` — read only, no re-pick.
 * Always null for a new conversation and while the selection is not known
 * yet (`personas` undefined — the detail is still loading).
 */
export function conversationPersonaBlock(
  conversationId: string | null | undefined,
  personas: readonly { available?: boolean | null }[] | undefined,
  isMonitoring = false
): ConversationPersonaBlock | null {
  if (!conversationId || personas === undefined) return null;
  if (personas.length === 0) return isMonitoring ? "monitoring" : "never_selected";
  return personas.every((p) => p.available === false) ? "dropped_out" : null;
}

/** The composer notice for a {@link ConversationPersonaBlock}. */
export function conversationPersonaBlockNotice(block: ConversationPersonaBlock): string {
  if (block === "monitoring") return MONITORING_NOTICE;
  return block === "never_selected" ? NEVER_SELECTED_NOTICE : DROPPED_OUT_NOTICE;
}

/**
 * Whether a {@link ConversationPersonaBlock} offers the in-conversation
 * re-pick: a dropped-out selection or a conversation that never
 * had one (e.g. an unpinned delivery thread) — never an automation's
 * monitoring conversation.
 */
export function blockOffersRepick(block: ConversationPersonaBlock | null): boolean {
  return block === "never_selected" || block === "dropped_out";
}
