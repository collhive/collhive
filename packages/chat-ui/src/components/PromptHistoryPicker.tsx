import {
  PROMPT_HISTORY_EMPTY_TEXT,
  PROMPT_HISTORY_LIST_LABEL,
  PROMPT_HISTORY_SEARCH_LABEL,
  PROMPT_HISTORY_SEARCH_PLACEHOLDER,
  promptHistoryAnnouncement,
} from "@collhive/chat-core";
import type { ComposerPromptHistory } from "../hooks/useComposerPromptHistory";
import PromptHistoryRow from "./PromptHistoryRow";

/**
 * The composer's searchable prompt history, in the `SkillPicker`'s
 * listbox style: type to filter, ArrowUp/ArrowDown move (the highlight is
 * `aria-activedescendant` on the search field, focus stays there), Enter picks,
 * Escape closes, and the result count is announced. Opened by Ctrl/Cmd+K or the
 * history button. The caller renders it only while open.
 */
interface Props {
  history: ComposerPromptHistory;
}

export const PROMPT_HISTORY_LIST_ID = "prompt-history-list";
const SEARCH_ID = "prompt-history-search";
const STATUS_ID = "prompt-history-status";

const visuallyHidden: React.CSSProperties = {
  position: "absolute",
  width: 1,
  height: 1,
  padding: 0,
  margin: -1,
  overflow: "hidden",
  clip: "rect(0, 0, 0, 0)",
  whiteSpace: "nowrap",
  border: 0,
};

export default function PromptHistoryPicker({ history }: Props) {
  const { items, activeIndex, loading, error } = history;
  const active = Math.min(activeIndex, Math.max(items.length - 1, 0));

  function onKeyDown(e: React.KeyboardEvent<HTMLInputElement>) {
    if (e.nativeEvent.isComposing) return;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (items.length > 0) {
        const step = e.key === "ArrowDown" ? 1 : -1;
        history.setActiveIndex((active + step + items.length) % items.length);
      }
    } else if (e.key === "Enter") {
      e.preventDefault();
      const item = items[active];
      if (item) history.pick(item);
    } else if (e.key === "Escape") {
      e.preventDefault();
      history.closePanel();
    }
  }

  return (
    <section
      data-testid="prompt-history"
      aria-label="Prompt history"
      onBlur={(e) => {
        // Focus left the whole panel (a click elsewhere): close it.
        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) history.closePanel();
      }}
      style={{
        margin: "8px 12px 0",
        border: "1px solid var(--color-border-dark)",
        background: "var(--color-surface-elevated)",
        boxShadow: "0 8px 24px rgba(0,0,0,0.35)",
      }}
    >
      <input
        id={SEARCH_ID}
        // biome-ignore lint/a11y/noAutofocus: the list was just opened on purpose; typing filters it
        autoFocus
        type="text"
        role="combobox"
        aria-expanded="true"
        aria-controls={PROMPT_HISTORY_LIST_ID}
        aria-activedescendant={items.length > 0 ? `${PROMPT_HISTORY_LIST_ID}-${active}` : undefined}
        aria-describedby={STATUS_ID}
        aria-autocomplete="list"
        aria-label={PROMPT_HISTORY_SEARCH_LABEL}
        placeholder={PROMPT_HISTORY_SEARCH_PLACEHOLDER}
        value={history.query}
        onChange={(e) => history.setQuery(e.target.value)}
        onKeyDown={onKeyDown}
        data-testid="prompt-history-search"
        style={{
          width: "100%",
          boxSizing: "border-box",
          background: "transparent",
          border: "none",
          borderBottom: "1px solid var(--color-border-dark)",
          padding: "8px 12px",
          fontSize: 13,
          color: "var(--color-text-primary)",
          outline: "none",
          fontFamily: "inherit",
        }}
      />
      <span
        id={STATUS_ID}
        data-testid="prompt-history-status"
        role="status"
        aria-live="polite"
        style={visuallyHidden}
      >
        {promptHistoryAnnouncement(items.length, loading, error)}
      </span>
      <div
        id={PROMPT_HISTORY_LIST_ID}
        role="listbox"
        aria-label={PROMPT_HISTORY_LIST_LABEL}
        style={{ maxHeight: 220, overflowY: "auto" }}
      >
        {items.length === 0 ? (
          <div style={{ padding: "8px 12px", fontSize: 11, color: "var(--color-text-secondary)" }}>
            {loading
              ? ""
              : error
                ? promptHistoryAnnouncement(0, false, true)
                : history.query.trim()
                  ? promptHistoryAnnouncement(0, false, false)
                  : PROMPT_HISTORY_EMPTY_TEXT}
          </div>
        ) : (
          items.map((item, index) => (
            <PromptHistoryRow
              key={item.message_id}
              id={`${PROMPT_HISTORY_LIST_ID}-${index}`}
              item={item}
              active={index === active}
              separated={index > 0}
              skill={history.skillOf(item)}
              onPick={() => history.pick(item)}
              onHover={() => history.setActiveIndex(index)}
            />
          ))
        )}
      </div>
    </section>
  );
}
