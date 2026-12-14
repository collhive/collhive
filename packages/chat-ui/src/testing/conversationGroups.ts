import type { ConversationGroup, ConversationSummary } from "@collhive/types";
import { vi } from "vitest";
import type { ConversationGroupsView } from "../conversationGroupsView";

export function makeConversation(
  overrides: Partial<ConversationSummary> = {}
): ConversationSummary {
  return {
    id: "id",
    created_at: "2026-07-14T08:00:00Z",
    last_message_at: "2026-07-14T08:00:00Z",
    message_count: 2,
    title: "Untitled",
    pinned: false,
    automation_id: null,
    ...overrides,
  };
}

/** A group over `conversations`, with the counts the server would send. */
export function makeGroup(
  overrides: Partial<ConversationGroup> & { conversations?: ConversationSummary[] } = {}
): ConversationGroup {
  const conversations = overrides.conversations ?? [];
  return {
    key: "other",
    kind: "other",
    name: "Other conversations",
    persona_ids: [],
    total: conversations.length,
    deletable_count: conversations.filter((c) => !c.pinned && !c.is_monitoring).length,
    next_cursor: null,
    ...overrides,
    conversations,
  };
}

/** The view the sidebar threads down: the data props the sidebar's own
 * `conversationGroups` prop carries, plus no-op actions (spies) for the rest. */
export function makeView(overrides: Partial<ConversationGroupsView> = {}): ConversationGroupsView {
  return {
    groups: [],
    loading: false,
    expanded: new Set(),
    loadingMore: new Set(),
    selectedId: null,
    onSelect: vi.fn(),
    onRequestDelete: vi.fn(),
    onTogglePin: vi.fn(),
    onRename: vi.fn().mockResolvedValue(undefined),
    onExpand: vi.fn(),
    onCollapse: vi.fn(),
    onLoadMore: vi.fn(),
    onRefresh: vi.fn().mockResolvedValue(undefined),
    onRequestDeleteGroup: vi.fn(),
    ...overrides,
  };
}

/** The sidebar's `conversationGroups` prop. */
export function makeGroupsProp(overrides: Partial<ConversationGroupsView> = {}) {
  const {
    selectedId: _s,
    onSelect: _a,
    onRequestDelete: _b,
    onTogglePin: _c,
    onRename: _e,
    onRequestDeleteGroup: _d,
    ...rest
  } = makeView(overrides);
  return rest;
}

/** Clears any remembered persona-card section choice so a test starts from the defaults (all
 * four toggles open); kept under its old name for the specs that call it. */
export function openPersonaHistory(..._personaIds: string[]): void {
  window.localStorage.clear();
}
