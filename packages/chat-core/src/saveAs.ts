/**
 * The save-as chip's words, shared by web, desktop and mobile so a label
 * is spelled once. The chip sits under the latest answer when the assistant offered to
 * save what just happened: "Save as a skill" (a procedure to repeat) or "Automate this"
 * (work that should recur). Clicking sends the suggestion's `request` as the employee's
 * next message; the x hides the chip for that answer only.
 */
import type { SaveAsSuggestion } from "./types";

export function saveAsLabel(kind: SaveAsSuggestion["kind"]): string {
  return kind === "skill" ? "Save as a skill" : "Automate this";
}

export const SAVE_AS_DISMISS_LABEL = "Hide this suggestion";

export const SAVE_AS_DISMISS_FAILED_TEXT = "Could not hide the suggestion. Try again.";
