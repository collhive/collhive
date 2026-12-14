"use client";

import type {
  ProviderKind,
  ProviderKindInfo,
  ProviderPatch,
  ProviderResponse,
} from "@collhive/types";
import { Loader2, Save } from "lucide-react";
import { useEffect, useState } from "react";
import { Input } from "@/app/admin/_components/Input";
import { Select } from "@/app/admin/_components/Select";
import { useClient } from "@/lib/client";

type Drafts = { kind: ProviderKind; name: string; baseUrl: string; orgId: string };

function draftsFrom(p: ProviderResponse): Drafts {
  return { kind: p.kind, name: p.name, baseUrl: p.base_url, orgId: p.org_id ?? "" };
}

/** The fields that differ from the saved provider, and only those — an
 * untouched field is never sent; a cleared Org ID is `null`. Both sides are
 * compared trimmed (a value stored with surrounding whitespace is not an
 * edit), and drafts are sent trimmed — the backend normalises the same way. */
function changedFields(p: ProviderResponse, d: Drafts): ProviderPatch {
  const patch: ProviderPatch = {};
  const name = d.name.trim();
  const baseUrl = d.baseUrl.trim();
  const orgId = d.orgId.trim() || null;
  if (d.kind !== p.kind) patch.kind = d.kind;
  if (name !== p.name.trim()) patch.name = name;
  if (baseUrl !== p.base_url.trim()) patch.base_url = baseUrl;
  if (orgId !== (p.org_id?.trim() || null)) patch.org_id = orgId;
  return patch;
}

/**
 * The selected provider's "Provider" block: Kind, Name, Base
 * URL and Org ID, editable after creation through `PATCH /api/admin/providers/{id}`
 * — inline, with its own Save, the same shape as the Model Discovery URL
 * block below it on `providers/page.tsx` (no dialog).
 *
 * Save stays disabled until a draft differs from the saved provider, and
 * sends only what changed. Name and Base URL must be non-blank — checked on
 * Save, inline, with no request (the create page's rule; it has no shared
 * validator to reuse, its check is inline in `submit()`). A failed save
 * (409 or otherwise) shows its message under the block and keeps the drafts.
 *
 * Kind picks the SDK; changing it is allowed, with a one-line
 * note that the models use the new SDK on their next call. The Base URL
 * help text is the drafted kind's (`kinds`, from `GET
 * /api/admin/providers/kinds`), and so is the Org ID rule: the field shows
 * only for a kind it applies to — or while one is still stored, so it can
 * be cleared. A kind change never rewrites the Base URL.
 *
 * The "run Test" hint after a Base URL change is the parent's
 * (`showTestHint`): it clears once Test has run.
 *
 * The parent renders this with `key={provider.id}`, so selecting another
 * provider starts from fresh drafts; a change to the saved values from
 * outside (a save here, or the page's same-route reload) re-seeds them,
 * the same way `load()` re-seeds the discovery-URL draft.
 */
export function ProviderDetailsFields({
  provider,
  kinds,
  onSaved,
  showTestHint,
}: {
  provider: ProviderResponse;
  /** Every provider kind (`GET /api/admin/providers/kinds`); `null` while loading. */
  kinds: ProviderKindInfo[] | null;
  onSaved: (updated: ProviderResponse, patch: ProviderPatch) => void;
  /** Show the one-line "run Test" hint (set by the parent after a Base URL change). */
  showTestHint: boolean;
}) {
  const client = useClient();
  const [drafts, setDrafts] = useState<Drafts>(() => draftsFrom(provider));
  const [fieldErrors, setFieldErrors] = useState<{ name?: string; baseUrl?: string }>({});
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setDrafts({
      kind: provider.kind,
      name: provider.name,
      baseUrl: provider.base_url,
      orgId: provider.org_id ?? "",
    });
  }, [provider.kind, provider.name, provider.base_url, provider.org_id]);

  const patch = changedFields(provider, drafts);
  const dirty = Object.keys(patch).length > 0;
  const info = kinds?.find((k) => k.kind === drafts.kind);
  const showOrgId = Boolean(info?.org_id_applies || provider.org_id);

  function edit(field: keyof Drafts, value: string) {
    setDrafts((d) => ({ ...d, [field]: value }));
    if (field === "name" || field === "baseUrl") {
      setFieldErrors((e) => ({ ...e, [field]: undefined }));
    }
  }

  async function save() {
    const errors: { name?: string; baseUrl?: string } = {};
    if (!drafts.name.trim()) errors.name = "Name is required.";
    if (!drafts.baseUrl.trim()) errors.baseUrl = "Base URL is required.";
    setFieldErrors(errors);
    if (errors.name || errors.baseUrl || !dirty) return;
    setSaving(true);
    setError(null);
    try {
      const updated = await client.admin.patchProvider(provider.id, patch);
      onSaved(updated, patch);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to save provider");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div
      className="mb-4 border-t pt-4"
      style={{ borderColor: "var(--color-border-dark)" }}
      data-agent-id="provider-details"
    >
      <p
        className="mb-1.5 text-xs font-semibold uppercase tracking-wider"
        style={{ color: "var(--color-text-muted)" }}
      >
        Provider
      </p>
      <div className="flex max-w-[520px] flex-col gap-3">
        <Select
          label="Kind"
          id="provider-kind-select"
          value={drafts.kind}
          onChange={(e) => edit("kind", e.target.value)}
          helper={
            drafts.kind !== provider.kind
              ? `This provider's models use the ${info?.label ?? drafts.kind} SDK on their next call.`
              : undefined
          }
          disabled={saving}
        >
          {(kinds ?? []).map((k) => (
            <option key={k.kind} value={k.kind}>
              {k.label}
            </option>
          ))}
          {!kinds && <option value={drafts.kind}>{drafts.kind}</option>}
        </Select>
        <Input
          label="Name"
          id="provider-name-input"
          value={drafts.name}
          onChange={(e) => edit("name", e.target.value)}
          error={fieldErrors.name}
          disabled={saving}
        />
        <Input
          label="Base URL"
          id="provider-base-url-input"
          className="font-mono"
          value={drafts.baseUrl}
          onChange={(e) => edit("baseUrl", e.target.value)}
          error={fieldErrors.baseUrl}
          helper={info?.base_url_help}
          disabled={saving}
        />
        {showOrgId && (
          <Input
            label="Org ID (optional)"
            id="provider-org-id-input"
            value={drafts.orgId}
            onChange={(e) => edit("orgId", e.target.value)}
            disabled={saving}
          />
        )}
        <div className="flex justify-end">
          <button
            type="button"
            data-agent-id="btn-save-provider-details"
            onClick={save}
            disabled={saving || !dirty}
            className="flex items-center gap-1.5 border px-3 py-2 text-xs font-semibold uppercase tracking-wider transition-opacity disabled:opacity-40"
            style={{
              border: "1px solid var(--color-border-dark)",
              color: "var(--color-text-secondary)",
            }}
          >
            {saving ? <Loader2 size={12} className="animate-spin" /> : <Save size={12} />}
            Save
          </button>
        </div>
      </div>
      {error && (
        <p
          data-agent-id="provider-details-error"
          className="mt-1 text-xs"
          style={{ color: "var(--color-error)" }}
        >
          {error}
        </p>
      )}
      {showTestHint && !error && (
        <p
          data-agent-id="provider-details-test-hint"
          className="mt-1 text-xs"
          style={{ color: "var(--color-text-muted)" }}
        >
          Base URL changed — run Test to check the provider is still reachable.
        </p>
      )}
    </div>
  );
}
