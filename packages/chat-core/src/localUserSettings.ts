const STORAGE_KEY = "collhive.user-settings";

export type LocalUserSettings = {
  detailedView?: boolean;
  sidebarCollapsed?: boolean;
  /**
   * The delivery-thread strip's collapse, one choice for every automation chat on
   * this device. Absent = no choice yet (the strip follows the window width).
   */
  deliveryStripCollapsed?: boolean;
  debugView?: boolean;
  /** Workforce persona cards whose Tools list the viewer expanded, by persona id. */
  expandedPersonaTools?: Record<string, boolean>;
  /**
   * The Recent conversations / Automations / Skills sections of a Workforce
   * persona card, by persona id. Only a choice that differs from
   * `PERSONA_CARD_SECTION_DEFAULTS` is stored (`true` = expanded); a section
   * with no entry is at its default.
   */
  personaCardSections?: Record<string, Partial<Record<PersonaCardSection, boolean>>>;
  /**
   * The composer's unsent text by user id, then conversation id; `NEW_CHAT_COMPOSER_KEY` holds text left in New chat. An entry
   * exists only while its text is non-empty. Plain text in this browser's
   * local storage; cleared for the user at sign-out.
   */
  composerText?: Record<string, Record<string, string>>;
  /**
   * The conversation each user was last in on this device, by user id: a conversation id, or `NEW_CHAT_REMEMBERED` for a blank New chat.
   * Cleared for the user at sign-out.
   */
  lastConversation?: Record<string, string>;
};

/** The collapsible sections of a Workforce persona card that remember their state. */
export type PersonaCardSection = "recent" | "automations" | "skills";

/** Whether each section starts expanded (the card's four toggles). */
export const PERSONA_CARD_SECTION_DEFAULTS: Record<PersonaCardSection, boolean> = {
  recent: true,
  automations: true,
  skills: true,
};

/** Whether a persona card section is expanded; unreadable or absent means its default. */
export function getPersonaCardSection(personaId: string, section: PersonaCardSection): boolean {
  const all = read().personaCardSections;
  const mine = typeof all === "object" && all !== null ? all[personaId] : undefined;
  const value = typeof mine === "object" && mine !== null ? mine[section] : undefined;
  return typeof value === "boolean" ? value : PERSONA_CARD_SECTION_DEFAULTS[section];
}

/** Remember a section's state for a persona; only a change from the default is stored. */
export function setPersonaCardSection(
  personaId: string,
  section: PersonaCardSection,
  expanded: boolean
): void {
  const stored = read().personaCardSections;
  const all = typeof stored === "object" && stored !== null ? { ...stored } : {};
  const prior = all[personaId];
  const mine = typeof prior === "object" && prior !== null ? { ...prior } : {};
  if (expanded === PERSONA_CARD_SECTION_DEFAULTS[section]) delete mine[section];
  else mine[section] = expanded;
  if (Object.keys(mine).length === 0) delete all[personaId];
  else all[personaId] = mine;
  write({ ...read(), personaCardSections: Object.keys(all).length === 0 ? undefined : all });
}

/** Whether the viewer collapsed the delivery-thread strip; undefined when they have not chosen. */
export function getDeliveryStripCollapsed(): boolean | undefined {
  const v = read().deliveryStripCollapsed;
  return typeof v === "boolean" ? v : undefined;
}

/** Remember the viewer's choice for the delivery-thread strip, for every automation chat here. */
export function setDeliveryStripCollapsed(collapsed: boolean): void {
  write({ ...read(), deliveryStripCollapsed: collapsed });
}

/** The `composerText` key for New chat (no conversation yet). */
export const NEW_CHAT_COMPOSER_KEY = "__new_chat__";

function read(): LocalUserSettings {
  if (typeof window === "undefined") return {};
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return typeof parsed === "object" && parsed !== null ? parsed : {};
  } catch {
    return {};
  }
}

function write(s: LocalUserSettings): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(s));
  } catch {
    // quota / disabled — silent fall-through
  }
}

export function getSetting<K extends keyof LocalUserSettings>(key: K): LocalUserSettings[K] {
  return read()[key];
}

export function setSetting<K extends keyof LocalUserSettings>(
  key: K,
  value: LocalUserSettings[K]
): void {
  write({ ...read(), [key]: value });
}

