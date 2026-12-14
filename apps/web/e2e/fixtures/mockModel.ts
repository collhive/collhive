import type { CollHiveClient } from "@collhive/api-client";
import { MOCK_MODEL_DISPLAY_NAME, MOCK_PROVIDER_NAME } from "../../../admin/e2e/fixtures/mockLlm";

/**
 * The stable mock model's `llm_models.id` — registered by
 * `pointModelAtMockLlm` (`apps/admin/e2e/fixtures/mockLlm.ts`), so call
 * that first.
 */
export async function getMockModelId(client: CollHiveClient): Promise<string> {
  const providers = await client.admin.listProviders();
  const provider = providers.find((p) => p.name === MOCK_PROVIDER_NAME);
  if (!provider) throw new Error(`mock provider ${MOCK_PROVIDER_NAME} not found`);
  const models = await client.admin.listModels(provider.id);
  const mockModel = models.find((m) => m.display_name === MOCK_MODEL_DISPLAY_NAME);
  if (!mockModel) throw new Error(`mock model ${MOCK_MODEL_DISPLAY_NAME} not found`);
  return mockModel.id;
}

/** One captured OpenAI-shaped request's `tools` entry, as far as these specs read it. */
interface CapturedTool {
  function?: {
    name?: string;
    parameters?: { properties?: Record<string, { enum?: string[]; const?: string }> };
  };
}

/**
 * The closed set of values *property* may take on the tool named *toolName*
 * in one captured mock-LLM request (e.g. `route`'s `skill_name`, or
 * `consult_persona`'s `skill`) — `undefined` when the tool was not offered.
 * A one-value `Literal` is emitted as JSON-schema `const`, not a one-item
 * `enum`, so both shapes are read.
 */
export function toolEnum(
  request: { tools?: unknown[] },
  toolName: string,
  property: string
): string[] | undefined {
  const tool = (request.tools ?? []).find((t) => (t as CapturedTool).function?.name === toolName) as
    | CapturedTool
    | undefined;
  if (!tool) return undefined;
  const schema = tool.function?.parameters?.properties?.[property];
  if (schema?.enum) return schema.enum;
  if (schema?.const !== undefined) return [schema.const];
  return [];
}
