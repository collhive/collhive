"use client";

import type { SystemConfigResponse } from "@collhive/types";
import { Shield } from "lucide-react";
import { useState } from "react";
import { useClient } from "@/lib/client";
import type { ChatPolicyDraft } from "./ChatPolicyForm";
import { ChatPolicyForm } from "./ChatPolicyForm";

interface GlobalChatPolicyCardProps {
  config: SystemConfigResponse;
  onConfigUpdated: (updated: SystemConfigResponse) => void;
  /** Heading — "Workspace default" on the Security profiles page. */
  title?: string;
}

export function GlobalChatPolicyCard({
  config,
  onConfigUpdated,
  title = "Global Default",
}: GlobalChatPolicyCardProps) {
  const client = useClient();

  const [draft, setDraft] = useState<ChatPolicyDraft>({
    enabled: config.chat_policy_enabled,
    whitelist: config.chat_policy_whitelist ?? "",
    blacklist: config.chat_policy_blacklist ?? "",
    refusal_message: config.chat_policy_refusal_message ?? "",
  });
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function save() {
    setSaving(true);
    setSaved(false);
    setError(null);
    try {
      const updated = await client.admin.patchSystemConfig({
        chat_policy_enabled: draft.enabled,
        chat_policy_whitelist: draft.whitelist || null,
        chat_policy_blacklist: draft.blacklist || null,
        chat_policy_refusal_message: draft.refusal_message || null,
      });
      onConfigUpdated(updated);
      setSaved(true);
      setTimeout(() => setSaved(false), 2000);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Save failed");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div
      className="rounded-none border p-6"
      style={{
        background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
        borderColor: "var(--color-border-dark)",
      }}
    >
      <div className="mb-4 flex items-center gap-2">
        <Shield size={16} style={{ color: "var(--color-accent-text)" }} />
        <h2 className="text-sm font-semibold text-[var(--color-text-primary)]">{title}</h2>
        <span className="ml-auto text-xs" style={{ color: "var(--color-text-muted)" }}>
          Applies to everyone whose security profile does not override it
        </span>
      </div>

      <div
        className="mb-4 rounded-none border p-3 text-xs"
        style={{
          background: "color-mix(in srgb, var(--color-info) 6%, transparent)",
          borderColor: "color-mix(in srgb, var(--color-info) 20%, transparent)",
          // The info hue is kept for the wash/border only: as text on its
          // own wash it measured 4.35:1 in light theme (below AA) once the
          // Security profiles page joined the contrast walk.
          color: "var(--color-text-primary)",
        }}
      >
        <p className="font-semibold">Resolution rules</p>
        <ul
          className="mt-1 list-disc space-y-0.5 pl-4"
          style={{ color: "var(--color-text-secondary)" }}
        >
          <li>Blacklist always wins — matched messages are refused regardless of whitelist.</li>
          <li>Whitelist constrains allowed topics. Empty whitelist = no topic restriction.</li>
          <li>
            A security profile with its own chat policy wins; everyone else uses this default.
          </li>
          <li>
            A profile override with <em>enabled=false</em> is fully exempt even when this policy is
            on.
          </li>
        </ul>
      </div>

      <ChatPolicyForm
        draft={draft}
        onDraftChange={(patch) => setDraft((d) => ({ ...d, ...patch }))}
        saving={saving}
        saved={saved}
        onSave={save}
      />

      {error && (
        <p className="mt-3 text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
    </div>
  );
}
