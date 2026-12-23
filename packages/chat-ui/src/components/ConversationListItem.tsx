import type { ConversationSummary } from "@collhive/types";
import { Pencil, Star, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import ConversationActivityDot from "./ConversationActivityDot";
import ConversationMenu from "./ConversationMenu";
import ConversationTitleEditor from "./ConversationTitleEditor";
import { useConversationUsageEntry } from "./conversationUsageContext";
import PersonaAvatar from "./PersonaAvatar";

function formatRelative(iso: string): string {
  const date = new Date(iso);
  const diffMs = Date.now() - date.getTime();
  const diffDays = Math.floor(diffMs / 86_400_000);
  if (diffDays === 0) {
    const diffHours = Math.floor(diffMs / 3_600_000);
    if (diffHours === 0) {
      const diffMins = Math.floor(diffMs / 60_000);
      return diffMins <= 1 ? "just now" : `${diffMins} minutes ago`;
    }
    return diffHours === 1 ? "1 hour ago" : `${diffHours} hours ago`;
  }
  if (diffDays === 1) return "yesterday";
  if (diffDays < 7) return `${diffDays} days ago`;
  return date.toLocaleDateString();
}

/** True for keyboard focus; falls back to true where `:focus-visible` is unsupported. */
function isKeyboardFocus(el: Element): boolean {
  try {
    return el.matches(":focus-visible");
  } catch {
    return true;
  }
}

interface Props {
  conversation: ConversationSummary;
  selected: boolean;
  onSelect: () => void;
  onRequestDelete: () => void;
  onTogglePin: (next: boolean) => void;
  /** Persist a new title; rejects if the server refuses. */
  onRename: (title: string) => Promise<void>;
}

export default function ConversationListItem({
  conversation,
  selected,
  onSelect,
  onRequestDelete,
  onTogglePin,
  onRename,
}: Props) {
  const [hovered, setHovered] = useState(false);
  // Keyboard focus reveals the row actions like hover does.
  const [focusWithin, setFocusWithin] = useState(false);
  const [renaming, setRenaming] = useState(false);
  // The ⋯ menu (Usage) exists only when the server lets this user see usage.
  const usageEntry = useConversationUsageEntry();
  const showActions = (hovered || focusWithin) && !renaming;
  // "Branched from …": the automation a run was branched out of, or the
  // conversation an answer was branched from (its current title); nothing once
  // the source is gone.
  const branchSourceName =
    conversation.branched_from_automation_name ??
    (conversation.branched_from_conversation_id
      ? (conversation.branched_from_conversation_title ?? "an untitled conversation")
      : null);
  const selectRef = useRef<HTMLButtonElement>(null);
  const wasRenaming = useRef(false);

  // After a save or cancel the editor unmounts and takes focus with it: put it
  // back on the row's select button (unless the user already moved focus
  // elsewhere, e.g. a blur-save from a click) and drop any stuck focus-within.
  useEffect(() => {
    if (wasRenaming.current && !renaming) {
      setFocusWithin(false);
      const active = document.activeElement;
      if (active === null || active === document.body) selectRef.current?.focus();
    }
    wasRenaming.current = renaming;
  }, [renaming]);

  return (
    <>
      {/* biome-ignore lint/a11y/noStaticElementInteractions: mouse enter/leave track hover state for delete button visibility */}
      <div
        onMouseEnter={() => setHovered(true)}
        onMouseLeave={() => setHovered(false)}
        onFocus={(e) => {
          if (isKeyboardFocus(e.target)) setFocusWithin(true);
        }}
        onBlur={(e) => {
          if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setFocusWithin(false);
        }}
        style={{
          position: "relative",
          display: "flex",
          alignItems: "stretch",
          background: selected
            ? "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)"
            : hovered || focusWithin
              ? "color-mix(in srgb, var(--color-text-primary) 4%, transparent)"
              : "transparent",
          borderLeft: selected ? "2px solid var(--color-warm-authority)" : "2px solid transparent",
          transition: "background 0.15s",
        }}
      >
        {renaming ? (
          <ConversationTitleEditor
            initialTitle={conversation.title ?? ""}
            onSave={async (title) => {
              await onRename(title);
              setRenaming(false);
            }}
            onCancel={() => setRenaming(false)}
          />
        ) : (
          <button
            ref={selectRef}
            type="button"
            onClick={onSelect}
            style={{
              flex: 1,
              background: "none",
              border: "none",
              cursor: "pointer",
              padding: "8px 10px",
              textAlign: "left",
              paddingRight: showActions ? (usageEntry ? 90 : 68) : conversation.pinned ? 24 : 10,
              minWidth: 0,
            }}
          >
            <div
              style={{
                fontSize: 12.5,
                color: selected ? "var(--color-accent-text)" : "var(--color-text-primary)",
                whiteSpace: "nowrap",
                overflow: "hidden",
                textOverflow: "ellipsis",
              }}
            >
              {/* The turn's state: per user, on every device. */}
              {conversation.activity != null && (
                <span style={{ marginRight: 6, verticalAlign: "1px" }}>
                  <ConversationActivityDot activity={conversation.activity} />
                </span>
              )}
              {conversation.automation_id != null && (
                <svg
                  width="10"
                  height="10"
                  viewBox="0 0 16 16"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1.5"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  role="img"
                  aria-label={conversation.is_monitoring ? "Automation run log" : "Automation"}
                  style={{
                    marginRight: 5,
                    verticalAlign: "-1px",
                    color: "var(--color-text-secondary)",
                  }}
                >
                  <circle cx="8" cy="8" r="6" />
                  <path d="M8 4.5V8l2.3 1.5" />
                </svg>
              )}
              {conversation.title ?? `Conversation from ${formatRelative(conversation.created_at)}`}
            </div>
            {/* Persona chips: a read-only display of the
              conversation's selection, replacing the plain message-count
              line with avatars + count, as the conversation-list rows do. A conversation with no persona
              selection (only possible for one created
              removed "automatic" mode) falls back to the plain
              message-count line unchanged.
              `personas` defaults server-side to [] but is an OPTIONAL field
              in the generated type (Pydantic default), hence the `?? []`. */}
            {(conversation.personas ?? []).length > 0 ? (
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  gap: 4,
                  marginTop: 4,
                }}
              >
                <span style={{ display: "flex", alignItems: "center" }}>
                  {(conversation.personas ?? []).map((persona, i) => (
                    <span key={persona.id} style={{ marginLeft: i === 0 ? 0 : -4 }}>
                      <PersonaAvatar
                        name={persona.name}
                        iconUrl={persona.icon_url}
                        size={14}
                        dim={persona.available === false}
                      />
                    </span>
                  ))}
                </span>
                <span style={{ fontSize: 11, color: "var(--color-text-secondary)" }}>
                  · {conversation.message_count}{" "}
                  {conversation.message_count === 1 ? "message" : "messages"}
                </span>
              </div>
            ) : (
              <div style={{ fontSize: 11, color: "var(--color-text-secondary)", marginTop: 4 }}>
                {conversation.message_count}{" "}
                {conversation.message_count === 1 ? "message" : "messages"}
              </div>
            )}
            {branchSourceName && (
              <div
                style={{
                  fontSize: 11,
                  color: "var(--color-text-secondary)",
                  marginTop: 2,
                  whiteSpace: "nowrap",
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                }}
              >
                Branched from {branchSourceName}
              </div>
            )}
          </button>
        )}
        {/* Star pin button — always shown when pinned, otherwise shown on hover */}
        {(showActions || (conversation.pinned && !renaming)) && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              onTogglePin(!conversation.pinned);
            }}
            style={{
              position: "absolute",
              top: "50%",
              right: showActions ? 26 : 6,
              transform: "translateY(-50%)",
              background: "none",
              border: "none",
              color: conversation.pinned
                ? "var(--color-accent-text)"
                : "var(--color-text-secondary)",
              cursor: "pointer",
              fontSize: 13,
              lineHeight: 1,
              padding: 2,
            }}
            aria-label={conversation.pinned ? "Unpin conversation" : "Pin conversation"}
          >
            <Star
              size={14}
              strokeWidth={1.8}
              fill={conversation.pinned ? "currentColor" : "none"}
              aria-hidden="true"
            />
          </button>
        )}
        {showActions && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              setRenaming(true);
            }}
            style={{
              position: "absolute",
              top: "50%",
              right: 46,
              transform: "translateY(-50%)",
              background: "none",
              border: "none",
              color: "var(--color-text-secondary)",
              cursor: "pointer",
              lineHeight: 1,
              padding: 2,
            }}
            aria-label="Rename conversation"
          >
            <Pencil size={13} strokeWidth={1.8} aria-hidden="true" />
          </button>
        )}
        {showActions && usageEntry && (
          <ConversationMenu
            right={66}
            items={[{ label: "Usage", onSelect: () => usageEntry.open(conversation.id) }]}
          />
        )}
        {showActions && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              onRequestDelete();
            }}
            style={{
              position: "absolute",
              top: "50%",
              right: 6,
              transform: "translateY(-50%)",
              background: "none",
              border: "none",
              color: "var(--color-error)",
              cursor: "pointer",
              fontSize: 14,
              lineHeight: 1,
              padding: 2,
            }}
            aria-label="Delete conversation"
          >
            <X size={14} aria-hidden="true" />
          </button>
        )}
      </div>
    </>
  );
}
