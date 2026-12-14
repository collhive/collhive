import { copyText } from "@collhive/chat-core";
import { useState } from "react";

interface Props {
  getText: () => string;
  title?: string;
  size?: number;
}

export default function CopyButton({ getText, title = "Copy", size = 12 }: Props) {
  const [copied, setCopied] = useState(false);

  async function handleClick(e: React.MouseEvent<HTMLButtonElement>) {
    e.preventDefault();
    e.stopPropagation();
    const ok = await copyText(getText());
    if (ok) {
      setCopied(true);
      setTimeout(() => setCopied(false), 1200);
    }
  }

  return (
    <button
      type="button"
      aria-label={title}
      onClick={handleClick}
      style={{
        background: "none",
        border: "none",
        padding: "2px 4px",
        cursor: "pointer",
        color: copied ? "var(--color-ok)" : "var(--color-text-secondary)",
        lineHeight: 1,
        flexShrink: 0,
        marginLeft: 8,
        transition: "color 0.15s",
      }}
      onMouseEnter={(ev) => {
        if (!copied) {
          (ev.currentTarget as HTMLButtonElement).style.color = "var(--color-text-secondary)";
        }
      }}
      onMouseLeave={(ev) => {
        if (!copied) {
          (ev.currentTarget as HTMLButtonElement).style.color = "var(--color-text-secondary)";
        }
      }}
    >
      {copied ? (
        /* check glyph */
        <svg
          aria-hidden="true"
          width={size}
          height={size}
          viewBox="0 0 12 12"
          fill="none"
          xmlns="http://www.w3.org/2000/svg"
        >
          <polyline
            points="1.5,6.5 4.5,9.5 10.5,3"
            stroke="currentColor"
            strokeWidth="1.5"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      ) : (
        /* clipboard glyph */
        <svg
          aria-hidden="true"
          width={size}
          height={size}
          viewBox="0 0 12 12"
          fill="none"
          xmlns="http://www.w3.org/2000/svg"
        >
          <rect
            x="3.5"
            y="2.5"
            width="7"
            height="8.5"
            rx="1"
            stroke="currentColor"
            strokeWidth="1.2"
          />
          <path
            d="M3.5 4H2a1 1 0 0 0-1 1v5.5a1 1 0 0 0 1 1h5.5a1 1 0 0 0 1-1V9"
            stroke="currentColor"
            strokeWidth="1.2"
            strokeLinecap="round"
          />
          <path
            d="M6.5 2.5V1.5a.5.5 0 0 0-.5-.5H5a.5.5 0 0 0-.5.5v1"
            stroke="currentColor"
            strokeWidth="1.2"
            strokeLinecap="round"
          />
        </svg>
      )}
    </button>
  );
}
