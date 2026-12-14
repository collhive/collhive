"use client";

import { Btn } from "@/app/admin/_components/Btn";

/** "line N" hint and the button that selects that line in the code. */
export function GoToLineButton({ line, onGo }: { line: number; onGo: (line: number) => void }) {
  return (
    <span className="inline-flex items-center gap-2">
      <span
        className="font-mono text-[11px]"
        data-testid="error-line-hint"
        style={{ color: "var(--color-text-muted)" }}
      >
        line {line}
      </span>
      <Btn variant="ghost" size="sm" data-agent-id="btn-go-to-line" onClick={() => onGo(line)}>
        Go to line {line}
      </Btn>
    </span>
  );
}
