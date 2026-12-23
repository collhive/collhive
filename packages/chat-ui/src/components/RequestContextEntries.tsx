import type { RequestEntryView } from "@collhive/chat-core";
import { REQUEST_CONTEXT_TEXT } from "./requestContextStyles";

/** The role-tagged messages of the DEBUG "Context sent" block: the employee's text, the
 * model's, its tool calls, their results and retry feedback, each labelled apart. */
export default function RequestContextEntries({ list }: { list: RequestEntryView[] }) {
  return (
    <>
      {list.map((entry, i) => (
        // The list is a snapshot of one call: entries have no id and never reorder.
        // biome-ignore lint/suspicious/noArrayIndexKey: see above
        <div key={i} data-testid={`request-entry-${entry.kind}`} style={{ marginBottom: 4 }}>
          <div style={{ color: "var(--color-text-primary)" }}>{entry.label}</div>
          <pre style={REQUEST_CONTEXT_TEXT}>{entry.text}</pre>
        </div>
      ))}
    </>
  );
}
