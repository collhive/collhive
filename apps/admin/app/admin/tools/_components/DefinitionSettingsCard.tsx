"use client";

import type { SettingsResponse, SettingView } from "@collhive/types";
import { useCallback, useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Card } from "@/app/admin/_components/Card";
import { Pill } from "@/app/admin/_components/Pill";
import { useClient } from "@/lib/client";
import {
  buildPatch,
  DAEMON_NOTE,
  draftError,
  draftOf,
  isEdited,
  isSecret,
  SECRET_WORKSPACE_NOTE,
  SERVICE_DAEMON_NOTE,
  type SettingDraft,
} from "@/lib/definitionSettings";
import { serviceErrorText } from "@/lib/services";
import { DefinitionSecretField } from "./DefinitionSecretField";
import { DefinitionSettingField } from "./DefinitionSettingField";

function draftsOf(view: SettingsResponse): Record<string, SettingDraft> {
  return Object.fromEntries(
    [...view.settings, ...(view.draft_settings ?? [])].map((s) => [s.declaration.name, draftOf(s)])
  );
}

/**
 * The "Settings" card of a workspace or a service: the values the definition declares, set here
 * and read by every call. Nothing shows when the definition declares none. Ordinary values are
 * saved together; a secret is write-only (Set / Replace / Clear). A required setting that is not
 * set shows "Needs setup". The card keeps its own state: it is not part of the page's draft.
 */
export function DefinitionSettingsCard({
  kind,
  recordId,
  onChanged,
}: {
  kind: "environments" | "services";
  recordId: string;
  /** Called after a save, so the page can refresh its own "Needs setup" state. */
  onChanged?: () => void;
}) {
  const client = useClient();
  const [view, setView] = useState<SettingsResponse | null>(null);
  const [drafts, setDrafts] = useState<Record<string, SettingDraft>>({});
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  const load = useCallback(async () => {
    const next = await client.admin.getDefinitionSettings(kind, recordId);
    setView(next);
    setDrafts(draftsOf(next));
  }, [client, kind, recordId]);

  useEffect(() => {
    load().catch((e) => setError(serviceErrorText(e, "Failed to load the settings")));
  }, [load]);

  if (view === null) {
    return error ? (
      <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
        {error}
      </p>
    ) : null;
  }
  const draftOnly = view.draft_settings ?? [];
  if (!Array.isArray(view.settings) || view.settings.length + draftOnly.length === 0) return null;

  const all = [...view.settings, ...draftOnly];
  const ordinary = all.filter((s) => !isSecret(s));
  const errors = Object.fromEntries(
    ordinary.map((s) => [s.declaration.name, draftError(s, drafts[s.declaration.name] ?? "")])
  );
  const edited = ordinary.some((s) => isEdited(s, drafts[s.declaration.name] ?? ""));
  const invalid = Object.values(errors).some(Boolean);

  async function save() {
    if (view === null) return;
    setSaving(true);
    setError(null);
    try {
      const next = await client.admin.patchDefinitionSettings(kind, recordId, {
        values: buildPatch(all, drafts),
      });
      setView(next);
      setDrafts(draftsOf(next));
      onChanged?.();
    } catch (e) {
      setError(serviceErrorText(e, "Failed to save the settings"));
    } finally {
      setSaving(false);
    }
  }

  function renderSetting(setting: SettingView) {
    return isSecret(setting) ? (
      <DefinitionSecretField
        key={setting.declaration.name}
        kind={kind}
        recordId={recordId}
        setting={setting}
        onChanged={() => refresh().catch(() => {})}
      />
    ) : (
      <DefinitionSettingField
        key={setting.declaration.name}
        setting={setting}
        draft={drafts[setting.declaration.name] ?? ""}
        error={errors[setting.declaration.name]}
        onChange={(draft) => setDrafts((prev) => ({ ...prev, [setting.declaration.name]: draft }))}
      />
    );
  }

  async function refresh() {
    await load();
    onChanged?.();
  }

  return (
    <Card
      header={{
        title: "Settings",
        action: view.needs_setup.length > 0 ? <Pill variant="warn">Needs setup</Pill> : undefined,
      }}
    >
      <div className="flex flex-col gap-3" data-agent-id="definition-settings">
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          Values the definition asks for. Every call reads the current value, so a change reaches
          the next call.
        </p>
        {view.has_daemons ? (
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            {kind === "services" ? SERVICE_DAEMON_NOTE : DAEMON_NOTE}
          </p>
        ) : null}
        {kind === "environments" && view.takes_secrets ? (
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            {SECRET_WORKSPACE_NOTE}
          </p>
        ) : null}
        {view.notices?.map((notice) => (
          <div
            key={notice.name}
            role="status"
            className="flex items-center gap-2 text-xs"
            style={{ color: "var(--color-attention)" }}
          >
            <span>
              {notice.name} was reset after the update: {notice.reason}
            </span>
            <Btn
              size="sm"
              variant="ghost"
              onClick={() => {
                client.admin
                  .patchDefinitionSettings(kind, recordId, { dismiss_notices: [notice.name] })
                  .then((next) => setView(next))
                  .catch((e) => setError(serviceErrorText(e, "Failed to dismiss the note")));
              }}
            >
              Dismiss
            </Btn>
          </div>
        ))}
        {view.settings.map(renderSetting)}
        {draftOnly.length > 0 ? (
          <div className="flex flex-col gap-3" data-agent-id="definition-settings-draft">
            <p className="text-xs font-medium" style={{ color: "var(--color-text-muted)" }}>
              Declared by the draft
            </p>
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              Employees' calls ignore these until the draft is published; set them now so the new
              version works at once.
            </p>
            {draftOnly.map(renderSetting)}
          </div>
        ) : null}
        {error ? (
          <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
            {error}
          </p>
        ) : null}
        {ordinary.length > 0 ? (
          <div>
            <Btn
              size="sm"
              data-agent-id="btn-save-settings"
              disabled={saving || !edited || invalid}
              onClick={() => save().catch(() => {})}
            >
              {saving ? "Saving…" : "Save settings"}
            </Btn>
          </div>
        ) : null}
        {kind === "services" && (view.undeclared_secrets?.length ?? 0) > 0 ? (
          <div className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            Not declared by the definition: {view.undeclared_secrets?.map((s) => s.name).join(", ")}
            . They keep working and are managed under Secrets.
          </div>
        ) : null}
      </div>
    </Card>
  );
}
