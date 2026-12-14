import type { RetryErrors, RetrySettingField } from "@/lib/retrySettings";

/** The model edit band's tabs, in display order. */
export const MODEL_EDITOR_TABS = [
  { key: "general", label: "General" },
  { key: "limits", label: "Limits & cost" },
  { key: "reasoning", label: "Reasoning & inputs" },
  { key: "retries", label: "Retries" },
] as const;

export type ModelEditorTab = (typeof MODEL_EDITOR_TABS)[number]["key"];

/** The `idPrefix` TabStrip builds its ids from: `model-editor-tab-<key>` / `model-editor-panel-<key>`. */
export const MODEL_EDITOR_ID_PREFIX = "model-editor";

/** The tab a validated field lives on: the limits and the thinking budget have
 * their own, every other retry-setting field is a Retries field. */
export function tabOfField(field: RetrySettingField): ModelEditorTab {
  switch (field) {
    case "max_output_tokens":
    case "max_tool_result_chars":
      return "limits";
    case "thinking_budget_tokens":
      return "reasoning";
    default:
      return "retries";
  }
}

/** The tabs that hold an error, in tab order. `generalRequired`: the required
 * name or identifier is missing. */
export function tabsWithErrors(errors: RetryErrors, generalRequired: boolean): Set<ModelEditorTab> {
  const tabs = new Set<ModelEditorTab>();
  if (generalRequired) tabs.add("general");
  for (const field of Object.keys(errors) as RetrySettingField[]) {
    if (errors[field]) tabs.add(tabOfField(field));
  }
  return tabs;
}

/** The first tab (in tab order) that holds an error, or null. */
export function firstTabWithError(tabs: ReadonlySet<ModelEditorTab>): ModelEditorTab | null {
  return MODEL_EDITOR_TABS.find((t) => tabs.has(t.key))?.key ?? null;
}
