import type { ConversationGroup, ConversationSummary } from "@collhive/types";

/**
 * Everything the Workforce sidebar needs to render and act on the
 * persona-partitioned conversation groups: the groups
 * (`useConversationGroups`) plus the row- and group-level actions. The
 * sidebar owns the confirm modals, so `onRequestDelete*` only ask it to open
 * one.
 */
export interface ConversationGroupsView {
  groups: ConversationGroup[];
  loading: boolean;
  /** Keys of the groups expanded by "Show all". */
  expanded: ReadonlySet<string>;
  /** Keys with a page request in flight. */
  loadingMore: ReadonlySet<string>;
  selectedId: string | null;
  onSelect: (conversationId: string) => void;
  onRequestDelete: (conversationId: string) => void;
  onTogglePin: (conversationId: string, pinned: boolean) => void;
  /** Rename a conversation; rejects if the server refuses, so
   * the row keeps its field open and shows the error. */
  onRename: (conversationId: string, title: string) => Promise<void>;
  onExpand: (key: string) => void;
  onCollapse: (key: string) => void;
  onLoadMore: (key: string) => void;
  /** Reload the groups (after a refused group delete). */
  onRefresh: () => Promise<void>;
  onRequestDeleteGroup: (group: ConversationGroup) => void;
}

/** The key of a single persona's group. */
export function personaGroupKey(personaId: string): string {
  return `p:${personaId}`;
}
