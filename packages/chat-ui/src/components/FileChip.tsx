import { fileIcon } from "./fileIcon";

/** A compact chip showing a document attachment — icon + filename. */
interface Props {
  filename: string;
  mediaType: string;
}

export default function FileChip({ filename, mediaType }: Props) {
  return (
    <div
      style={{
        display: "inline-flex",
        alignItems: "center",
        gap: 6,
        padding: "4px 8px",
        border: "1px solid var(--color-border-dark)",
        background: "color-mix(in srgb, var(--color-text-primary) 6%, transparent)",
        fontSize: 12,
        color: "var(--color-text-secondary)",
        maxWidth: 240,
        overflow: "hidden",
      }}
    >
      <span style={{ flexShrink: 0 }}>{fileIcon(mediaType)}</span>
      <span
        style={{
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
        }}
        title={filename}
      >
        {filename}
      </span>
    </div>
  );
}
