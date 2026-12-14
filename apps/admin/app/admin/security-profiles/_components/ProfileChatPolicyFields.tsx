"use client";

import { Textarea } from "../../_components/Textarea";
import type { ProfileDraft } from "../_lib/profileDraft";

type ChatPolicyPatch = Partial<
  Pick<
    ProfileDraft,
    | "chat_policy_override"
    | "chat_policy_enabled"
    | "chat_policy_whitelist"
    | "chat_policy_blacklist"
    | "chat_policy_refusal_message"
  >
>;

/**
 * A security profile's own chat policy: off = its users follow
 * the workspace default at the top of the page; on = these settings
 * replace it for them (and win over a per-role policy).
 */
export function ProfileChatPolicyFields({
  draft,
  onChange,
}: {
  draft: ProfileDraft;
  onChange: (patch: ChatPolicyPatch) => void;
}) {
  return (
    <div className="flex flex-col gap-3" data-agent-id="profile-chat-policy">
      <label className="inline-flex items-center gap-2 text-sm" htmlFor="profile-chat-override">
        <input
          id="profile-chat-override"
          data-agent-id="profile-chat-override"
          type="checkbox"
          checked={draft.chat_policy_override}
          onChange={(e) => onChange({ chat_policy_override: e.target.checked })}
          style={{ accentColor: "var(--color-warm-authority)" }}
        />
        <span style={{ color: "var(--color-text-primary)" }}>
          Override the workspace chat policy for this profile
        </span>
      </label>
      {draft.chat_policy_override && (
        <div className="flex flex-col gap-3 pl-6">
          <label className="inline-flex items-center gap-2 text-sm" htmlFor="profile-chat-enabled">
            <input
              id="profile-chat-enabled"
              data-agent-id="profile-chat-enabled"
              type="checkbox"
              checked={draft.chat_policy_enabled}
              onChange={(e) => onChange({ chat_policy_enabled: e.target.checked })}
              style={{ accentColor: "var(--color-warm-authority)" }}
            />
            <span style={{ color: "var(--color-text-primary)" }}>
              Chat policy active (unchecked exempts this profile's users)
            </span>
          </label>
          <Textarea
            label="Whitelist"
            id="profile-chat-whitelist"
            rows={2}
            value={draft.chat_policy_whitelist}
            onChange={(e) => onChange({ chat_policy_whitelist: e.target.value })}
            helper="Topics users of this profile may discuss. Blank = no topic restriction."
          />
          <Textarea
            label="Blacklist"
            id="profile-chat-blacklist"
            rows={2}
            value={draft.chat_policy_blacklist}
            onChange={(e) => onChange({ chat_policy_blacklist: e.target.value })}
            helper="Always blocked. Wins over the whitelist."
          />
          <Textarea
            label="Refusal message"
            id="profile-chat-refusal"
            rows={2}
            value={draft.chat_policy_refusal_message}
            onChange={(e) => onChange({ chat_policy_refusal_message: e.target.value })}
            helper="Blank = the workspace refusal message."
          />
        </div>
      )}
    </div>
  );
}
