/**
 * How the MCP Servers page states a manifest refresh time — "Today 09:14",
 * "Yesterday", "3 days ago", or a date. Shared by the Manifest column and
 * the "View tools" panel's header, so both say it the same way.
 */
export function formatManifestDate(iso: string): string {
  const d = new Date(iso);
  const now = new Date();
  const sameDay = d.toDateString() === now.toDateString();
  if (sameDay) return `Today ${d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
  const diffDays = Math.floor((now.getTime() - d.getTime()) / 86_400_000);
  if (diffDays === 1) return "Yesterday";
  if (diffDays < 7) return `${diffDays} days ago`;
  return d.toLocaleDateString();
}

/** "1 tool" / "12 tools". */
export function toolCountLabel(count: number): string {
  return `${count} tool${count === 1 ? "" : "s"}`;
}
