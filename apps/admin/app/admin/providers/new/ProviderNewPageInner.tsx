"use client";

import { ApiError } from "@collhive/api-client";
import type { ProviderCreate, ProviderKind } from "@collhive/types";
import { Check, ChevronDown, ChevronRight, Cpu, Eye, EyeOff, KeyRound, Layers } from "lucide-react";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { invalidateAllModels } from "@/hooks/useAllModels";
import { useClient } from "@/lib/client";
import { Btn } from "../../_components/Btn";
import { Card } from "../../_components/Card";
import { Field } from "../../_components/Field";
import { fieldControlStyle } from "../../_components/fieldControlStyle";
import { Input } from "../../_components/Input";
import { PageHeader } from "../../_components/PageHeader";
import { Select } from "../../_components/Select";
import { discoveryUrlFor, kindFromName, useProviderKinds } from "../_components/providerKinds";

/**
 * `/admin/providers/new` (migrated off `AddProviderModal`'s
 * form dialog): a
 * full route page, two columns (the form on the left, a plain "after you add
 * this provider" card on the right), a bottom save bar
 * (hand-rolled, not the `StickySaveBar` primitive — mirrors
 * `UserNewPageInner`'s own reasoning: this is a create page, always
 * submittable, validated on click, not an edit page gated on dirty state).
 * Nothing is written until Add Provider is pressed.
 *
 * The Kind select comes first — it picks the SDK (and so the
 * default Base URL, auth header and model names); the name is a free label.
 * Labels and per-kind rules come from `GET /api/admin/providers/kinds`. The
 * kind follows the typed name (migration 0113's rule, `kindFromName`) until
 * the admin picks one. A kind change prefills Base URL with the kind's SDK
 * default only while the field is empty or still holds the previous
 * prefill — never over text the admin typed. Org ID shows only for kinds
 * where it applies; the Model Discovery URL sits behind "Advanced", with
 * the kind's default (`discoveryUrlFor`) as its placeholder.
 */
