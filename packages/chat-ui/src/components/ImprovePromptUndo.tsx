/** "Undo" after Use: puts back the exact draft the rewrite replaced. Small, beside the composer. */
interface Props {
  onUndo: () => void;
}

export default function ImprovePromptUndo({ onUndo }: Props) {
  return (
    <div style={{ display: "flex", justifyContent: "flex-end", padding: "4px 12px 0" }}>
      <button
        type="button"
        data-testid="improve-prompt-undo"
        onClick={onUndo}
        title="Put back the prompt you wrote"
        style={{
          background: "none",
          border: "none",
          padding: "2px 4px",
          cursor: "pointer",
          color: "var(--color-text-secondary)",
          fontSize: 11,
          fontFamily: "inherit",
          textDecoration: "underline",
        }}
      >
        Undo
      </button>
    </div>
  );
}
