import { TOOL_RESULTS_COMPACTED_NOTE_TEXT } from "@collhive/chat-core";

/**
 * The quiet line under an answer whose run replaced some earlier tool results
 * with short stubs to make room in the model's context: one
 * secondary line in the standard view, no controls, nothing to dismiss. Shown
 * on a reload too (the server keeps the flag on the answer). The Detailed view
 * and DEBUG show each compacted result as a trace row of its own.
 */
export default function ToolResultsCompactedNote() {
  return (
    <div
      data-testid="tool-results-compacted-note"
      style={{
        marginTop: 6,
        fontSize: 11,
        fontStyle: "italic",
        color: "var(--color-text-secondary)",
      }}
    >
      {TOOL_RESULTS_COMPACTED_NOTE_TEXT}
    </div>
  );
}
