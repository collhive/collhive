import { CONVERSATION_GROUP_COLLAPSED_COUNT } from "@collhive/chat-core";
import type { ConversationGroup, ConversationSummary } from "@collhive/types";
import { useEffect, useRef } from "react";
import type { ConversationGroupsView } from "../conversationGroupsView";
import ConversationListItem from "./ConversationListItem";

const SUBLABEL_STYLE = {
  fontSize: 9,
  fontWeight: 600,
  letterSpacing: "0.06em",
  color: "var(--color-text-secondary)",
  textTransform: "uppercase" as const,
};

const EMPTY_STATE_STYLE = {
  padding: "2px 4px",
  fontSize: 11,
  color: "var(--color-text-secondary)",
};

const LINK_STYLE = {
  padding: "2px 4px",
  fontSize: 11,
  color: "var(--color-text-secondary)",
  background: "none",
  border: "none",
  textAlign: "left" as const,
  cursor: "pointer",
  fontFamily: "inherit",
};

/**
 * One group's "Recent conversations" list (decision 2026-10-20):
 * the sub-label with the group's delete-all icon, the rows (pinned first,
 * each with pin + delete, an automation run log carrying an automation
 * icon), the per-group empty line, and the "Show all" / "Show less" link.
 * "Show all" expands in place: a sentinel below the rows loads the next 50
 * whenever it scrolls into view, until the group is exhausted.
 *
 * Used by the persona card, the combined groups and "Other conversations".
 * `group` is undefined for a persona with no conversations.
 *
 * The persona card's Recent conversations lists the group's
 * rows except the automation result threads: it passes those as `conversations`,
 * how many it left out as `excluded` (the group's `delivery_count`, so "Show all"
 * still means "there are more than are listed"), and `label={null}`. The paging is still the group's.
 */
interface Props {
  group: ConversationGroup | undefined;
  view: ConversationGroupsView;
  conversations?: ConversationSummary[];
  excluded?: number;
  /** The sub-label; `null` leaves it out (the persona card's Recent conversations
   * has the section header instead) and the delete icon stays, right-aligned. */
  label?: string | null;
  emptyText?: string;
}

export default function ConversationGroupList({
  group,
  view,
  conversations: listed,
  excluded = 0,
  label = "Recent conversations",
  emptyText = "No conversations with this persona yet.",
}: Props) {
  const key = group?.key ?? null;
  const expanded = key !== null && view.expanded.has(key);
  const conversations = listed ?? group?.conversations ?? [];
  const shown = expanded
    ? conversations
    : conversations.slice(0, CONVERSATION_GROUP_COLLAPSED_COUNT);
  const hasMore = group?.next_cursor != null;
  const hiddenWhenCollapsed = group !== undefined && group.total - excluded > shown.length;
  const loadingMore = key !== null && view.loadingMore.has(key);
  const sentinelRef = useRef<HTMLDivElement>(null);
  const onLoadMoreRef = useRef(view.onLoadMore);
  onLoadMoreRef.current = view.onLoadMore;

  // Infinite scroll while expanded: load the next page when the sentinel is visible.
  // biome-ignore lint/correctness/useExhaustiveDependencies: re-arm after every page lands
  useEffect(() => {
    const node = sentinelRef.current;
    if (!expanded || !hasMore || key === null || !node) return;
    if (typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((e) => e.isIntersecting)) onLoadMoreRef.current(key);
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, [expanded, hasMore, key, conversations.length]);

  return (
    <div style={{ marginTop: 4 }}>
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
        {label !== null ? <div style={SUBLABEL_STYLE}>{label}</div> : <span />}
        {group !== undefined && group.deletable_count > 0 && (
          <button
            type="button"
            onClick={() => view.onRequestDeleteGroup(group)}
            aria-label={`Delete all conversations in ${group.name}`}
            title={`Delete all conversations in this group (pinned ones${group.kind === "persona" ? ", automation result threads" : ""} and automation run logs are kept)`}
            style={{
              background: "none",
              border: "none",
              padding: 2,
              cursor: "pointer",
              color: "var(--color-text-secondary)",
              display: "flex",
              alignItems: "center",
            }}
          >
            <svg
              width="11"
              height="11"
              viewBox="0 0 16 16"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.4"
              strokeLinecap="round"
              strokeLinejoin="round"
              aria-hidden="true"
            >
              <path d="M2.5 4h11M6 4V2.5h4V4M4 4l.7 9.5h6.6L12 4M6.8 6.5v4.5M9.2 6.5v4.5" />
            </svg>
          </button>
        )}
      </div>
      <div style={{ display: "flex", flexDirection: "column", gap: 2, marginTop: 2 }}>
        {shown.length === 0 && (
          <div style={EMPTY_STATE_STYLE}>{view.loading ? "Loading…" : emptyText}</div>
        )}
        {shown.map((conversation) => (
          <ConversationListItem
            key={conversation.id}
            conversation={conversation}
            selected={conversation.id === view.selectedId}
            onSelect={() => view.onSelect(conversation.id)}
            onRequestDelete={() => view.onRequestDelete(conversation.id)}
            onTogglePin={(next) => view.onTogglePin(conversation.id, next)}
            onRename={(title) => view.onRename(conversation.id, title)}
          />
        ))}
        {expanded && hasMore && (
          <div ref={sentinelRef} style={EMPTY_STATE_STYLE} data-testid="group-load-more">
            {loadingMore ? "Loading…" : ""}
          </div>
        )}
        {key !== null && !expanded && hiddenWhenCollapsed && (
          <button type="button" onClick={() => view.onExpand(key)} style={LINK_STYLE}>
            Show all
          </button>
        )}
        {key !== null &&
          expanded &&
          (hasMore || conversations.length > CONVERSATION_GROUP_COLLAPSED_COUNT) && (
            <button type="button" onClick={() => view.onCollapse(key)} style={LINK_STYLE}>
              Show less
            </button>
          )}
      </div>
    </div>
  );
}
