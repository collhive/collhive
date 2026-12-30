import type { AnswerCheckOut } from "@collhive/types";

/** The icon of the Answer check: a shield before a verdict, then thumbs-up / warning / thumbs-down. */
export default function AnswerCheckGlyph({
  verdict,
}: {
  verdict: NonNullable<AnswerCheckOut["verdict"]> | null;
}) {
  const common = {
    width: 14,
    height: 14,
    viewBox: "0 0 16 16",
    fill: "none",
    stroke: "currentColor",
    strokeWidth: 1.5,
    strokeLinecap: "round",
    strokeLinejoin: "round",
  } as const;
  if (verdict === "holds_up") {
    return (
      <svg aria-hidden="true" {...common}>
        <path d="M5 7v6H3V7h2zm0 0 3-5c1.2 0 1.8.8 1.5 2L9 6.5h3.7c.8 0 1.4.7 1.2 1.5l-1 4.5c-.1.6-.7 1-1.3 1H5" />
      </svg>
    );
  }
  if (verdict === "likely_wrong") {
    return (
      <svg aria-hidden="true" {...common}>
        <path d="M5 9V3H3v6h2zm0 0 3 5c1.2 0 1.8-.8 1.5-2L9 9.5h3.7c.8 0 1.4-.7 1.2-1.5l-1-4.5c-.1-.6-.7-1-1.3-1H5" />
      </svg>
    );
  }
  if (verdict === "doubts") {
    return (
      <svg aria-hidden="true" {...common}>
        <path d="M8 2 14.5 13.5h-13L8 2zM8 6.5v3M8 11.5v.01" />
      </svg>
    );
  }
  // No verdict yet: a shield with a check.
  return (
    <svg aria-hidden="true" {...common}>
      <path d="M8 1.5 13 3.5v4c0 3-2 5.2-5 7-3-1.8-5-4-5-7v-4l5-2zM5.8 8l1.6 1.6L10.4 6.6" />
    </svg>
  );
}
