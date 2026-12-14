import type { ThemeStore } from "@collhive/brand/theme";
import type React from "react";
import { useEffect, useRef } from "react";
import ThemeMenuGroup from "./ThemeMenuGroup";

export interface SettingsMenuItem {
  id: string;
  label: string;
  onClick: () => void;
}

interface Props {
  items: SettingsMenuItem[];
  onClose: () => void;
  /** Anchor element — menu is positioned relative to its bounding rect */
  anchorRef: React.RefObject<HTMLElement | null>;
  /**
   * The platform's theme preference. When given, the menu
   * opens with a "Theme" group (System / Dark / Light) and a separator above
   * `items`; when absent (Electron, which has no theme switch) there is no theme group at all.
   */
  theme?: ThemeStore;
}

const ITEM_SELECTOR = '[role="menuitem"], [role="menuitemradio"]';

function menuItems(menu: HTMLElement | null): HTMLElement[] {
  return menu ? Array.from(menu.querySelectorAll<HTMLElement>(ITEM_SELECTOR)) : [];
}

export default function SettingsMenu({ items, onClose, anchorRef, theme }: Props) {
  const menuRef = useRef<HTMLDivElement>(null);

  // Menu-button pattern: opening the menu moves focus to its first item, so
  // the arrow keys below work straight away from the keyboard.
  useEffect(() => {
    menuItems(menuRef.current)[0]?.focus();
  }, []);

  useEffect(() => {
    // Capture phase + stopImmediatePropagation, like ConfirmModal: Escape closes
    // the menu and nothing else - not the screen open beneath it.
    function handleKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        e.stopImmediatePropagation();
        onClose();
        anchorRef.current?.focus();
      }
    }
    function handlePointerDown(e: PointerEvent) {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        onClose();
      }
    }
    document.addEventListener("keydown", handleKeyDown, true);
    document.addEventListener("pointerdown", handlePointerDown);
    return () => {
      document.removeEventListener("keydown", handleKeyDown, true);
      document.removeEventListener("pointerdown", handlePointerDown);
    };
  }, [onClose, anchorRef]);

  // Arrow keys move through every item — the theme options first, then the
  // menu's own items — wrapping at either end; Home/End jump to the ends.
  // Tab keeps its native order.
  function handleMenuKeyDown(e: React.KeyboardEvent<HTMLDivElement>) {
    const all = menuItems(menuRef.current);
    if (all.length === 0) return;
    const current = all.indexOf(document.activeElement as HTMLElement);
    let next: number;
    if (e.key === "ArrowDown") next = current < 0 ? 0 : (current + 1) % all.length;
    else if (e.key === "ArrowUp")
      next = current < 0 ? all.length - 1 : (current - 1 + all.length) % all.length;
    else if (e.key === "Home") next = 0;
    else if (e.key === "End") next = all.length - 1;
    else return;
    e.preventDefault();
    all[next].focus();
  }

  // Position below the anchor element.
  const rect = anchorRef.current?.getBoundingClientRect();
  const top = rect ? rect.bottom + 6 : 0;
  const right = rect ? window.innerWidth - rect.right : 0;

  return (
    <div
      ref={menuRef}
      role="menu"
      aria-label="Settings"
      onKeyDown={handleMenuKeyDown}
      style={{
        position: "fixed",
        top,
        right,
        // --color-surface-elevated, not --color-slate: slate is a core token
        // with no light override (dark #1a1f28 in BOTH themes), which put the
        // light theme's dark menu text on a dark panel at 1.16:1.
        background: "var(--color-surface-elevated)",
        border: "1px solid var(--color-border-dark)",
        padding: "4px 0",
        minWidth: 288,
        zIndex: 500,
        boxShadow: "0 8px 24px rgba(0,0,0,0.45)",
      }}
    >
      {theme && <ThemeMenuGroup store={theme} />}
      {items.map((item) => (
        <button
          key={item.id}
          type="button"
          role="menuitem"
          onClick={() => {
            item.onClick();
            onClose();
          }}
          style={{
            display: "block",
            width: "100%",
            textAlign: "left",
            background: "none",
            border: "none",
            padding: "0 12px",
            height: 34,
            fontSize: 12.5,
            fontFamily: "inherit",
            color: "var(--color-text-primary)",
            cursor: "pointer",
          }}
          onMouseEnter={(e) => {
            (e.currentTarget as HTMLButtonElement).style.background =
              "color-mix(in srgb, var(--color-text-primary) 6%, transparent)";
          }}
          onMouseLeave={(e) => {
            (e.currentTarget as HTMLButtonElement).style.background = "none";
          }}
        >
          {item.label}
        </button>
      ))}
    </div>
  );
}
