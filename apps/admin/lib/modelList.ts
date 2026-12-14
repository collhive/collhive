import type { ModelListEntry, ModelSettingError } from "@collhive/types";

/**
 * Pure helpers behind the shared `ModelSetting` / `ModelListEditor` (one
 * list per setting — the reuse requirement: every page with a model setting maps its own list field
 * through these, none re-implements them).
 *
 * A model setting is ONE ordered list whose entries are each a model or a
 * chain; entry 1 is the first choice. **Refusals are mapped by code, never
 * by text**. The server refuses a model setting
 * with a 422 whose `detail` is a `ModelSettingError` — `{code, setting,
 * message}`, `setting` naming the owner's list field (`models` on a persona
 * and a skill, `<setting>_models` on the system config). The admin words
 * each code once, here (`SETTING_RULE_TEXT`), for both the server's refusal
 * and the pre-save hint (`modelListProblem`, the same rules checked before
 * Save).
 */

export type ModelSettingErrorCode = ModelSettingError["code"];

/** The one wording of each refusal code in the admin. */
export const SETTING_RULE_TEXT: Record<ModelSettingErrorCode, string> = {
  empty_list: "This setting needs at least one model.",
  duplicate_model: "A model may appear only once in a list.",
  duplicate_chain: "A chain may appear only once in a list.",
  unknown_model: "A chosen model no longer exists — reload the page and pick again.",
  unknown_chain: "A chosen chain no longer exists — reload the page and pick again.",
};

/** From this many models to try (a chain counts its members, each model
 * once) the editor shows the long-list hint. The design sets no
 * cap — this is a hint, never a limit. */
export const LONG_MODEL_LIST_AT = 5;

/** A row the admin has added but not filled in yet (`{model_id: ""}` or
 * `{chain_id: ""}`). The editor shows it; a save leaves it out. */
export function isBlankEntry(entry: ModelListEntry): boolean {
  return "model_id" in entry ? !entry.model_id : !entry.chain_id;
}

/** The list a page sends: every filled-in entry, in order. */
export function completeEntries(entries: readonly ModelListEntry[]): ModelListEntry[] {
  return entries.filter((e) => !isBlankEntry(e));
}

/** Whether two lists save the same thing (blank rows ignored, order kept). */
export function entriesEqual(a: readonly ModelListEntry[], b: readonly ModelListEntry[]): boolean {
  return JSON.stringify(completeEntries(a)) === JSON.stringify(completeEntries(b));
}

/** The first rule a list breaks, as the server's code, or null — the same
 * rules, in the same order, as the server's own check. `required`: the
 * setting must have a model (a persona). */
export function modelListProblem(
  entries: readonly ModelListEntry[],
  { required = false }: { required?: boolean } = {}
): ModelSettingErrorCode | null {
  const list = completeEntries(entries);
  const models = list.flatMap((e) => ("model_id" in e ? [e.model_id] : []));
  const chains = list.flatMap((e) => ("chain_id" in e ? [e.chain_id] : []));
  if (required && list.length === 0) return "empty_list";
  if (new Set(models).size !== models.length) return "duplicate_model";
  if (new Set(chains).size !== chains.length) return "duplicate_chain";
  return null;
}

/** The model-setting refusal carried by a failed save — a 422 whose
 * `detail` is a `ModelSettingError` with a known code — or null for
 * anything else (a plain-message 422, a 409 name clash, a network
 * failure, …). */
export function modelSettingErrorOf(e: unknown): ModelSettingError | null {
  if (!e || typeof e !== "object") return null;
  const { status, detail } = e as { status?: unknown; detail?: unknown };
  if (status !== 422 || !detail || typeof detail !== "object") return null;
  const code = (detail as { code?: unknown }).code;
  if (typeof code !== "string" || !(code in SETTING_RULE_TEXT)) return null;
  return detail as ModelSettingError;
}
