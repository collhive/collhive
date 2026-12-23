import type { RequestToolView } from "@collhive/chat-core";
import { REQUEST_CONTEXT_TEXT } from "./requestContextStyles";

/** The tools of the DEBUG "Context sent" block: name and description, the parameter schema
 * behind its own disclosure. */
export default function RequestContextTools({ list }: { list: RequestToolView[] }) {
  return (
    <>
      {list.map((tool) => (
        <div key={tool.name} data-testid="request-tool" style={{ marginBottom: 4 }}>
          <div style={{ color: "var(--color-text-primary)" }}>{tool.name}</div>
          {tool.description && <pre style={REQUEST_CONTEXT_TEXT}>{tool.description}</pre>}
          {tool.schema && (
            <details data-testid="request-tool-schema">
              <summary style={{ cursor: "pointer", color: "var(--color-text-secondary)" }}>
                Parameters
              </summary>
              <pre style={REQUEST_CONTEXT_TEXT}>{tool.schema}</pre>
            </details>
          )}
        </div>
      ))}
    </>
  );
}
