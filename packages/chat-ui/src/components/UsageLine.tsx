import { usageLine, usageSplit } from "@collhive/chat-core";
import type { UsageOut } from "@collhive/types";

/**
 * The small secondary line under an answer: "opus 4 + deepseek 4.1
 * flash · 38k tokens · ≈ $0.002", with the parts the viewer's Model / Tokens / Cost boxes
 * allow. With Tokens on, hovering shows the in/out split ("38k in / 637 out") as a native
 * tooltip. Rendered only when the server sent `usage` - it is never computed here - and
 * nothing at all when no part is left to show.
 */
export default function UsageLine({ usage }: { usage: UsageOut }) {
  const line = usageLine(usage);
  if (!line) return null;
  return (
    <div
      data-testid="usage-line"
      title={usageSplit(usage)}
      style={{ marginTop: 6, fontSize: 11, color: "var(--color-text-secondary)" }}
    >
      {line}
    </div>
  );
}
