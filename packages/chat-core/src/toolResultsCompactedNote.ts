/**
 * The quiet line under an answer whose run replaced some earlier tool results
 * with short stubs to make room in the model's context. One copy
 * for web, desktop and mobile; the server decides (`response` frame /
 * `MessageOut.tool_results_compacted`), the client never derives it.
 */
export const TOOL_RESULTS_COMPACTED_NOTE_TEXT =
  "Some earlier tool results were compacted to make room.";
