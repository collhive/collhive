interface Props {
  label: string;
}

// Small uppercase label used to divide the conversations sidebar into sections
// (the Workforce panel's Personas; the admin `.grouplabel` shape). Extracted so
// each section header instance shares identical markup.
export default function ConversationSectionHeader({ label }: Props) {
  return (
    <div
      style={{
        fontSize: 10,
        fontWeight: 600,
        letterSpacing: "0.08em",
        textTransform: "uppercase",
        color: "var(--color-text-secondary)",
        padding: "16px 8px 8px",
      }}
    >
      {label}
    </div>
  );
}
