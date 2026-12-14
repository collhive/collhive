/**
 * The next-prompt suggestion's companions in the composer row: the
 * visually-hidden description the textarea points at with `aria-describedby`
 * (screen readers hear "Suggested: … Press Tab to use it"), and a small key hint
 * beside the field so the shortcut is discoverable. The ghost text itself is the
 * textarea's placeholder (the shell sets it), so it is gone the moment the
 * employee types.
 */
export const SUGGESTION_HINT_ID = "chat-suggestion-hint";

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

export function ComposerSuggestionHint({ suggestion }: { suggestion: string }) {
  return (
    <>
      <span id={SUGGESTION_HINT_ID} style={visuallyHiddenStyle}>
        {`Suggested: ${suggestion}. Press Tab to use it, Escape to dismiss.`}
      </span>
      <span className="chat-suggest-key" aria-hidden="true" data-testid="suggestion-key-hint">
        Tab
      </span>
    </>
  );
}
