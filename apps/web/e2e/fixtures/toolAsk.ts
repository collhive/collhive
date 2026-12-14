import type { CollHiveClient } from "@collhive/api-client";

type AskMode = "default" | "ask" | "dont_ask";

/**
 * Set tools' own "Ask before running" to "Don't ask" for a spec
 * that is about what a tool DOES, not about the approval card.
 *
 * A fresh database asks before any write tool
 * (`system_config.ask_before_tool = write_tools`), so a scripted call to a
 * write tool such as `create_my_skill` stops at "Approve this action?". This
 * goes through the admin API the product uses (`tool_ask_settings`), never SQL.
 * The built-in server is shared by every spec, so the returned function puts
 * each tool back to the mode it had; call it in the spec's `finally`.
 */
export async function setToolsDontAsk(
  client: CollHiveClient,
  serverId: string,
  toolNames: string[]
): Promise<() => Promise<void>> {
  const previous: { tool: string; mode: AskMode }[] = [];
  const restore = async () => {
    for (const { tool, mode } of previous) {
      await client.admin.setToolAskMode(serverId, tool, mode).catch((err) => {
        console.error(`could not put ${tool} back to ask mode "${mode}":`, err);
      });
    }
  };
  try {
    for (const tool of toolNames) {
      const out = await client.admin.setToolAskMode(serverId, tool, "dont_ask");
      previous.push({ tool, mode: out.previous });
    }
  } catch (err) {
    await restore();
    throw err;
  }
  return restore;
}
