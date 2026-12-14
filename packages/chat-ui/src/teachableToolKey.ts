/**
 * The stable identity of one `(mcp_server_id, mcp_tool)` pair, as used by
 * the "Teach a skill" composer's checklist to
 * key its checked-tools `Set<string>` and to dedupe the submitted `tools`
 * array before it reaches the backend — two different granting skills can
 * legally declare the SAME pair (capability neutrality only requires "at
 * least one"), and `PersonalSkillCreate`/`Update`'s own validator rejects a
 * duplicate pair, so the composer must collapse two checked rows for the
 * same pair into one submitted entry.
 */
export function teachableToolKey(mcpServerId: string, mcpTool: string): string {
  return `${mcpServerId}:${mcpTool}`;
}
