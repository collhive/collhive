"use client";

import type { ModelChainResponse, ModelChainUsage } from "@collhive/types";
import { Link2, Loader2, Plus } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { invalidateAllChains } from "@/hooks/useAllChains";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { ChainCard } from "./_components/ChainCard";
import { ChainEditor } from "./_components/ChainEditor";
import { DeleteChainModal } from "./_components/DeleteChainModal";

/**
 * Admin → Providers → Chains: named, ordered lists of
 * models. Any model setting's list may name a chain;
 * it then expands to these models, in this order.
 *
 * Create, rename and member edits are inline (`ChainEditor` in an
 * `InlinePanel` — "New chain" above the list, Edit inside the chain's own
 * card); delete is a yes/no `ConfirmModal`, and an in-use refusal is listed
 * inline on the card. One editor open at a time: opening another (or New
 * chain) while the open one has unsaved changes is refused inline in that
 * editor — "Save or cancel your changes first." — never a silent discard.
 * Every chain write invalidates the page-wide shared chain list
 * (`useAllChains`, what every `ChainSelect` reads).
 */
export function ChainsPageInner() {
  const client = useClient();
  const [chains, setChains] = useState<ModelChainResponse[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  // Which editor is open: "new", a chain id, or none.
  const [editing, setEditing] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [editorError, setEditorError] = useState<string | null>(null);
  const [editorDirty, setEditorDirty] = useState(false);
  const [editorNotice, setEditorNotice] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<ModelChainResponse | null>(null);
  const [refusals, setRefusals] = useState<Record<string, ModelChainUsage[]>>({});

  const load = useCallback(async () => {
    try {
      setChains(await client.admin.listModelChains());
      setLoadError(null);
    } catch (e) {
      setLoadError(apiErrorText(e, "Failed to load chains"));
    }
  }, [client]);

  useEffect(() => {
    load().finally(() => setLoading(false));
  }, [load]);

  // The Admin Assistant's chain tools navigate here on success: a same-route navigate reloads the list. The shared chain list
  // every ChainSelect reads refreshes on the same event by itself
  // (`lib/sharedResource.ts`).
  useAgentNavigateReload(load);

  function openEditor(id: string) {
    if (editing !== null && editing !== id && editorDirty) {
      setEditorNotice("Save or cancel your changes first.");
      return;
    }
    setEditorError(null);
    setEditorNotice(null);
    setEditorDirty(false);
    setEditing(id);
  }

  function closeEditor() {
    const id = editing;
    setEditing(null);
    setEditorError(null);
    setEditorNotice(null);
    setEditorDirty(false);
    // Focus back on whatever opened the editor.
    requestAnimationFrame(() => {
      const opener = id === "new" ? "btn-new-chain" : id ? `chain-edit-${id}` : null;
      if (opener) document.getElementById(opener)?.focus();
    });
  }

  function replaceChain(updated: ModelChainResponse) {
    invalidateAllChains();
    setChains((prev) =>
      [...prev.filter((c) => c.id !== updated.id), updated].sort((a, b) =>
        a.name.localeCompare(b.name)
      )
    );
  }

  async function saveNew(name: string, modelIds: string[]) {
    setSaving(true);
    setEditorError(null);
    try {
      replaceChain(await client.admin.createModelChain({ name, model_ids: modelIds }));
      closeEditor();
    } catch (e) {
      setEditorError(apiErrorText(e, "Failed to create chain"));
    } finally {
      setSaving(false);
    }
  }

  async function saveExisting(chain: ModelChainResponse, name: string, modelIds: string[]) {
    setSaving(true);
    setEditorError(null);
    try {
      let updated = chain;
      if (name !== chain.name) {
        updated = await client.admin.renameModelChain(chain.id, name);
        replaceChain(updated);
      }
      const before = chain.members.map((m) => m.model_id);
      if (JSON.stringify(before) !== JSON.stringify(modelIds)) {
        updated = await client.admin.setModelChainMembers(chain.id, modelIds);
        replaceChain(updated);
      }
      closeEditor();
    } catch (e) {
      setEditorError(apiErrorText(e, "Failed to save chain"));
    } finally {
      setSaving(false);
    }
  }

  function clearRefusal(id: string) {
    setRefusals((prev) => {
      const next = { ...prev };
      delete next[id];
      return next;
    });
  }

  return (
    <div className="flex flex-1 flex-col overflow-y-auto p-4 sm:p-8">
      <div className="mb-8">
        <PageHeader
          title="Model chains"
          description="Named, ordered lists of models. A model setting's list can name a chain, even as its first choice; its models are then tried in this order."
          actions={
            <Btn
              id="btn-new-chain"
              data-agent-id="btn-new-chain"
              icon={<Plus size={13} />}
              onClick={() => openEditor("new")}
              disabled={editing === "new"}
            >
              New chain
            </Btn>
          }
        />
      </div>

      {editing === "new" && (
        <div className="mb-6">
          <ChainEditor
            saving={saving}
            error={editorError}
            notice={editorNotice}
            onDirtyChange={setEditorDirty}
            onCancel={closeEditor}
            onSave={saveNew}
          />
        </div>
      )}

      {loading ? (
        <div className="flex flex-1 items-center justify-center">
          <Loader2
            size={24}
            className="animate-spin"
            style={{ color: "var(--color-text-muted)" }}
          />
        </div>
      ) : loadError ? (
        <p className="text-sm" role="alert" style={{ color: "var(--color-error)" }}>
          {loadError}
        </p>
      ) : chains.length === 0 ? (
        editing !== "new" && (
          <div
            className="flex flex-1 flex-col items-center justify-center gap-3"
            style={{ color: "var(--color-text-muted)" }}
          >
            <Link2 size={36} />
            <p className="text-sm">No chains yet.</p>
          </div>
        )
      ) : (
        <div className="flex max-w-[900px] flex-col gap-4">
          {chains.map((chain) => (
            <ChainCard
              key={chain.id}
              chain={chain}
              editing={editing === chain.id}
              refusal={refusals[chain.id] ?? null}
              onEdit={() => {
                clearRefusal(chain.id);
                openEditor(chain.id);
              }}
              onDelete={() => {
                clearRefusal(chain.id);
                setDeleteTarget(chain);
              }}
              onDismissRefusal={() => clearRefusal(chain.id)}
            >
              {editing === chain.id && (
                <ChainEditor
                  chain={chain}
                  saving={saving}
                  error={editorError}
                  notice={editorNotice}
                  onDirtyChange={setEditorDirty}
                  onCancel={closeEditor}
                  onSave={(name, ids) => saveExisting(chain, name, ids)}
                />
              )}
            </ChainCard>
          ))}
        </div>
      )}

      {deleteTarget && (
        <DeleteChainModal
          chain={deleteTarget}
          onClose={() => setDeleteTarget(null)}
          onDeleted={() => {
            invalidateAllChains();
            setChains((prev) => prev.filter((c) => c.id !== deleteTarget.id));
            if (editing === deleteTarget.id) setEditing(null);
            setDeleteTarget(null);
          }}
          onRefused={(usages) => {
            setRefusals((prev) => ({ ...prev, [deleteTarget.id]: usages }));
            setDeleteTarget(null);
          }}
        />
      )}
    </div>
  );
}
