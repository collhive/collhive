"use client";

import { useEffect, useRef, useState } from "react";
import { useAnchorRect, useCloseOnAnchorScroll } from "./useAnchorRect";

const LIST_MAX_HEIGHT = 220;

export interface ComboboxOption {
  value: string;
  label: string;
  description?: string;
}

interface ComboboxProps {
  value: string;
  onChange: (value: string) => void;
  options: ComboboxOption[];
  placeholder?: string;
  allowCustom?: boolean;
  disabled?: boolean;
  id?: string;
  dataAgentId?: string;
}

export function Combobox({
  value,
  onChange,
  options,
  placeholder = "Select or type…",
  allowCustom = true,
  disabled = false,
  id,
  dataAgentId,
}: ComboboxProps) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [highlight, setHighlight] = useState(0);

  const wrapperRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  // The list is placed `fixed` under the input: a table's scroll frame (an inline panel
  // under a row) would clip or scroll an absolutely positioned one.
  const inputRect = useAnchorRect(inputRef, open);
  const listboxRef = useRef<HTMLDivElement>(null);

  // The list is `fixed` under the input: a scroll that moves the input (page, table frame,
  // any scrolling ancestor) would leave it floating away, so it closes, as a click outside does.
  useCloseOnAnchorScroll(inputRef, listboxRef, open, () => setOpen(false));

  // Opens above the input when there is no room below it and more room above.
  const openAbove =
    inputRect !== null &&
    inputRect.bottom + 4 + LIST_MAX_HEIGHT > window.innerHeight &&
    inputRect.top > window.innerHeight - inputRect.bottom;

  // Derive the display label for the current value when the panel is closed.
  const matchedOption = options.find((o) => o.value === value);
  const displayWhenClosed = matchedOption ? matchedOption.label : value;

  // Filtered options based on the current query.
  const filtered =
    query === ""
      ? options
      : options.filter((o) => o.label.toLowerCase().includes(query.toLowerCase()));

  // Click-outside: commit and close.
  useEffect(() => {
    if (!open) return;
    function handleOutsideMouseDown(e: MouseEvent) {
      if (wrapperRef.current && !wrapperRef.current.contains(e.target as Node)) {
        commitAndClose(query);
      }
    }
    document.addEventListener("mousedown", handleOutsideMouseDown);
    return () => document.removeEventListener("mousedown", handleOutsideMouseDown);
  });

  function selectOption(opt: ComboboxOption) {
    onChange(opt.value);
    setQuery(opt.label);
    setOpen(false);
  }

  function commitAndClose(text: string) {
    const trimmed = text.trim();
    const exact = options.find((o) => o.label.toLowerCase() === trimmed.toLowerCase());
    if (exact) {
      onChange(exact.value);
      setQuery(exact.label);
    } else if (allowCustom && trimmed) {
      onChange(trimmed);
      setQuery(trimmed);
    } else if (!trimmed && !allowCustom) {
      setQuery(displayWhenClosed);
    }
    setOpen(false);
  }

  function handleInputChange(e: React.ChangeEvent<HTMLInputElement>) {
    setQuery(e.target.value);
    setHighlight(0);
    setOpen(true);
  }

  function handleFocus() {
    if (!open) {
      setQuery(displayWhenClosed);
      setHighlight(0);
      setOpen(true);
    }
  }

  function handleKeyDown(e: React.KeyboardEvent<HTMLInputElement>) {
    if (!open) {
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        setQuery(displayWhenClosed);
        setHighlight(0);
        setOpen(true);
        return;
      }
    }
    switch (e.key) {
      case "ArrowDown":
        e.preventDefault();
        setHighlight((h) => Math.min(h + 1, filtered.length - 1));
        break;
      case "ArrowUp":
        e.preventDefault();
        setHighlight((h) => Math.max(h - 1, 0));
        break;
      case "Enter":
        e.preventDefault();
        if (filtered.length > 0 && highlight < filtered.length) {
          selectOption(filtered[highlight]);
        } else if (allowCustom && query.trim()) {
          onChange(query.trim());
          setQuery(query.trim());
          setOpen(false);
        }
        break;
      case "Escape":
        setQuery(displayWhenClosed);
        setOpen(false);
        break;
      default:
        break;
    }
  }

  function handleBlur() {
    // Give option onMouseDown a tick to fire before we commit on blur.
    setTimeout(() => {
      if (!wrapperRef.current?.contains(document.activeElement)) {
        commitAndClose(query);
      }
    }, 0);
  }

  const listboxId = id ? `${id}-listbox` : undefined;

  return (
    <div ref={wrapperRef} style={{ position: "relative" }}>
      <input
        ref={inputRef}
        id={id}
        data-agent-id={dataAgentId}
        role="combobox"
        aria-expanded={open}
        aria-autocomplete="list"
        aria-controls={listboxId}
        aria-haspopup="listbox"
        type="text"
        disabled={disabled}
        placeholder={placeholder}
        value={open ? query : displayWhenClosed}
        onChange={handleInputChange}
        onFocus={handleFocus}
        onKeyDown={handleKeyDown}
        onBlur={handleBlur}
        autoComplete="off"
        className="w-full rounded-none px-3.5 py-2.5 text-sm text-[var(--color-text-primary)] outline-none"
        style={{
          background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
          border: "1px solid var(--color-border-dark)",
          opacity: disabled ? 0.5 : 1,
          cursor: disabled ? "not-allowed" : "text",
        }}
      />
      {open && (
        <div
          id={listboxId}
          ref={listboxRef}
          role="listbox"
          style={{
            position: "fixed",
            ...(openAbove && inputRect
              ? { bottom: window.innerHeight - inputRect.top + 4 }
              : { top: inputRect ? inputRect.bottom + 4 : 0 }),
            left: inputRect?.left ?? 0,
            width: inputRect?.width,
            zIndex: 100,
            background: "var(--color-surface-elevated)",
            border: "1px solid var(--color-border-dark)",
            borderRadius: 0,
            boxShadow: "0 8px 24px rgba(0,0,0,0.5)",
            maxHeight: `${LIST_MAX_HEIGHT}px`,
            overflowY: "auto",
          }}
        >
          {filtered.length === 0 ? (
            <div
              style={{
                padding: "10px 14px",
                fontSize: "13px",
                color: "var(--color-text-muted)",
              }}
            >
              No matches
            </div>
          ) : (
            filtered.map((opt, idx) => (
              <div
                key={opt.value}
                role="option"
                aria-selected={opt.value === value}
                tabIndex={-1}
                title={opt.description}
                onMouseDown={(e) => {
                  // Prevent the input's blur from closing the panel before we select.
                  e.preventDefault();
                  selectOption(opt);
                }}
                onMouseEnter={() => setHighlight(idx)}
                style={{
                  padding: "8px 14px",
                  fontSize: "13px",
                  cursor: "pointer",
                  color: idx === highlight ? "var(--color-on-accent)" : "var(--color-text-primary)",
                  background:
                    idx === highlight
                      ? "var(--color-warm-authority)"
                      : opt.value === value
                        ? "color-mix(in srgb, var(--color-warm-authority) 15%, transparent)"
                        : "transparent",
                }}
              >
                <span style={{ fontWeight: opt.value === value ? 600 : 400 }}>{opt.label}</span>
                {opt.description && idx !== highlight && (
                  <span
                    style={{
                      display: "block",
                      fontSize: "11px",
                      color: "var(--color-text-muted)",
                      whiteSpace: "nowrap",
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                      marginTop: "1px",
                    }}
                  >
                    {opt.description}
                  </span>
                )}
              </div>
            ))
          )}
        </div>
      )}
    </div>
  );
}
