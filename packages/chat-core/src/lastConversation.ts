// The conversation the user was last in, kept per device so a
// reload reopens it. Web and Electron keep it in the local user settings;
// a platform without local storage (mobile) supplies the two adapter methods.
// Nothing is read or written until the user is known.

import type { PlatformAdapter } from "./adapter";
import { getLastConversation, NEW_CHAT_REMEMBERED, setLastConversation } from "./localUserSettings";

export { NEW_CHAT_REMEMBERED };

type Adapter = Pick<PlatformAdapter, "getLastConversationId" | "setLastConversationId">;

/** What was remembered: a conversation id, `NEW_CHAT_REMEMBERED`, or null for nothing. */
export async function readLastConversation(
  adapter: Adapter,
  userId: string | null
): Promise<string | null> {
  if (userId === null) return null;
  if (adapter.getLastConversationId) {
    try {
      return (await adapter.getLastConversationId(userId)) ?? null;
    } catch {
      return null;
    }
  }
  return getLastConversation(userId);
}

/** Remember the open conversation (null = a blank New chat). */
export function rememberLastConversation(
  adapter: Adapter,
  userId: string | null,
  conversationId: string | null
): void {
  writeLastConversation(adapter, userId, conversationId ?? NEW_CHAT_REMEMBERED);
}

/** Forget what was remembered (a stale id, or sign-out). */
export function forgetLastConversation(adapter: Adapter, userId: string | null): void {
  writeLastConversation(adapter, userId, null);
}

function writeLastConversation(adapter: Adapter, userId: string | null, value: string | null) {
  if (userId === null) return;
  if (adapter.setLastConversationId) {
    void adapter.setLastConversationId(userId, value).catch(() => {});
    return;
  }
  setLastConversation(userId, value);
}
