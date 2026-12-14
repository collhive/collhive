export const KIND_LABEL: Record<string, string> = {
  native_mcp: "Native MCP",
  wrapper: "API Wrapper",
  local: "Local",
  // An execution environment, edited on /admin/tools/environments.
  environment: "Environment",
  // The code-defined built-in tools, managed on /admin/tools/built-in.
  builtin: "Built-in",
};

export function McpServerKindBadge({ kind }: { kind: string }) {
  const label = KIND_LABEL[kind] ?? kind;
  const isWrapper = kind === "wrapper";
  return (
    <span
      className="inline-flex shrink-0 items-center rounded-none px-1.5 py-0.5 text-[10px] font-semibold leading-none"
      style={
        isWrapper
          ? {
              background: "color-mix(in srgb, var(--color-warm-authority) 15%, transparent)",
              border: "1px solid color-mix(in srgb, var(--color-warm-authority) 35%, transparent)",
              color: "var(--color-accent-text)",
            }
          : {
              background: "color-mix(in srgb, var(--color-text-primary) 5%, transparent)",
              border: "1px solid color-mix(in srgb, var(--color-text-primary) 10%, transparent)",
              color: "var(--color-text-muted)",
            }
      }
    >
      {label}
    </span>
  );
}
