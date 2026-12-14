interface Props {
  /** One entry per step that has asking tools not yet approved. */
  steps: { stepId: string; title: string }[];
  onOpen: (stepId: string) => void;
}

/** A small persistent hint: these steps have tools that ask before
 * they run and are not approved yet, so an unattended run would skip them. */
export default function AutomationToolApprovalHint({ steps, onOpen }: Props) {
  if (steps.length === 0) return null;
  return (
    <div
      data-testid="tool-approval-hint"
      style={{
        display: "flex",
        gap: 8,
        flexWrap: "wrap",
        padding: "4px 12px",
        fontSize: 11,
        fontFamily: "var(--font-composer-mono)",
        color: "var(--color-composer-text-dim-2)",
      }}
    >
      {steps.map((s) => (
        <span key={s.stepId}>
          <button
            type="button"
            onClick={() => onOpen(s.stepId)}
            style={{
              font: "inherit",
              color: "inherit",
              background: "none",
              border: "none",
              cursor: "pointer",
              textDecoration: "underline",
            }}
          >
            Needs tool approval
          </button>{" "}
          <span>{s.title}</span>
        </span>
      ))}
    </div>
  );
}
