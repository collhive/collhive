type Reason = "initial" | "renewal" | "insufficient_scope";

interface Props {
  serverName: string;
  reason: Reason;
  popupCount: number;
}

const COPY: Record<Reason, { first: string; subsequent: string }> = {
  initial: {
    first: "Connecting to {server}…",
    subsequent: "Almost there — also connecting to {server}…",
  },
  renewal: {
    first: "Your {server} connection expired. Reconnecting…",
    subsequent: "Almost there — also reconnecting to {server}…",
  },
  insufficient_scope: {
    first: "CollHive needs additional {server} permission. Authorize in the popup…",
    subsequent: "Almost there — also requesting more {server} permissions…",
  },
};

export default function ConsentPopupStatus({ serverName, reason, popupCount }: Props) {
  const template = popupCount <= 1 ? COPY[reason].first : COPY[reason].subsequent;
  const text = template.replace("{server}", serverName);

  return (
    <span
      style={{
        color: "var(--color-text-secondary)",
        fontStyle: "italic",
        fontSize: 12,
      }}
    >
      {text}
    </span>
  );
}
