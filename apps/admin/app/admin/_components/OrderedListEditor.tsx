"use client";

import { ArrowDown, ArrowUp, Plus, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Btn } from "./Btn";

type RowAction = "up" | "down" | "remove";

const CELL_CONTROL = ["input", "select", "textarea", "button"]
  .map((tag) => `[data-ordered-list-cell] ${tag}:not(:disabled)`)
  .join(", ");

function firstCellControl(row: HTMLElement): HTMLElement | null {
  return row.querySelector<HTMLElement>(CELL_CONTROL);
}

/** Focus the row's first control now if it is rendered, else as soon as it
 * appears — unless the user has moved focus elsewhere meanwhile. */
function focusCell(row: HTMLElement, observerRef: { current: MutationObserver | null }) {
  observerRef.current?.disconnect();
  const now = firstCellControl(row);
  if (now) {
    now.focus();
    return;
  }
  const startedOn = document.activeElement;
  const observer = new MutationObserver(() => {
    const control = firstCellControl(row);
    if (!control) return;
    observer.disconnect();
    observerRef.current = null;
    if (document.activeElement === startedOn || document.activeElement === document.body) {
      control.focus();
    }
  });
  observer.observe(row, { childList: true, subtree: true });
  observerRef.current = observer;
}

export interface OrderedListEditorProps<T> {
  /** The list, first item first. Controlled: every change goes through `onChange`. */
  items: readonly T[];
  /** Called with the whole new list after an add, a remove or a move. */
  onChange: (items: T[]) => void;
  /** A stable key per item — must survive a reorder (never the index). */
  getKey: (item: T) => string;
  /** The row's own cell — e.g. a `ModelSelect`, or a read-only label. */
  renderItem: (item: T, index: number) => React.ReactNode;
  /** Optional notes under the row, across the cell's width — e.g.
   * `ModelListEditor`'s "skipped at runtime" flags. Kept out of the row
   * itself so the row's buttons stay level with its control. */
  renderDetail?: (item: T, index: number) => React.ReactNode;
  /** The item's spoken name in the row buttons' labels ("Move <name> up"). */
  itemLabel: (item: T, index: number) => string;
  /** Builds a new item for "Add"; omit to hide the Add button. */
  createItem?: () => T;
  /** Add button text (default "Add"). */
  addLabel?: string;
  /** Remove is disabled while the list has this many items or fewer (default 0). */
  minItems?: number;
  /** The list's accessible name. */
  "aria-label": string;
  /** Shown instead of the list when it is empty. */
  emptyMessage?: string;
  /** Disables every control (e.g. while the caller saves). */
  disabled?: boolean;
  /** `false` hides Move up / Move down, for a list whose order does not
   * survive a save (default `true`). Add and Remove stay. */
  reorderable?: boolean;
}

/**
 * OrderedListEditor — the shared primitive for an ordered list the admin
 * edits by hand (the reuse requirement): the
 * Providers → Chains tab's member list and `ModelListEditor` (every
 * model setting's list) both use it. Keep it generic — it
 * knows nothing about models or chains.
 *
 * - **Controlled.** It owns no list state: `items` in, the whole new list
 *   out through `onChange`. What an item IS, and what its row shows
 *   (`renderItem`), is the caller's business; so is validation.
 * - **Add / remove / reorder by keyboard.** Each row has three real
 *   buttons — Move up, Move down, Remove — labelled with the item's name
 *   (`itemLabel`), so the whole list is operable from the keyboard with no
 *   drag (drag is optional and not built). Move up is disabled on
 *   the first row, Move down on the last, Remove at `minItems`.
 * - **Focus follows the item, and is never dropped to `<body>`.** After a
 *   move, focus stays on the same button of the moved item (or its other
 *   move button once it reaches an edge). After a remove, it goes to the
 *   next row's Remove (else the previous row's); when that Remove is
 *   disabled — the list just reached `minItems` — to that row's first
 *   enabled button, then its own control, then Add, then the list itself.
 *   After an add, to the new row's first control as soon as it is rendered:
 *   at once when the cell is ready synchronously (the shared picker lists
 *   are, once loaded), else when it appears, unless the user has moved
 *   focus meanwhile. A polite live region announces each move and removal
 *   ("<name> moved to position 2 of 3").
 * - **Sharp corners, brand tokens only** — like every admin primitive.
 */
