"use client";

// Config editor for a `condition` block. The
// permissive default (the seeded "If / Else" block) has NO fixed config —
// `left_ref`/`operator`/`right` are all bound by the USER at compose time via
// the block's `parameter_schema` (rendered below by the existing
// `ParameterSchemaBuilder`), which is why there is nothing to type into a
// config editor here.
//
// The "restricted variant" (a condition block that fixes some of
// those values instead of leaving them all user-editable) is authored by
// editing the Parameter Schema fields directly — e.g. dropping the
// `operator`/`right` rows so a compose-time user only ever supplies
// `left_ref`. There is no separate config UI for that today: the engine
// evaluates a condition step purely from its resolved `params`
// (`graph_runner.py::_evaluate_predicate`/`_resolve_condition`) and never
// reads `block.config` for this kind (unlike `ai_step`'s `prompt_template`
// or `for_each`'s `default_item_cap` — see ForEachConfigFields), so this
// component intentionally renders no config fields at all.
import { Sparkles } from "lucide-react";

const labelStyle = { color: "var(--color-text-muted)" };

export function ConditionConfigExplainer({
  onUsePermissiveTemplate,
}: {
  onUsePermissiveTemplate: () => void;
}) {
  return (
    <div
      className="space-y-2 rounded-none border p-3 text-xs"
      style={{ borderColor: "var(--color-border-dark)", color: "var(--color-text-secondary)" }}
    >
      <p style={labelStyle}>
        This block has no fixed config — the user binds value/operator/threshold themselves when
        composing an automation, via the Parameter Schema fields below. To author a restricted
        variant (e.g. fixing the operator or threshold so a user only ever supplies a value), edit
        the Parameter Schema fields directly.
      </p>
      <button
        type="button"
        onClick={onUsePermissiveTemplate}
        data-agent-id="btn-condition-permissive-template"
        className="flex items-center gap-1 rounded-none px-2 py-1 text-xs transition-colors"
        style={{
          background: "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)",
          color: "var(--color-accent-text)",
        }}
      >
        <Sparkles size={11} /> Start from the permissive template
      </button>
    </div>
  );
}