export function clearSetting<K extends keyof LocalUserSettings>(key: K): void {
  const cur = read();
  delete cur[key];
  write(cur);
}

function composerKey(conversationId: string | null | undefined): string {
  return conversationId ?? NEW_CHAT_COMPOSER_KEY;
}

// The signed-in user whose entries the composer functions read and write
// (set by the chat engine once /api/me answers). Until it is known nothing is
// kept or read, so one user's text can never show for another on a shared
// browser.
let composerUserId: string | null = null;

/** Name the signed-in user (null = unknown); their entries are the ones kept. */
export function setComposerUser(userId: string | null): void {
  composerUserId = userId;
}

type ComposerStore = Record<string, Record<string, string>>;

// The text for this session where storage cannot hold it: no localStorage at
// all (React Native), or a write that failed (quota). Authoritative only while
// `memoryWins` - after the first failed write until the next successful one.
let memoryComposerText: ComposerStore = {};
let memoryWins = false;

function storageAvailable(): boolean {
  try {
    return typeof window !== "undefined" && typeof window.localStorage !== "undefined";
  } catch {
    return false;
  }
}

function readStore(): ComposerStore {
  if (memoryWins || !storageAvailable()) return memoryComposerText;
  const store = read().composerText;
  return typeof store === "object" && store !== null ? store : {};
}

function writeStore(store: ComposerStore): void {
  memoryComposerText = store;
  if (!storageAvailable()) return;
  try {
    if (Object.keys(store).length === 0) {
      const cur = read();
      cur.composerText = undefined;
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(cur));
    } else {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify({ ...read(), composerText: store }));
    }
    memoryWins = false;
  } catch {
    // quota / disabled: the text stays in memory for this session
    memoryWins = true;
  }
}

function userEntries(store: ComposerStore): Record<string, string> {
  const mine = composerUserId === null ? undefined : store[composerUserId];
  return typeof mine === "object" && mine !== null ? mine : {};
}

/** The unsent composer text kept for a conversation (null = New chat); "" when none. */
export function getComposerText(conversationId: string | null | undefined): string {
  const v = userEntries(readStore())[composerKey(conversationId)];
  return typeof v === "string" ? v : "";
}

/** Keep the composer text for a conversation; empty text removes the entry. */
export function setComposerText(conversationId: string | null | undefined, text: string): void {
  if (composerUserId === null) return;
  const key = composerKey(conversationId);
  const store = { ...readStore() };
  const mine = { ...userEntries(store) };
  if (text === "") {
    if (!(key in mine)) return;
    delete mine[key];
  } else {
    if (mine[key] === text) return;
    mine[key] = text;
  }
  if (Object.keys(mine).length === 0) delete store[composerUserId];
  else store[composerUserId] = mine;
  writeStore(store);
}

/** Drop a conversation's entry (it was deleted). */
export function dropComposerText(conversationId: string): void {
  setComposerText(conversationId, "");
}

/** Sign-out: forget the signed-in user's kept text, here and in memory. */
export function clearComposerTexts(): void {
  if (composerUserId === null) return;
  const store = { ...readStore() };
  if (!(composerUserId in store)) return;
  delete store[composerUserId];
  writeStore(store);
}

/** The stored value for "the user was in a blank New chat". */
export const NEW_CHAT_REMEMBERED = "__new_chat__";

/** What this device remembers of the user's last conversation; null when nothing. */
export function getLastConversation(userId: string): string | null {
  const all = read().lastConversation;
  const v = typeof all === "object" && all !== null ? all[userId] : undefined;
  return typeof v === "string" && v !== "" ? v : null;
}

/** Remember the user's last conversation (a value or `NEW_CHAT_REMEMBERED`); null forgets it. */
export function setLastConversation(userId: string, value: string | null): void {
  const stored = read().lastConversation;
  const all = typeof stored === "object" && stored !== null ? { ...stored } : {};
  if (value === null) {
    if (!(userId in all)) return;
    delete all[userId];
  } else {
    if (all[userId] === value) return;
    all[userId] = value;
  }
  write({ ...read(), lastConversation: Object.keys(all).length === 0 ? undefined : all });
}
