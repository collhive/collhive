/** The tabs of System; the address's `?tab=` names one. */
export const SYSTEM_TAB_IDS = [
  "platform",
  "identity-sso",
  "chat-data",
  "definition-sources",
  "sandbox-runners",
] as const;
export type TabId = (typeof SYSTEM_TAB_IDS)[number];

/** The tab an address names (`?tab=`), or null for a missing or unknown value. */
export function tabFromParam(value: string | null): TabId | null {
  return SYSTEM_TAB_IDS.find((id) => id === value) ?? null;
}