export function OrderedListEditor<T>({
  items,
  onChange,
  getKey,
  renderItem,
  renderDetail,
  itemLabel,
  createItem,
  addLabel = "Add",
  minItems = 0,
  "aria-label": ariaLabel,
  emptyMessage,
  disabled = false,
  reorderable = true,
}: OrderedListEditorProps<T>) {
  const buttonRefs = useRef(new Map<string, HTMLButtonElement>());
  const rowRefs = useRef(new Map<string, HTMLLIElement>());
  const rootRef = useRef<HTMLDivElement>(null);
  // What to focus once the next render has committed the new list.
  const [pendingFocus, setPendingFocus] = useState<
    { key: string; action: RowAction | "cell" } | { key: null; action: "add" } | null
  >(null);
  const [announcement, setAnnouncement] = useState("");

  // A cell whose control is not rendered yet (e.g. a picker still loading
  // its list) is watched until the control appears — see `focusCell`.
  const cellObserver = useRef<MutationObserver | null>(null);
  useEffect(() => () => cellObserver.current?.disconnect(), []);

  useEffect(() => {
    if (!pendingFocus) return;
    setPendingFocus(null);
    const root = rootRef.current;
    const addButton = () =>
      root?.querySelector<HTMLButtonElement>("[data-ordered-list-add]:not(:disabled)") ?? null;
    // The last resort: the list itself (focusable, out of Tab order).
    const focusAddOrList = () => {
      (addButton() ?? root?.querySelector<HTMLElement>("ol") ?? null)?.focus();
    };
    if (pendingFocus.key === null) {
      focusAddOrList();
      return;
    }
    const row = rowRefs.current.get(pendingFocus.key);
    if (pendingFocus.action === "cell") {
      if (row) focusCell(row, cellObserver);
      return;
    }
    // A row button, in order of preference: the one asked for; for a move,
    // the item's other move button (it reached an edge); then any enabled
    // button of the row (e.g. Remove disabled at `minItems`); then the
    // row's own control; then Add; then the list.
    const order: RowAction[] =
      pendingFocus.action === "remove"
        ? ["remove", "up", "down"]
        : pendingFocus.action === "up"
          ? ["up", "down", "remove"]
          : ["down", "up", "remove"];
    for (const action of order) {
      const button = buttonRefs.current.get(`${pendingFocus.key}:${action}`);
      if (button && !button.disabled) {
        button.focus();
        return;
      }
    }
    const control = row ? firstCellControl(row) : null;
    if (control) {
      control.focus();
      return;
    }
    focusAddOrList();
  }, [pendingFocus]);

  function move(index: number, delta: -1 | 1) {
    const target = index + delta;
    if (target < 0 || target >= items.length) return;
    const next = [...items];
    const [item] = next.splice(index, 1);
    next.splice(target, 0, item);
    onChange(next);
    setAnnouncement(`${itemLabel(item, target)} moved to position ${target + 1} of ${next.length}`);
    setPendingFocus({ key: getKey(item), action: delta === -1 ? "up" : "down" });
  }

  function remove(index: number) {
    if (items.length <= minItems) return;
    const item = items[index];
    const next = items.filter((_, i) => i !== index);
    onChange(next);
    setAnnouncement(`${itemLabel(item, index)} removed`);
    const neighbour = next[index] ?? next[index - 1];
    setPendingFocus(
      neighbour !== undefined
        ? { key: getKey(neighbour), action: "remove" }
        : { key: null, action: "add" }
    );
  }

  function add() {
    if (!createItem) return;
    const item = createItem();
    onChange([...items, item]);
    setPendingFocus({ key: getKey(item), action: "cell" });
  }

  const iconButton = (
    key: string,
    action: RowAction,
    label: string,
    icon: React.ReactNode,
    onClick: () => void,
    isDisabled: boolean
  ) => (
    <button
      type="button"
      ref={(el) => {
        if (el) buttonRefs.current.set(`${key}:${action}`, el);
        else buttonRefs.current.delete(`${key}:${action}`);
      }}
      aria-label={label}
      title={label}
      disabled={isDisabled}
      onClick={onClick}
      className="flex h-8 w-8 shrink-0 items-center justify-center rounded-none transition-colors disabled:opacity-30"
      style={{
        border: "1px solid var(--color-border-dark)",
        color: action === "remove" ? "var(--color-error)" : "var(--color-text-secondary)",
        background: "transparent",
      }}
    >
      {icon}
    </button>
  );

  return (
    <div ref={rootRef} className="relative flex flex-col gap-2">
      {items.length === 0 && emptyMessage ? (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          {emptyMessage}
        </p>
      ) : (
        <ol aria-label={ariaLabel} tabIndex={-1} className="flex flex-col gap-2 outline-none">
          {items.map((item, index) => {
            const key = getKey(item);
            const label = itemLabel(item, index);
            return (
              <li
                key={key}
                ref={(el) => {
                  if (el) rowRefs.current.set(key, el);
                  else rowRefs.current.delete(key);
                }}
                className="flex flex-col gap-1"
              >
                <div className="flex items-end gap-2">
                  <span
                    aria-hidden="true"
                    className="flex h-8 w-6 shrink-0 items-center justify-center font-mono text-xs"
                    style={{ color: "var(--color-text-muted)" }}
                  >
                    {index + 1}
                  </span>
                  <div className="min-w-0 flex-1" data-ordered-list-cell>
                    {renderItem(item, index)}
                  </div>
                  <div className="flex gap-1 pb-[2px]">
                    {reorderable &&
                      iconButton(
                        key,
                        "up",
                        `Move ${label} up`,
                        <ArrowUp size={13} />,
                        () => move(index, -1),
                        disabled || index === 0
                      )}
                    {reorderable &&
                      iconButton(
                        key,
                        "down",
                        `Move ${label} down`,
                        <ArrowDown size={13} />,
                        () => move(index, 1),
                        disabled || index === items.length - 1
                      )}
                    {iconButton(
                      key,
                      "remove",
                      `Remove ${label}`,
                      <X size={13} />,
                      () => remove(index),
                      disabled || items.length <= minItems
                    )}
                  </div>
                </div>
                {renderDetail && <div className="pl-8">{renderDetail(item, index)}</div>}
              </li>
            );
          })}
        </ol>
      )}
      {createItem && (
        <div>
          <Btn
            data-ordered-list-add
            variant="ghost"
            size="sm"
            icon={<Plus size={12} />}
            onClick={add}
            disabled={disabled}
          >
            {addLabel}
          </Btn>
        </div>
      )}
      <span aria-live="polite" className="sr-only">
        {announcement}
      </span>
    </div>
  );
}