export function ProviderNewPageInner() {
  const client = useClient();
  const router = useRouter();
  const [form, setForm] = useState<Partial<ProviderCreate>>({});
  const { kinds } = useProviderKinds();
  // The kind follows the typed name (migration 0113's rule) until the admin
  // picks one; after that the name never changes it.
  const [pickedKind, setPickedKind] = useState<ProviderKind | null>(null);
  const kind = pickedKind ?? kindFromName(form.name ?? "");
  const info = kinds?.find((k) => k.kind === kind);
  // The value the last prefill wrote into Base URL; while the field still
  // holds exactly that, it is ours to replace on the next kind change.
  const [prefilled, setPrefilled] = useState<string | null>(null);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const baseUrl = form.base_url ?? "";

  // biome-ignore lint/correctness/useExhaustiveDependencies: re-run on a kind change only — never on a Base URL keystroke.
  useEffect(() => {
    if (!info) return;
    if (baseUrl !== "" && baseUrl !== prefilled) return; // typed text: never overwritten
    const next = info.default_base_url ?? "";
    setForm((f) => ({ ...f, base_url: next }));
    setPrefilled(next || null);
  }, [info]);
  // Restored product behaviour — the
  // retired `AddProviderModal` had a show/hide toggle on the API Key
  // field; the design does not draw one, but it is a real, pre-existing
  // affordance this route must not silently drop.
  const [showKey, setShowKey] = useState(false);
  const [keyFocused, setKeyFocused] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  function cancel() {
    router.push("/admin/providers");
  }

  async function submit() {
    if (!form.name?.trim() || !form.api_key) {
      setError("Name and API key are required.");
      return;
    }
    if (info?.base_url_required && !baseUrl.trim()) {
      setError(`Base URL is required for ${info.label}.`);
      return;
    }
    setSaving(true);
    setError(null);
    try {
      await client.admin.createProvider({
        ...(form as ProviderCreate),
        kind,
        // Org ID is an OpenAI concept: never sent for a kind it does not apply to.
        org_id: info?.org_id_applies ? form.org_id : undefined,
      });
      // The shared picker list now misses a provider.
      invalidateAllModels();
      router.push("/admin/providers");
    } catch (e) {
      if (e instanceof ApiError) {
        setError(e.message || "Failed to add provider");
      } else {
        setError(e instanceof Error ? e.message : "Failed to add provider");
      }
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="flex flex-1 flex-col overflow-hidden">
      <div className="flex-1 overflow-y-auto p-4 sm:p-8">
        <PageHeader title="Add Provider" />

        <div className="grid max-w-[1180px] grid-cols-2 gap-8">
          <div className="flex flex-col gap-4">
            <Select
              label="Kind"
              id="form-provider-kind"
              value={kind}
              onChange={(e) => setPickedKind(e.target.value as ProviderKind)}
            >
              {(kinds ?? []).map((k) => (
                <option key={k.kind} value={k.kind}>
                  {k.label}
                </option>
              ))}
              {!kinds && <option value={kind}>{kind}</option>}
            </Select>
            <Input
              label="Name"
              id="form-provider-name"
              value={form.name ?? ""}
              onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
              placeholder="Anthropic"
              autoFocus
            />
            <Input
              label="Base URL"
              id="form-provider-base-url"
              className="font-mono"
              value={baseUrl}
              onChange={(e) => setForm((f) => ({ ...f, base_url: e.target.value }))}
              placeholder={info?.base_url_required ? "Required for this kind" : ""}
              helper={info?.base_url_help}
            />
            {info?.org_id_applies && (
              <Input
                label="Org ID (optional)"
                id="form-provider-org-id"
                value={form.org_id ?? ""}
                onChange={(e) => setForm((f) => ({ ...f, org_id: e.target.value || undefined }))}
              />
            )}
            <Field
              label="API Key"
              id="form-provider-api-key"
              helper="Stored encrypted. Never returned after saving."
            >
              <div className="relative">
                <input
                  id="form-provider-api-key"
                  data-agent-id="form-provider-api-key"
                  type={showKey ? "text" : "password"}
                  value={form.api_key ?? ""}
                  onChange={(e) => setForm((f) => ({ ...f, api_key: e.target.value }))}
                  onFocus={() => setKeyFocused(true)}
                  onBlur={() => setKeyFocused(false)}
                  placeholder="sk-ant-…"
                  style={{ ...fieldControlStyle({ focused: keyFocused }), paddingRight: 36 }}
                />
                <button
                  type="button"
                  onClick={() => setShowKey((v) => !v)}
                  aria-label={showKey ? "Hide API key" : "Show API key"}
                  className="absolute right-2.5 top-1/2 -translate-y-1/2"
                  style={{ color: "var(--color-text-muted)" }}
                >
                  {showKey ? <EyeOff size={14} /> : <Eye size={14} />}
                </button>
              </div>
            </Field>
            <div>
              <button
                type="button"
                data-agent-id="btn-provider-advanced"
                aria-expanded={advancedOpen}
                onClick={() => setAdvancedOpen((v) => !v)}
                className="flex items-center gap-1 text-xs font-semibold uppercase tracking-wider"
                style={{ color: "var(--color-text-muted)" }}
              >
                {advancedOpen ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                Advanced
              </button>
              {advancedOpen && (
                <div className="mt-3">
                  <Input
                    label="Model Discovery URL (optional)"
                    id="form-provider-discovery-url"
                    className="font-mono"
                    value={form.model_discovery_url ?? ""}
                    onChange={(e) =>
                      setForm((f) => ({ ...f, model_discovery_url: e.target.value || undefined }))
                    }
                    placeholder={discoveryUrlFor(info, baseUrl) ?? ""}
                    helper={
                      info && !info.discovery_available
                        ? `${info.label} has no default model list — set one to use Discover.`
                        : "Leave blank to use the default shown."
                    }
                  />
                </div>
              )}
            </div>
            {error && (
              <p
                data-agent-id="form-provider-new-error"
                className="text-xs"
                style={{ color: "var(--color-error)" }}
              >
                {error}
              </p>
            )}
          </div>

          <Card header={{ title: "After you add this provider" }}>
            <div className="flex flex-col">
              {[
                {
                  icon: <Cpu size={14} />,
                  title: "Appears in the provider list",
                  sub: "Card shows Connected once the key validates",
                },
                {
                  icon: <Layers size={14} />,
                  title: "Add its models next",
                  sub: "Each with a display name, context and cost",
                },
                {
                  icon: <KeyRound size={14} />,
                  title: "Key stays changeable",
                  sub: "Masked behind “Change” on the provider's own page",
                },
              ].map((row, i) => (
                <div
                  key={row.title}
                  className="flex items-start gap-3 py-2.5"
                  style={{
                    borderBottom: i < 2 ? "1px solid var(--color-border-dark)" : "none",
                    color: "var(--color-text-secondary)",
                  }}
                >
                  <span className="mt-0.5 shrink-0">{row.icon}</span>
                  <span className="text-[13px]" style={{ color: "var(--color-text-primary)" }}>
                    {row.title}
                    <div className="mt-0.5 text-xs" style={{ color: "var(--color-text-muted)" }}>
                      {row.sub}
                    </div>
                  </span>
                </div>
              ))}
            </div>
          </Card>
        </div>
      </div>

      <section
        aria-label="Save bar"
        className="flex shrink-0 items-center justify-end gap-3 px-8 py-4"
        style={{
          borderTop: "1px solid var(--color-border-dark)",
          background: "var(--color-surface)",
        }}
      >
        <span className="mr-auto text-[11px]" style={{ color: "var(--color-text-muted)" }}>
          Nothing is created until you press Add Provider.
        </span>
        <Btn variant="ghost" onClick={cancel} disabled={saving}>
          Cancel
        </Btn>
        <Btn variant="primary" onClick={submit} disabled={saving} icon={<Check size={13} />}>
          {saving ? "Adding…" : "Add Provider"}
        </Btn>
      </section>
    </div>
  );
}
