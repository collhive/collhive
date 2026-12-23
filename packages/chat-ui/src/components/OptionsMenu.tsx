import { Check, MoreHorizontal } from "lucide-react";
import { type CSSProperties, useEffect, useRef, useState } from "react";

export interface OptionsMenuItem {
  label: string;
  onSelect: () => void;
}

interface Props {
  items: OptionsMenuItem[];
  /** The accessible name of the trigger and of the menu. */
  label: string;
  /** Positions the trigger's wrapper (the menu hangs from it). */
  wrapperStyle?: CSSProperties;
  /** Which edge of the trigger the menu lines up with. Default `end` (right). */
  menuAlign?: "start" | "end";
  /** Shows a check in place of the dots (a copy's confirmation). */
  confirmed?: boolean;
  /** Extra style on the trigger (the message menu fades it in and out). */
  triggerStyle?: CSSProperties;
  onOpenChange?: (open: boolean) => void;
}

/**
 * A ⋯ menu button (the conversation row's, and the one under each message).
 * Opening focuses the first item; ArrowUp/ArrowDown move (wrapping), Home/End
 * jump; Escape or choosing an item closes it and returns focus to the trigger;
 * Tab or a click outside closes it. `aria-haspopup` / `aria-expanded` sit on the
 * trigger.
 */
export default function OptionsMenu({
  items,
  label,
  wrapperStyle,
  menuAlign = "end",
  confirmed = false,
  triggerStyle,
  onOpenChange,
}: Props) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const itemRefs = useRef<(HTMLButtonElement | null)[]>([]);

  useEffect(() => {
    if (open) itemRefs.current[0]?.focus();
  }, [open]);

  const onOpenChangeRef = useRef(onOpenChange);
  onOpenChangeRef.current = onOpenChange;
  useEffect(() => {
    onOpenChangeRef.current?.(open);
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", onDown);
    return () => document.removeEventListener("mousedown", onDown);
  }, [open]);

  function close(returnFocus: boolean) {
    setOpen(false);
    if (returnFocus) triggerRef.current?.focus();
  }

  function focusItem(index: number) {
    const count = items.length;
    itemRefs.current[((index % count) + count) % count]?.focus();
  }

  function onMenuKeyDown(e: React.KeyboardEvent) {
    const at = itemRefs.current.indexOf(document.activeElement as HTMLButtonElement);
    switch (e.key) {
      case "ArrowDown":
        e.preventDefault();
        focusItem(at + 1);
        break;
      case "ArrowUp":
        e.preventDefault();
        focusItem(at - 1);
        break;
      case "Home":
        e.preventDefault();
        focusItem(0);
        break;
      case "End":
        e.preventDefault();
        focusItem(items.length - 1);
        break;
      case "Escape":
        e.preventDefault();
        e.stopPropagation();
        close(true);
        break;
      case "Tab":
        close(false);
        break;
    }
  }

  return (
    <div ref={rootRef} style={wrapperStyle}>
      <button
        ref={triggerRef}
        type="button"
        aria-label={label}
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={(e) => {
          e.stopPropagation();
          setOpen((v) => !v);
        }}
        onKeyDown={(e) => {
          if (e.key === "ArrowDown" && !open) {
            e.preventDefault();
            e.stopPropagation();
            setOpen(true);
          }
        }}
        style={{
          background: "none",
          border: "none",
          color: confirmed ? "var(--color-ok)" : "var(--color-text-secondary)",
          cursor: "pointer",
          lineHeight: 1,
          padding: 2,
          transition: "color 0.15s",
          ...triggerStyle,
        }}
      >
        {confirmed ? (
          <Check size={14} strokeWidth={1.8} aria-hidden="true" />
        ) : (
          <MoreHorizontal size={14} strokeWidth={1.8} aria-hidden="true" />
        )}
      </button>
      {open && (
        <div
          role="menu"
          aria-label={label}
          onKeyDown={onMenuKeyDown}
          style={{
            position: "absolute",
            top: "100%",
            ...(menuAlign === "end" ? { right: 0 } : { left: 0 }),
            zIndex: 20,
            minWidth: 120,
            background: "var(--color-surface-elevated, var(--color-surface))",
            border: "1px solid var(--color-border-dark)",
            padding: 4,
          }}
        >
          {items.map((item, i) => (
            <button
              key={item.label}
              ref={(el) => {
                itemRefs.current[i] = el;
              }}
              type="button"
              role="menuitem"
              tabIndex={-1}
              onClick={(e) => {
                e.stopPropagation();
                close(true);
                item.onSelect();
              }}
              style={{
                display: "block",
                width: "100%",
                textAlign: "left",
                background: "none",
                border: "none",
                padding: "6px 8px",
                fontSize: 13,
                color: "var(--color-text-primary)",
                cursor: "pointer",
              }}
            >
              {item.label}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
