import { Sparkles } from "lucide-react";
import type { SystemNote } from "../hooks/useMessages";

export default function SystemNoteBubble({ note }: { note: SystemNote }) {
  return (
    <div
      style={{
        textAlign: "center",
        fontSize: 11,
        fontStyle: "italic",
        fontFamily: "var(--font-mono)",
        color: "var(--color-text-secondary)",
        margin: "4px 0",
      }}
    >
      <Sparkles size={12} aria-hidden="true" style={{ verticalAlign: "-2px", marginRight: 4 }} />
      {note.content}
    </div>
  );
}
