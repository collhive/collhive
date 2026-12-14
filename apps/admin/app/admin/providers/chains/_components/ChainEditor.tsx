"use client";

import type { ModelChainResponse } from "@collhive/types";
import { useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { InlinePanel } from "@/app/admin/_components/InlinePanel";
import { Input } from "@/app/admin/_components/Input";
import { ModelSelect } from "@/app/admin/_components/ModelSelect";
import { OrderedListEditor } from "@/app/admin/_components/OrderedListEditor";
import { useAllModels } from "@/hooks/useAllModels";

interface MemberDraft {
  /** Stable across reorders — never the model id (a row can be blank). */
  key: string;
  modelId: string;
}

let draftCounter = 0;
function newDraft(modelId = ""): MemberDraft {
  draftCounter += 1;
  return { key: `member-${draftCounter}`, modelId };
}

/**
 * The inline create/edit form for one chain: a name
 * and the ordered member list on the shared `OrderedListEditor`, one
 * shared `ModelSelect` per row. Inline (an `InlinePanel`), never a dialog —
 * the admin no-modal rule for typed input.
 *
 * Client-side checks mirror the service's so Save is only offered for a
 * list the backend will accept: a name, at least one member, no blank row,
 * no model twice. A disabled model may be chosen (the chain is a
 * definition; it is skipped at runtime and flagged on the card).
 *
 * `onSave` receives the trimmed name and the model ids in order; the page
 * decides which calls that means (create, rename, set members). A save
 * error (e.g. a taken name) is passed back in `error`.
 */
export function ChainEditor({
  chain,
  saving,
  error,
  notice,
  onDirtyChange,
  onCancel,
  onSave,
}: {
  /** The chain being edited; omit to create a new one. */
  chain?: ModelChainResponse;
  saving: boolean;
  error: string | null;
  /** A page-level refusal to show here, e.g. "Save or cancel your changes
   * first." when another editor was asked for while this one is dirty. */
  notice?: string | null;
  /** Reports whether the form has unsaved changes. */
  onDirtyChange?: (dirty: boolean) => void;
  onCancel: () => void;
  onSave: (name: string, modelIds: string[]) => void;
}) {
  const [name, setName] = useState(chain?.name ?? "");
  const [members, setMembers] = useState<MemberDraft[]>(() =>
    chain && chain.members.length > 0
      ? chain.members.map((m) => newDraft(m.model_id))
      : [newDraft()]
  );
  const { options } = useAllModels();
  const labelOf = (modelId: string) => options.find((o) => o.id === modelId)?.label;

  const ids = members.map((m) => m.modelId);
  const blankRow = ids.some((id) => !id);
  const duplicate = new Set(ids).size !== ids.length && !blankRow;
  const original = chain ? chain.members.map((m) => m.model_id) : [];
  const dirty =
    name.trim() !== (chain?.name ?? "") || JSON.stringify(ids) !== JSON.stringify(original);
  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty, onDirtyChange]);
  const problem = !name.trim()
    ? "Give the chain a name."
    : members.length === 0
      ? "A chain needs at least one model."
      : blankRow
        ? "Choose a model in every row."
        : duplicate
          ? "A model may appear only once in a chain."
          : null;

  return (
    <InlinePanel
      title={chain ? `Edit ${chain.name}` : "New chain"}
      onClose={onCancel}
      dirty={dirty}
    >
      <div className="flex max-w-[640px] flex-col gap-4">
        <Input
          label="Name"
          id={chain ? `chain-name-${chain.id}` : "chain-name-new"}
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder="e.g. EU only"
          disabled={saving}
        />
        <div>
          <p
            className="mb-1.5 text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
          >
            Models, in the order they are tried
          </p>
          <OrderedListEditor
            aria-label="Chain models"
            items={members}
            onChange={setMembers}
            getKey={(m) => m.key}
            itemLabel={(m, i) => labelOf(m.modelId) ?? `model ${i + 1}`}
            createItem={() => newDraft()}
            addLabel="Add model"
            minItems={1}
            disabled={saving}
            renderItem={(m, i) => (
              <ModelSelect
                id={`chain-member-${m.key}`}
                label={`Model ${i + 1}`}
                value={m.modelId}
                onChange={(modelId) =>
                  setMembers((prev) => prev.map((x) => (x.key === m.key ? { ...x, modelId } : x)))
                }
                // A model already in the chain is not offered again.
                excludeIds={members
                  .filter((x) => x.key !== m.key && x.modelId)
                  .map((x) => x.modelId)}
              />
            )}
          />
        </div>
        {notice && (
          <p className="text-xs" role="alert" style={{ color: "var(--color-warning)" }}>
            {notice}
          </p>
        )}
        {(error || (dirty && problem)) && (
          <p className="text-xs" role="alert" style={{ color: "var(--color-error)" }}>
            {error ?? problem}
          </p>
        )}
        <div className="flex gap-2">
          <Btn variant="ghost" size="sm" onClick={onCancel} disabled={saving}>
            Cancel
          </Btn>
          <Btn
            variant="primary"
            size="sm"
            onClick={() => onSave(name.trim(), ids)}
            disabled={saving || !dirty || problem !== null}
          >
            {saving ? "Saving…" : chain ? "Save" : "Create chain"}
          </Btn>
        </div>
      </div>
    </InlinePanel>
  );
}
