"use client";

import { useRef } from "react";

export interface TabStripItem {
  /** The tab's stable key — what `selected` and `onSelect` carry. */
  key: string;
  label: string;
  /** A dot on the tab: something on it is unsaved. Spoken, not just drawn. */
  marked?: boolean;
  /** A mark on the tab: something on it needs doing before the page is usable. Spoken too. */
  attention?: boolean;
  /** A dot in the error colour: a field on this tab holds a validation error. Spoken ("has errors"). */
  error?: boolean;
}

/**
 * TabStrip — a WAI-ARIA tab list for a page whose tabs are views of ONE
 * page (Admin → Models, one tab per system model setting, the
 * selected one in the URL). Not `SectionTabs`, whose tabs are routes.
 *
 * `role="tablist"` over `role="tab"` buttons with roving `tabIndex` (only
 * the selected tab is in the Tab order); Left / Right move to the previous /
 * next tab (wrapping), Home / End to the first / last, and selection follows
 * focus (automatic activation, as the tab panels are cheap and the page
 * keeps every panel's draft). Each tab names its panel in `aria-controls`
 * (`<idPrefix>-panel-<key>`, which the page gives the `role="tabpanel"`) and
 * carries `data-agent-id="<idPrefix>-tab-<key>"`. Look: the section tab
 * strip's — selected tab gold text and a 2px gold underline.
 */
export function TabStrip({
  tabs,
  selected,
  onSelect,
  idPrefix,
  "aria-label": ariaLabel,
}: {
  tabs: readonly TabStripItem[];
  selected: string;
  onSelect: (key: string) => void;
  idPrefix: string;
  "aria-label": string;
}) {
  const refs = useRef<(HTMLButtonElement | null)[]>([]);

  function moveTo(index: number) {
    const target = (index + tabs.length) % tabs.length;
    onSelect(tabs[target].key);
    refs.current[target]?.focus();
  }

  function onKeyDown(event: React.KeyboardEvent, index: number) {
    switch (event.key) {
      case "ArrowRight":
        event.preventDefault();
        moveTo(index + 1);
        break;
      case "ArrowLeft":
        event.preventDefault();
        moveTo(index - 1);
        break;
      case "Home":
        event.preventDefault();
        moveTo(0);
        break;
      case "End":
        event.preventDefault();
        moveTo(tabs.length - 1);
        break;
    }
  }

  return (
    <div
      role="tablist"
      aria-label={ariaLabel}
      data-scroll-x
      className="flex shrink-0 items-center gap-6 overflow-x-auto border-b"
      style={{ borderColor: "var(--color-border-dark)" }}
    >
      {tabs.map((tab, index) => {
        const active = tab.key === selected;
        return (
          <button
            key={tab.key}
            ref={(el) => {
              refs.current[index] = el;
            }}
            type="button"
            role="tab"
            id={`${idPrefix}-tab-${tab.key}`}
            aria-selected={active}
            aria-controls={`${idPrefix}-panel-${tab.key}`}
            tabIndex={active ? 0 : -1}
            data-agent-id={`${idPrefix}-tab-${tab.key}`}
            onClick={() => onSelect(tab.key)}
            onKeyDown={(e) => onKeyDown(e, index)}
            className="-mb-px shrink-0 whitespace-nowrap px-0.5 py-3 text-[13px]"
            style={{
              fontWeight: active ? 600 : 400,
              color: active ? "var(--color-accent-text)" : "var(--color-text-secondary)",
              borderBottom: active
                ? "2px solid var(--color-warm-authority)"
                : "2px solid transparent",
              background: "transparent",
            }}
          >
            {tab.label}
            {tab.attention && (
              <>
                <span aria-hidden="true"> !</span>
                <span className="sr-only">, needs attention</span>
              </>
            )}
            {tab.error && (
              <>
                <span
                  aria-hidden="true"
                  className="ml-1.5 inline-block h-1.5 w-1.5 rounded-full align-middle"
                  style={{ background: "var(--color-error)" }}
                />
                <span className="sr-only">, has errors</span>
              </>
            )}
            {tab.marked && (
              <>
                <span aria-hidden="true"> •</span>
                <span className="sr-only">, unsaved changes</span>
              </>
            )}
          </button>
        );
      })}
    </div>
  );
}
