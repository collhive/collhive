import { copyText } from "@collhive/chat-core";
import { useEffect, useRef, useState } from "react";
import OptionsMenu, { type OptionsMenuItem } from "./OptionsMenu";

interface Props {
  /** The text Copy puts on the clipboard; `null` leaves Copy out (nothing readable to copy). */
  copy: string | null;
  /**
   * Branch: runs the fork and resolves to a message when it failed. Absent, no
   * Branch item (a user message, a failed or unfinished answer, a delivery).
   */
  onBranch?: () => Promise<string | undefined>;
  /** Which side of the message the menu hangs from. */
  align: "start" | "end";
  /** `data-testid` of the wrapper: `user-message-menu` / `answer-menu`. */
  testId: string;
}

const COPIED_MS = 1200;

const HIDDEN_TEXT_STYLE = {
  position: "absolute",
  width: 1,
  height: 1,
  overflow: "hidden",
  clip: "rect(0 0 0 0)",
  whiteSpace: "nowrap",
} as const;

/**
 * The ⋯ menu on a message's bottom line: Copy, and Branch on an answer. It sits
 * in the DOM (so Tab reaches it) but is faded out until the pointer is over the
 * message (the nearest `[data-message-group]` ancestor), keyboard focus is
 * inside it, its menu is open or a copy has just been confirmed; on a device
 * with no hover it is always shown. A copy confirms the way `CopyButton` does:
 * the dots turn into a check in the ok colour for a moment.
 */
export default function MessageMenu({ copy, onBranch, align, testId }: Props) {
  const rootRef = useRef<HTMLDivElement>(null);
  const [revealed, setRevealed] = useState(false);
  const [open, setOpen] = useState(false);
  const [copied, setCopied] = useState(false);
  const [branching, setBranching] = useState(false);
  const [branchError, setBranchError] = useState<string | null>(null);
  const copiedTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const noHover =
    typeof window !== "undefined" && window.matchMedia?.("(hover: none)").matches === true;

  useEffect(() => {
    const group = rootRef.current?.closest("[data-message-group]");
    if (!group) return;
    const show = () => setRevealed(true);
    // The pointer leaving does not hide it while keyboard focus is inside the message.
    const hide = () => {
      if (!group.contains(document.activeElement)) setRevealed(false);
    };
    const onFocusOut = (e: Event) => {
      const next = (e as FocusEvent).relatedTarget as Node | null;
      if (!next || !group.contains(next)) setRevealed(false);
    };
    group.addEventListener("mouseenter", show);
    group.addEventListener("mouseleave", hide);
    group.addEventListener("focusin", show);
    group.addEventListener("focusout", onFocusOut);
    return () => {
      group.removeEventListener("mouseenter", show);
      group.removeEventListener("mouseleave", hide);
      group.removeEventListener("focusin", show);
      group.removeEventListener("focusout", onFocusOut);
    };
  }, []);

  useEffect(
    () => () => {
      if (copiedTimer.current) clearTimeout(copiedTimer.current);
    },
    []
  );

  const items: OptionsMenuItem[] = [];
  if (copy !== null) {
    items.push({
      label: "Copy",
      onSelect: () => {
        void copyText(copy).then((ok) => {
          if (!ok) return;
          setCopied(true);
          if (copiedTimer.current) clearTimeout(copiedTimer.current);
          copiedTimer.current = setTimeout(() => setCopied(false), COPIED_MS);
        });
      },
    });
  }
  if (onBranch) {
    items.push({
      label: "Branch",
      onSelect: () => {
        if (branching) return;
        setBranching(true);
        setBranchError(null);
        void onBranch()
          .then((error) => setBranchError(error ?? null))
          .finally(() => setBranching(false));
      },
    });
  }
  if (items.length === 0) return null;

  const visible = revealed || open || copied || branching || branchError !== null || noHover;
  return (
    <div
      ref={rootRef}
      data-testid={testId}
      style={{
        position: "relative",
        display: "flex",
        alignItems: "center",
        gap: 8,
        flexShrink: 0,
      }}
    >
      {branchError && (
        <span role="alert" style={{ color: "var(--color-error)", fontSize: 11 }}>
          {branchError}
        </span>
      )}
      <OptionsMenu
        items={items}
        label="Message options"
        menuAlign={align}
        confirmed={copied}
        onOpenChange={setOpen}
        wrapperStyle={{ position: "relative" }}
        triggerStyle={{ opacity: visible ? 1 : 0, transition: "opacity 0.12s, color 0.15s" }}
      />
      <span aria-live="polite" data-testid="copy-status" style={HIDDEN_TEXT_STYLE}>
        {copied ? "Copied" : ""}
      </span>
    </div>
  );
}
