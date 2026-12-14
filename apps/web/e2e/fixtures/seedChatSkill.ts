import type { CollHiveClient } from "@collhive/api-client";
import { MOCK_MODEL_DISPLAY_NAME, MOCK_PROVIDER_NAME } from "../../../admin/e2e/fixtures/mockLlm";
import { type SeededPersona, seedPersonaForDevAdmin } from "./seedPersonas";

/**
 * Seeds the minimum real backend state a chat turn needs — one `local`-kind
 * MCP server (a static, admin-declared tool manifest, never a live
 * process), one persona whose model is the shared mock LLM, one skill
 * declaring one tool on that server (offered by that persona), and a
 * user<->persona CONNECTION for the dev-admin identity (access
 * is persona connections only). A thin wrapper over
 * `seedPersonaForDevAdmin` (`fixtures/seedPersonas.ts`) with a fixed label.
 * Named `E2E Chat ...` throughout (see `globalTeardown.ts`).
 *
 * The persona attaches no server, so a turn with it selected (a
 * single persona: one selected persona, no routing call) is ONE model call — the
 * persona's own tools-free run — whose text is the reply. The persona's
 * model is the SAME mock model the `supervisor` model list names,
 * so every call of a turn hits the one mock HTTP server, whose one
 * script queue orders the responses.
 */
export type SeededChatSkill = SeededPersona;

export async function seedChatSkillForDevAdmin(
  client: CollHiveClient,
  mockModelId: string
): Promise<SeededChatSkill> {
  return seedPersonaForDevAdmin(client, mockModelId, { label: "Smoke" });
}

/** Re-exported so a spec doesn't need a second import of the mock's own constants. */
export { MOCK_MODEL_DISPLAY_NAME, MOCK_PROVIDER_NAME };
