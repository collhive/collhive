/**
 * The composer's prompt history: pure rules shared by web, desktop
 * (via `@collhive/chat-ui`) and mobile. The caller's own sent prompts come from
 * `GET /api/conversations/prompt-history`, scoped to the personas selected in the
 * composer; this file holds the caret-line rule, the shell-style walk and the check
 * that decides whether a recalled prompt gets its skill chip back.
 */
import type { PromptHistoryItem } from "@collhive/types";
import type { InvocableSkill, InvokedSkill } from "./skillInvocation";

/** How many prompts a ↑/↓ walk loads (the server's cap). */
export const PROMPT_HISTORY_WALK_LIMIT = 50;
/** How many prompts the search list asks for. */
export const PROMPT_HISTORY_SEARCH_LIMIT = 30;
/** The pause after the last keystroke before the search list asks the server. */
export const PROMPT_HISTORY_SEARCH_DEBOUNCE_MS = 200;

/** The history control's accessible name, shared by web, desktop and mobile. */
export const PROMPT_HISTORY_BUTTON_LABEL = "Search prompt history";
export const PROMPT_HISTORY_LIST_LABEL = "Prompts you sent before";
export const PROMPT_HISTORY_SEARCH_LABEL = "Search your earlier prompts";
export const PROMPT_HISTORY_SEARCH_PLACEHOLDER = "Search your earlier prompts…";
export const PROMPT_HISTORY_EMPTY_TEXT = "No earlier prompts here.";
export const PROMPT_HISTORY_NO_MATCH_TEXT = "No prompt matches.";
export const PROMPT_HISTORY_ERROR_TEXT = "The history could not be loaded.";
export const PROMPT_HISTORY_LOADING_TEXT = "Loading…";

/** What the results area announces to a screen reader. */
export function promptHistoryAnnouncement(count: number, loading: boolean, error: boolean): string {
  if (error) return PROMPT_HISTORY_ERROR_TEXT;
  if (loading) return PROMPT_HISTORY_LOADING_TEXT;
  if (count === 0) return PROMPT_HISTORY_NO_MATCH_TEXT;
  return count === 1 ? "1 prompt" : `${count} prompts`;
}

/**
 * ↑ takes the history only when the caret sits on the FIRST line of the text, with
 * nothing selected; anywhere else the arrow keeps moving the caret between lines.
 */
export function caretOnFirstLine(text: string, selectionStart: number, selectionEnd: number) {
  return selectionStart === selectionEnd && !text.slice(0, selectionStart).includes("\n");
}

/** ↓ takes the history only when the caret sits on the LAST line, with nothing selected. */
export function caretOnLastLine(text: string, selectionStart: number, selectionEnd: number) {
  return selectionStart === selectionEnd && !text.slice(selectionEnd).includes("\n");
}

/** What the composer held before a walk began; ↓ past the newest entry puts it back. */
export interface WalkStash {
  text: string;
  skill: InvokedSkill | null;
}

/** Where a walk is: `index` into the newest-first entries (-1 = not walking). */
export interface WalkState {
  index: number;
  stash: WalkStash | null;
}

export const WALK_IDLE: WalkState = { index: -1, stash: null };

export type WalkStep =
  | { kind: "entry"; state: WalkState; item: PromptHistoryItem }
  | { kind: "restore"; state: WalkState; stash: WalkStash };

/** ↑: one entry further back. `current` is stashed when the walk starts. `null` at the oldest entry. */
export function walkBack(
  state: WalkState,
  entries: readonly PromptHistoryItem[],
  current: WalkStash
): WalkStep | null {
  const next = state.index + 1;
  if (next >= entries.length) return null;
  return {
    kind: "entry",
    state: { index: next, stash: state.index < 0 ? current : state.stash },
    item: entries[next],
  };
}

/** ↓: one entry forward; past the newest, the stashed pre-walk text. `null` when not walking. */
export function walkForward(
  state: WalkState,
  entries: readonly PromptHistoryItem[]
): WalkStep | null {
  if (state.index < 0) return null;
  if (state.index === 0) {
    return { kind: "restore", state: WALK_IDLE, stash: state.stash ?? { text: "", skill: null } };
  }
  const next = state.index - 1;
  return { kind: "entry", state: { index: next, stash: state.stash }, item: entries[next] };
}

/**
 * The skill chip a recalled prompt gets back: only when its skill is still one the
 * caller can invoke with the CURRENT selection (the `/` picker's own rows, so the
 * same rule), else `null` and the prompt comes back as plain text.
 */
export function restorableSkill(
  skillId: string | null | undefined,
  invocable: readonly InvocableSkill[]
): InvokedSkill | null {
  if (!skillId) return null;
  const row = invocable.find((r) => r.skill.id === skillId);
  return row
    ? { id: row.skill.id, displayName: row.skill.display_name, personaName: row.persona.name }
    : null;
}
