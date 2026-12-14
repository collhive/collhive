"use client";

// Config editor for a `delivery` block with `subtype === "chat"`. The block declares an OPTIONAL `conversation_mode` — omitted means
// "per_run" (the runner's fail-safe default, and the shape of the
// pre-existing seeded "Chat Delivery" block, whose config is `{}`). Mirrors
// the backend validator in backend/api/admin/automation_blocks.py
// (`_validate_chat_delivery_config`) / backend.db.constants.ConversationMode.

const labelClass = "mb-1.5 block text-xs font-semibold uppercase tracking-wider";
const labelStyle = { color: "var(--color-text-muted)" };
const selectClass =
  "w-full rounded-none px-3.5 py-2.5 text-sm text-[var(--color-text-primary)] outline-none appearance-none";
const selectStyle = {
  background: "color-mix(in srgb, var(--color-text-primary) 6%, transparent)",
  border: "1px solid var(--color-border-dark)",
};

export type ConversationMode = "per_run" | "single";

export type ChatDeliveryConfigValue = {
  conversationMode: ConversationMode;
};

export function ChatDeliveryConfigFields({
  value,
  onChange,
}: {
  value: ChatDeliveryConfigValue;
  onChange: (value: ChatDeliveryConfigValue) => void;
}) {
  return (
    <div>
      <label
        className={labelClass}
        style={labelStyle}
        htmlFor="form-block-chat-delivery-conversation-mode"
      >
        Conversation Mode (delivery/chat)
      </label>
      <select
        id="form-block-chat-delivery-conversation-mode"
        data-agent-id="form-block-chat-delivery-conversation-mode"
        className={selectClass}
        style={selectStyle}
        value={value.conversationMode}
        onChange={(e) => onChange({ conversationMode: e.target.value as ConversationMode })}
      >
        <option value="per_run">New conversation every delivery (per_run)</option>
        <option value="single">One shared conversation, reused (single)</option>
      </select>
      <p className="mt-1 text-xs" style={{ color: "var(--color-text-muted)" }}>
        Where the delivered result is posted — a SEPARATE, user-facing conversation from the
        automation's own run history. per_run starts a fresh conversation every time; single reuses
        the same one across every delivery.
      </p>
    </div>
  );
}
