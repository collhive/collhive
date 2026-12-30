import type { SettingView } from "@collhive/types";

/**
 * Pure helpers behind the Settings card of a workspace or a service: the draft of each ordinary
 * setting, the client check of a value (the server is authoritative:
 * `backend/environments/definition_settings.py`), the patch the card sends and the wording.
 */

export type SettingDeclaration = SettingView["declaration"];

/** What a field holds while it is edited: text for every type except a switch. */
export type SettingDraft = boolean | string;

/** Whether a setting must be set before its tools work (only a text or a secret can be). */
export function isRequired(declaration: SettingDeclaration): boolean {
  return "required" in declaration && declaration.required === true;
}

/** Whether the setting is a secret (write-only). */
export function isSecret(setting: SettingView): boolean {
  return setting.declaration.type === "secret";
}

/** The text a draft starts from: a switch its boolean, a list one item per line, else text. */
export function draftOf(setting: SettingView): SettingDraft {
  const { type } = setting.declaration;
  const value = setting.value;
  if (type === "boolean") return value === true;
  if (type === "list") return Array.isArray(value) ? value.join("\n") : "";
  if (value === null || value === undefined) return "";
  return String(value);
}

/** The items of a list draft: one per line, blank lines dropped. */
export function listItems(draft: string): string[] {
  return draft
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line !== "");
}

/** The value a draft stands for, or `undefined` when it cannot be read (see `draftError`). */
export function draftValue(declaration: SettingDeclaration, draft: SettingDraft): unknown {
  switch (declaration.type) {
    case "boolean":
      return draft === true;
    case "integer": {
      const text = String(draft).trim();
      return /^-?\d+$/.test(text) ? Number(text) : undefined;
    }
    case "number": {
      const text = String(draft).trim();
      if (text === "") return undefined;
      const n = Number(text);
      return Number.isFinite(n) ? n : undefined;
    }
    case "list":
      return listItems(String(draft));
    default:
      return String(draft);
  }
}

/** What is wrong with a draft, in the server's own terms, or `undefined`. */
export function draftError(setting: SettingView, draft: SettingDraft): string | undefined {
  const d = setting.declaration;
  const value = draftValue(d, draft);
  switch (d.type) {
    case "integer":
    case "number": {
      if (value === undefined)
        return `${d.label} must be ${d.type === "integer" ? "a whole number" : "a number"}.`;
      const n = value as number;
      if (d.min !== null && d.min !== undefined && n < d.min)
        return `${d.label} must be at least ${d.min}.`;
      if (d.max !== null && d.max !== undefined && n > d.max)
        return `${d.label} must be at most ${d.max}.`;
      return undefined;
    }
    case "text": {
      const text = String(draft);
      if (d.max_length !== undefined && text.length > d.max_length)
        return `${d.label} is at most ${d.max_length} characters.`;
      return undefined;
    }
    case "list": {
      const items = value as string[];
      if (d.max_items !== undefined && items.length > d.max_items)
        return `${d.label} takes at most ${d.max_items} items.`;
      const longest = d.max_length;
      const long = longest === undefined ? undefined : items.find((item) => item.length > longest);
      if (long !== undefined) return `An item of ${d.label} is at most ${d.max_length} characters.`;
      return undefined;
    }
    default:
      return undefined;
  }
}

/** Whether a draft differs from the value the server last returned. */
export function isEdited(setting: SettingView, draft: SettingDraft): boolean {
  const before = draftOf(setting);
  if (setting.declaration.type === "list") {
    return listItems(String(draft)).join("\n") !== listItems(String(before)).join("\n");
  }
  return draft !== before;
}

/** The `values` of a PATCH: only the settings the admin edited. */
export function buildPatch(
  settings: readonly SettingView[],
  drafts: Readonly<Record<string, SettingDraft>>
): Record<string, unknown> {
  const values: Record<string, unknown> = {};
  for (const setting of settings) {
    if (isSecret(setting)) continue;
    const name = setting.declaration.name;
    const draft = drafts[name];
    if (draft === undefined || !isEdited(setting, draft)) continue;
    values[name] = draftValue(setting.declaration, draft);
  }
  return values;
}

/** The text beside a field: whether it differs from the default. */
export function stateText(setting: SettingView): string {
  if (isSecret(setting)) return setting.is_set ? "Set" : "Not set";
  return setting.changed ? "Changed from the default" : "Default";
}

/** The default of an ordinary setting, as the card shows it. */
export function defaultText(declaration: SettingDeclaration): string | undefined {
  if (declaration.type === "secret") return undefined;
  const value = declaration.default;
  if (declaration.type === "boolean") return value ? "on" : "off";
  if (declaration.type === "list") {
    const items = Array.isArray(value) ? value : [];
    return items.length === 0 ? "empty" : items.join(", ");
  }
  if (value === "" || value === null || value === undefined) return "empty";
  return String(value);
}

export const DAEMON_NOTE =
  "Background processes (daemons) read their values when they start, so they pick up a change in the next session; a Stop does not re-read them. Setting, replacing or clearing a secret ends the workspace's live sessions, so none keeps the old value.";

export const SERVICE_DAEMON_NOTE =
  "Background processes (daemons) read their values when they start, so they pick up a change when the service's container next starts. A daemon never receives a secret setting.";

export const SECRET_WORKSPACE_NOTE =
  "A workspace with a secret setting offers no command tool, no file writing and no saved helpers, so no code written by the assistant runs where a secret is delivered.";
