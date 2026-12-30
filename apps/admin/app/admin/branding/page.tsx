"use client";

import { colors } from "@collhive/brand/colors";
import type { TenantConfigAdminResponse, TenantConfigPatch } from "@collhive/types";
import { Palette } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { Field } from "@/app/admin/_components/Field";
import { Input } from "@/app/admin/_components/Input";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { StickySaveBar } from "@/app/admin/_components/StickySaveBar";
import { Textarea } from "@/app/admin/_components/Textarea";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { useClient } from "@/lib/client";

function deriveDraft(c: TenantConfigAdminResponse): TenantConfigPatch {
  return {
    tenant_name: c.tenant_name,
    app_display_name: c.app_display_name,
    logo_url: c.logo_url ?? "",
    primary_color: c.primary_color ?? "#C8AB6B",
    welcome_message: c.welcome_message ?? "",
    support_email: c.support_email ?? "",
  };
}

// `?? ""` normalises null/undefined vs "" before comparing — an optional
// field's onChange writes `null` on empty while `deriveDraft` maps the
// server's null to "", so a no-op edit (type a character, delete it) must
// not read as dirty forever.
function draftsEqual(a: TenantConfigPatch, b: TenantConfigPatch): boolean {
  const norm = (v: string | null | undefined) => v ?? "";
  return (
    norm(a.tenant_name) === norm(b.tenant_name) &&
    norm(a.app_display_name) === norm(b.app_display_name) &&
    norm(a.logo_url) === norm(b.logo_url) &&
    norm(a.primary_color) === norm(b.primary_color) &&
    norm(a.welcome_message) === norm(b.welcome_message) &&
    norm(a.support_email) === norm(b.support_email)
  );
}

/**
 * Branding (migrated onto the shared primitives). Every field here was
 * already always-editable with no dialog of any kind — the only change is
 * presentational: the header-right "Save Changes" button becomes a
 * `StickySaveBar` at the bottom, matching the shape shared by System/
 * Models/the persona editor. The Live Preview card (right) is unchanged —
 * it genuinely renders `<img src={draft.logo_url}>` today.
 */
