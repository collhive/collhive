import { createContext, useContext } from "react";

/**
 * Whether the conversation rows offer "Usage" in their ⋯ menu, and what it
 * does. `null` (the default) means the user may be shown no usage:
 * no menu. ChatScreen provides it from `me.usage` (Tokens or Cost), so the many
 * places a conversation row renders need no extra prop.
 */
export interface ConversationUsageEntry {
  open: (conversationId: string) => void;
}

export const ConversationUsageContext = createContext<ConversationUsageEntry | null>(null);

export function useConversationUsageEntry(): ConversationUsageEntry | null {
  return useContext(ConversationUsageContext);
}
