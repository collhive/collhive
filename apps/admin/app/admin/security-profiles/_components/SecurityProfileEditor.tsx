"use client";

import { ApiError } from "@collhive/api-client";
import type { McpServerResponse, SecurityProfileResponse } from "@collhive/types";
import { useEffect, useMemo, useState } from "react";
import { useClient } from "@/lib/client";
import { Btn } from "../../_components/Btn";
import { Input } from "../../_components/Input";
import { Textarea } from "../../_components/Textarea";
import type { ProfileDraft } from "../_lib/profileDraft";
import { draftFromProfile, draftToBody, emptyDraft } from "../_lib/profileDraft";
import { EditorSection as Section } from "./EditorSection";
import { ProfileChatPolicyFields } from "./ProfileChatPolicyFields";
import { ProfileWarningsBlock } from "./ProfileWarningsBlock";
import { ServerEntriesEditor } from "./ServerEntriesEditor";
import { ToolEntriesEditor } from "./ToolEntriesEditor";

function errorText(e: unknown, fallback: string): string {
  if (e instanceof ApiError) return e.detail || e.message || fallback;
  return e instanceof Error ? e.message : fallback;
}

/**
 * The inline create/edit form for one security profile —
 * rendered inside an `InlinePanel`, never a dialog: name, description, the
 * profile's chat policy, and the two allow/deny list editors (MCP
 * servers, MCP tools — a profile restricts servers and tools only), plus the profile's drift warnings when
 * editing. Lists are saved whole.
 */
export function SecurityProfileEditor({
  profile,
  servers,
  onSaved,
  onCancel,
  onDirtyChange,
}: {
  profile?: SecurityProfileResponse;
  servers: McpServerResponse[];
  onSaved: (saved: SecurityProfileResponse) => void;
  onCancel: () => void;
  onDirtyChange?: (dirty: boolean) => void;
}) {
  const client = useClient();
  const initial = useMemo(() => (profile ? draftFromProfile(profile) : emptyDraft()), [profile]);
  const [draft, setDraft] = useState<ProfileDraft>(initial);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const dirty = JSON.stringify(draft) !== JSON.stringify(initial);
  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty, onDirtyChange]);

  function patch(p: Partial<ProfileDraft>) {
    setDraft((d) => ({ ...d, ...p }));
  }

  async function save() {
    if (!draft.name.trim()) {
      setError("A profile needs a name.");
      return;
    }
    setSaving(true);
    setError(null);
    try {
      const body = draftToBody(draft);
      const saved = profile
        ? await client.admin.patchSecurityProfile(profile.id, body)
        : await client.admin.createSecurityProfile(body);
      onSaved(saved);
    } catch (e) {
      setError(errorText(e, "Failed to save the security profile"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="flex flex-col gap-5" data-agent-id="security-profile-editor">
      {profile && <ProfileWarningsBlock warnings={profile.warnings} />}
      <div className="grid grid-cols-2 gap-3">
        <Input
          label="Name"
          id="profile-name"
          value={draft.name}
          onChange={(e) => patch({ name: e.target.value })}
          placeholder="e.g. Contractors"
        />
        <Textarea
          label="Description"
          id="profile-description"
          rows={1}
          value={draft.description}
          onChange={(e) => patch({ description: e.target.value })}
        />
      </div>

      <Section title="Chat policy">
        <ProfileChatPolicyFields draft={draft} onChange={patch} />
      </Section>

      <Section title="Tool approvals">
        <label className="inline-flex items-start gap-2 text-sm" htmlFor="profile-allow-dont-ask">
          <input
            id="profile-allow-dont-ask"
            data-agent-id="profile-allow-dont-ask"
            type="checkbox"
            className="mt-0.5"
            checked={draft.allow_dont_ask_again}
            onChange={(e) => patch({ allow_dont_ask_again: e.target.checked })}
            style={{ accentColor: "var(--color-warm-authority)" }}
          />
          <span className="flex flex-col gap-0.5">
            <span style={{ color: "var(--color-text-primary)" }}>
              Allow &quot;don&apos;t ask again&quot;
            </span>
            <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              Employees can stop being asked for a tool from its approval card. Off: their "don't
              ask again" choices are ignored (kept, not deleted) and the card comes back for those
              tools.
            </span>
          </span>
        </label>
      </Section>

      <Section title="Secret questions">
        <label
          className="inline-flex items-start gap-2 text-sm"
          htmlFor="profile-allow-secret-questions"
        >
          <input
            id="profile-allow-secret-questions"
            data-agent-id="profile-allow-secret-questions"
            type="checkbox"
            className="mt-0.5"
            checked={draft.allow_secret_questions}
            onChange={(e) => patch({ allow_secret_questions: e.target.checked })}
            style={{ accentColor: "var(--color-warm-authority)" }}
          />
          <span className="flex flex-col gap-0.5">
            <span style={{ color: "var(--color-text-primary)" }}>Allow secret questions</span>
            <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              The assistant can ask an employee for a password or a one-time code that a tool uses.
              The employee types it into a masked field; the assistant never sees it and it lasts
              only for that turn. Off: the assistant is told it cannot ask.
            </span>
          </span>
        </label>
      </Section>

      <Section title="MCP servers">
        <ServerEntriesEditor
          entries={draft.servers}
          servers={servers}
          onChange={(servers) => patch({ servers })}
          restrict={draft.restrict_servers}
          onRestrictChange={(on) => patch({ restrict_servers: on })}
        />
      </Section>

      <Section title="MCP tools">
        <ToolEntriesEditor
          entries={draft.tools}
          servers={servers}
          onChange={(tools) => patch({ tools })}
        />
      </Section>

      {error && (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}

      <div className="flex justify-end gap-2">
        <Btn variant="ghost" data-agent-id="profile-cancel" onClick={onCancel} disabled={saving}>
          Cancel
        </Btn>
        <Btn
          data-agent-id="profile-save"
          onClick={save}
          disabled={saving || (profile !== undefined && !dirty)}
        >
          {saving ? "Saving…" : profile ? "Save profile" : "Create profile"}
        </Btn>
      </div>
    </div>
  );
}