export default function BrandingPage() {
  const client = useClient();
  const [config, setConfig] = useState<TenantConfigAdminResponse | null>(null);
  const [draft, setDraft] = useState<TenantConfigPatch>({});
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  // Mirrors of the current draft and the last-loaded-from-server draft,
  // kept outside React state so `load()` can decide synchronously whether
  // the draft is pristine. A same-route reload (e.g.
  // from the assistant's read-only `navigate` tool) must not clobber an
  // admin's in-progress, unsaved edits — but it SHOULD refresh the form when
  // nothing has been typed since the last load.
  const draftRef = useRef<TenantConfigPatch>({});
  useEffect(() => {
    draftRef.current = draft;
  }, [draft]);
  const lastLoadedRef = useRef<TenantConfigPatch | null>(null);

  const load = useCallback(async () => {
    const c = await client.admin.getTenantConfig();
    setConfig(c);
    const fresh = deriveDraft(c);
    const lastLoaded = lastLoadedRef.current;
    const pristine = lastLoaded === null || draftsEqual(draftRef.current, lastLoaded);
    lastLoadedRef.current = fresh;
    if (pristine) {
      setDraft(fresh);
      draftRef.current = fresh;
    }
  }, [client]);

  useEffect(() => {
    load()
      .catch(() => {})
      .finally(() => setLoading(false));
  }, [load]);

  // The assistant's update_tenant_config tool navigates here on success;
  // when we are ALREADY on this route that navigation is a no-op, so reload
  // on the broadcast instead (see hooks/useAgentNavigateReload.ts). This
  // also re-syncs the draft form state with the assistant's change — but
  // only when the draft is pristine; a dirty (edited, unsaved) draft is left
  // alone (see `load` above).
  useAgentNavigateReload(load);

  const dirty = config != null && !draftsEqual(draft, deriveDraft(config));

  async function save() {
    setSaving(true);
    setSaveError(null);
    try {
      const updated = await client.admin.patchTenantConfig(draft);
      setConfig(updated);
      // Advance the baseline (and the draft mirror) to what was just
      // persisted, so a later same-route reload can tell this draft is
      // pristine again — otherwise it reads as dirty forever and no
      // subsequent assistant edit is ever reflected.
      const next = deriveDraft(updated);
      lastLoadedRef.current = next;
      draftRef.current = next;
      setDraft(next);
    } catch (e) {
      setSaveError(e instanceof Error ? e.message : "Save failed");
    } finally {
      setSaving(false);
    }
  }

  function cancel() {
    if (!config) return;
    const fresh = deriveDraft(config);
    setDraft(fresh);
    draftRef.current = fresh;
    setSaveError(null);
  }

  if (loading) {
    return <div className="flex flex-1" />;
  }

  return (
    <div className="flex flex-1 flex-col overflow-hidden">
      <div className="flex flex-1 overflow-hidden">
        <div className="flex flex-1 flex-col overflow-y-auto p-4 sm:p-8">
          <PageHeader title="Branding" description="Customise the look and feel for your users." />

          <div className="grid max-w-[1180px] grid-cols-2 gap-8">
            <div className="flex flex-col gap-4">
              <Input
                label="Tenant Name"
                id="branding-tenant-name"
                value={draft.tenant_name ?? ""}
                onChange={(e) => setDraft((d) => ({ ...d, tenant_name: e.target.value }))}
              />

              <Input
                label="App Display Name"
                id="branding-app-display-name"
                value={draft.app_display_name ?? ""}
                onChange={(e) => setDraft((d) => ({ ...d, app_display_name: e.target.value }))}
                placeholder="Acme Assistant"
              />

              <Input
                label="Logo URL"
                id="branding-logo-url"
                value={draft.logo_url ?? ""}
                onChange={(e) => setDraft((d) => ({ ...d, logo_url: e.target.value || null }))}
                placeholder="https://cdn.acme.com/logo.svg"
              />

              <Field label="Primary Color" id="branding-primary-color">
                <div className="flex items-center gap-3">
                  <input
                    id="branding-primary-color"
                    type="color"
                    value={draft.primary_color ?? "#C8AB6B"}
                    onChange={(e) => setDraft((d) => ({ ...d, primary_color: e.target.value }))}
                    className="h-9 w-14 cursor-pointer rounded-none border-none bg-transparent p-0.5"
                  />
                  <input
                    aria-label="Primary Color hex value"
                    className="flex-1 rounded-none px-3.5 py-2 text-sm outline-none"
                    style={{
                      height: 36,
                      color: "var(--color-text-primary)",
                      background: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
                      border: "1px solid var(--color-border-dark)",
                    }}
                    value={draft.primary_color ?? ""}
                    onChange={(e) => setDraft((d) => ({ ...d, primary_color: e.target.value }))}
                    placeholder="#C8AB6B"
                  />
                </div>
              </Field>

              <Textarea
                label="Welcome Message"
                id="branding-welcome-message"
                rows={3}
                value={draft.welcome_message ?? ""}
                onChange={(e) =>
                  setDraft((d) => ({ ...d, welcome_message: e.target.value || null }))
                }
                placeholder="Welcome to Acme AI Assistant…"
              />

              <Input
                label="Support Email"
                id="branding-support-email"
                type="email"
                value={draft.support_email ?? ""}
                onChange={(e) => setDraft((d) => ({ ...d, support_email: e.target.value || null }))}
                placeholder="it-help@acme.com"
              />

              {saveError && (
                <p
                  data-agent-id="branding-save-error"
                  className="text-xs"
                  style={{ color: "var(--color-error)" }}
                >
                  {saveError}
                </p>
              )}
            </div>

            <aside>
              <p
                className="mb-4 text-xs font-semibold uppercase tracking-wider"
                style={{ color: "var(--color-text-muted)" }}
              >
                Live Preview
              </p>
              {/* Pinned to the JS colour mirror's literal DARK values, not the
                  admin's own `var(--color-...)` tokens: this card previews the EMPLOYEE app, which never reads
                  `data-theme` and always renders dark by design (tokens.css's
                  own header comment) — an admin viewing this in light theme
                  was instead seeing a light preview of an app that can never
                  actually look like that, and the fixed accent-fill Palette
                  icon measured 2.01:1 once the surrounding card went light.
                  Same "always dark, regardless of the admin's OWN theme"
                  reasoning as PlotlyChart.tsx's own literal-colour import. */}
              <div
                className="flex flex-col items-center justify-center gap-4 border p-6 text-center"
                style={{ background: colors.ink, borderColor: "rgba(255,255,255,0.35)" }}
              >
                {draft.logo_url ? (
                  // biome-ignore lint/performance/noImgElement: dynamic external logo URL
                  <img
                    src={draft.logo_url}
                    alt="Logo"
                    className="h-10 max-w-[160px] object-contain"
                  />
                ) : (
                  <Palette
                    size={40}
                    style={{ color: draft.primary_color ?? colors.warmAuthority }}
                  />
                )}
                <p
                  className="text-lg font-bold"
                  style={{ letterSpacing: "0.12em", color: colors.textPrimary }}
                >
                  {(draft.app_display_name || "App Name").toUpperCase()}
                </p>
                {draft.welcome_message && (
                  <p className="text-center text-sm" style={{ color: colors.textSecondary }}>
                    {draft.welcome_message}
                  </p>
                )}
                <div
                  className="mt-2 px-4 py-2 text-xs font-semibold uppercase tracking-wider"
                  style={{
                    background: draft.primary_color ?? colors.warmAuthority,
                    color: colors.ink,
                  }}
                >
                  Get Started
                </div>
                {draft.support_email && (
                  <p className="text-xs" style={{ color: colors.textMuted }}>
                    Support: {draft.support_email}
                  </p>
                )}
              </div>
              {config && (
                <p className="mt-4 text-xs" style={{ color: "var(--color-text-muted)" }}>
                  Last updated {new Date(config.updated_at).toLocaleDateString()}
                </p>
              )}
            </aside>
          </div>
        </div>
      </div>

      <StickySaveBar dirty={dirty} onCancel={cancel} onSave={save} saving={saving} />
    </div>
  );
}
