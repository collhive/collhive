"use client";

import type { ModelListEntry } from "@collhive/types";
import { type ModelSettingErrorCode, modelListProblem, SETTING_RULE_TEXT } from "@/lib/modelList";
import { ModelListEditor } from "./ModelListEditor";

/**
 * ModelSetting — every model setting in the admin (the
 * reuse requirement; ONE list per setting): a labelled
 * `<fieldset>` around one `ModelListEditor` — the ordered list whose first
 * entry is the first choice. Admin → Models (a tab each for the Supervisor,
 * the Admin Assistant, the title generator and the guard), the persona
 * editor, persona-new and the skill form's model override all render this —
 * no page builds its own list.
 *
 * - **Controlled:** `value` (the entries) in, the whole new list out through
 *   `onChange`. Each page maps its own list field onto it (`models` on a
 *   persona and a skill, `<setting>_models` on the system config) and sends
 *   `completeEntries(value)`.
 * - **One problem line, inline under the setting**, worded by code
 *   (`SETTING_RULE_TEXT`): the server's refusal of this setting on the last
 *   save when the page passes its code as `error`
 *   (`modelSettingErrorOf(e).code`, attributed by the refusal's `setting`)
 *   — an `alert`, in the error colour; else, as a pre-save hint, the first
 *   rule the current value breaks (`modelListProblem`: an entry listed
 *   twice, and — when `required` — an empty list) — a polite `status` in the
 *   warning colour, since nothing failed yet (`alert` is
 *   kept for the server's refusal).
 */
export function ModelSetting({
  id,
  label,
  value,
  onChange,
  required = false,
  description,
  emptyMessage,
  error,
  disabled = false,
}: {
  /** The list's id prefix; the rows' ids derive from it. */
  id: string;
  /** The setting's name, e.g. "Supervisor Model" — names the fieldset and the list. */
  label: string;
  value: ModelListEntry[];
  onChange: (value: ModelListEntry[]) => void;
  /** The setting must have a model (a persona): an empty list is flagged. */
  required?: boolean;
  /** One line above the list: what the setting is for. */
  description?: React.ReactNode;
  /** What an empty list means for this setting. */
  emptyMessage?: string;
  /** The code of the server's refusal of this setting on the last save. */
  error?: ModelSettingErrorCode | null;
  disabled?: boolean;
}) {
  const hint = error ? null : modelListProblem(value, { required });
  return (
    <fieldset
      aria-label={`${label} setting`}
      className="m-0 flex min-w-0 flex-col gap-3 border-0 p-0"
      data-agent-id={`${id}-setting`}
    >
      <div className="space-y-1">
        <p
          className="text-[11px] font-semibold uppercase tracking-wider"
          style={{ color: "var(--color-text-secondary)" }}
        >
          {label}
        </p>
        {description && (
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            {description}
          </p>
        )}
      </div>
      <ModelListEditor
        id={id}
        label={`${label} list`}
        entries={value}
        onChange={onChange}
        emptyMessage={emptyMessage}
        disabled={disabled}
      />
      {error && (
        <p
          role="alert"
          data-testid={`${id}-problem`}
          className="text-xs"
          style={{ color: "var(--color-error)" }}
        >
          {SETTING_RULE_TEXT[error]}
        </p>
      )}
      <p
        role="status"
        data-testid={`${id}-hint`}
        className="text-xs empty:hidden"
        style={{ color: "var(--color-warning)" }}
      >
        {hint ? SETTING_RULE_TEXT[hint] : ""}
      </p>
    </fieldset>
  );
}
