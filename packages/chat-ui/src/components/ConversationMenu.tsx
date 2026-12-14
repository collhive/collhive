import { MoreHorizontal } from "lucide-react";
import { useEffect, useRef, useState } from "react";

export interface ConversationMenuItem {
  label: string;
  onSelect: () => void;
}

interface Props {
  items: ConversationMenuItem[];
  /** Right offset (px) of the ⋯ button inside the row. */
  right: number;
}

/**
 * The conversation row's ⋯ menu: a menu button. Opening focuses
 * the first item; ArrowUp/ArrowDown move (wrapping), Home/End jump; Escape or
 * choosing an item closes it and returns focus to the trigger; Tab or a click
 * outside closes it. `aria-haspopup` / `aria-expanded` sit on the trigger.
 */
export default function ConversationMenu({ items, right }: Props) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const itemRefs = useRef<(HTMLButtonElement | null)[]>([]);

  useEffect(() => {
    if (open) itemRefs.current[0]?.focus();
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
    <div
      ref={rootRef}
      style={{ position: "absolute", top: "50%", right, transform: "translateY(-50%)" }}
    >
      <button
        ref={triggerRef}
        type="button"
        aria-label="Conversation options"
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
          color: "var(--color-text-secondary)",
          cursor: "pointer",
          lineHeight: 1,
          padding: 2,
        }}
      >
        <MoreHorizontal size={14} strokeWidth={1.8} aria-hidden="true" />
      </button>
      {open && (
        <div
          role="menu"
          aria-label="Conversation options"
          onKeyDown={onMenuKeyDown}
          style={{
            position: "absolute",
            top: "100%",
            right: 0,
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
