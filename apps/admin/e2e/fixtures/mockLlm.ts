import type { CollHiveClient } from "@collhive/api-client";
import type { ModelResponse, ProviderResponse } from "@collhive/types";
import type {
  CapturedRequest,
  MockLlmServer,
  ScriptedResponse,
} from "../../../../e2e/mock-llm/server";
import { startMockLlmServer } from "../../../../e2e/mock-llm/server";

/**
 * Wires the shared OpenAI-compatible mock LLM server (`e2e/mock-llm/`)
 * into a real backend as a real `llm_provider` +
 * `llm_model`, so a spec can point a `system_config` model field at it and
 * drive a REAL assistant/chat turn through the REAL backend — no LLM cost,
 * fully deterministic. The backend is never modified or aware this is a
 * mock; it just talks to "a provider" as it always does.
 *
 * ## The provider/model rows are STABLE — created once, reused, never
 * deleted.
 *
 * The first version of this fixture created a fresh, timestamp-suffixed
 * provider + model on every call and deleted both in `cleanup()`. That was
 * broken two independent ways:
 *
 *   1. A model a system setting's list holds cannot be deleted (the entry
 *      FK is RESTRICT; before it the `system_config.<setting>_
 *      model_id` FKs had no `ondelete`) — so deleting the model while a list
 *      still names it (an interrupted run that never reached `restore()`)
 *      fails, leaving the row behind and wedging any later delete of the
 *      same row forever behind `.catch(() => {})`.
 *   2. `audit_tool_calls` (`AuditEvent`) only carries `supervisor_model_id`/
 *      `subagent_model_id` columns — no `admin_agent_model_id` column
 *      exists — and is only ever written from `backend/api/chat.py` (a
 *      real chat turn) and `backend/automations/runner.py`, never from the
 *      admin-agent path this branch's harness drives. So today, pointing
 *      only the `admin_agent` list at the mock (as `apps/admin`'s harness
 *      does), this blocker can never fire — no `audit_tool_calls` row can
 *      reference the mock model this way. It WILL become live once a
 *      future consumer points the `supervisor` list at the mock and drives
 *      a real chat turn through it — e.g. `apps/web`'s chat
 *      harness — at which point a turn's `audit_tool_calls` row references
 *      the model, and audit is append-only
 *      (`_check_model_delete_blockers` in `backend/services/llm_models.py`
 *      refuses the delete outright, independent of the FK issue above), so
 *      `deleteModel` would 409 forever, on every run, the moment any spec
 *      actually used the mock for a real turn. Recorded here now, ahead of
 *      that need, because the stable-row fix (this whole section) has to
 *      hold for BOTH fields from day one — `pointModelAtMockLlm` is
 *      already generic over which field(s) it points, precisely so a later chat-shell spec
 *      doesn't need a second near-duplicate fixture.
 *
 * So: this fixture now registers-or-reuses ONE stable provider (name
 * `e2e-mock-llm`) and ONE stable model (`display_name: "E2E Mock LLM"`) by
 * name, and `cleanup()` closes only the ephemeral local HTTP server and
 * restores whatever `system_config` field(s) it changed — it never deletes
 * the provider/model rows. Every run still gets a fresh mock server on a
 * fresh ephemeral port (`startMockLlmServer()`), so the stable provider
 * row's `base_url` is repointed to the current run's port on every call —
 * a previous run's port is long dead by the time the next run starts.
 *
 * `apps/admin/e2e/globalTeardown.ts` imports `MOCK_PROVIDER_NAME` /
 * `MOCK_MODEL_DISPLAY_NAME` / `MOCK_TARGET_FIELDS` from THIS module (one
 * source of truth) to EXCLUDE these rows from its
 * general `e2e-`/`E2E ` prefix sweep (they'd otherwise match it), and to
 * NULL any `system_config` field in `MOCK_TARGET_FIELDS` still pointing at
 * the mock model as a backstop for a run that was killed before its own
 * `restore()` ran — see that file's docstring. A rename here now moves both
 * halves together instead of needing two files kept in sync by hand.
 *
 * Naming still follows this harness's `e2e-`/`E2E ` prefix convention (so
 * the rows read as e2e infrastructure to anyone browsing the admin portal)
 * — `globalTeardown.ts` just knows these two specific names are the
 * long-lived exception, not one-off residue to sweep.
 *
 * The provider's `name` deliberately avoids the substrings
 * `backend/providers/registry.py::_build_model` matches on when resolving
 * which pydantic-ai model class to build: an EXACT match on `"anthropic"`,
 * `"google"` as a SUBSTRING anywhere in the name, or an EXACT match on
 * `"gemini"` all route elsewhere — anything else (including `e2e-mock-llm`)
 * resolves to `OpenAIChatModel`/`OpenAIProvider`, the OpenAI-compatible
 * wire protocol this mock speaks.
 */
export async function setUpMockLlmProvider(client: CollHiveClient): Promise<{
  server: MockLlmServer;
  providerId: string;
  modelId: string;
  script(responses: ScriptedResponse[]): void;
  requests(): CapturedRequest[];
  cleanup(): Promise<void>;
}> {
  const server = await startMockLlmServer();
  const provider = await getOrReuseStableProvider(client, server.url);
  const model = await getOrReuseStableModel(client, provider.id);

  return {
    server,
    providerId: provider.id,
    modelId: model.id,
    script: (responses) => server.script(responses),
    requests: () => server.requests(),
    async cleanup() {
      // Deliberately does NOT delete `provider`/`model` — see the module
      // docstring. Only the ephemeral local mock server (this run's own
      // process) is torn down.
      await server.close();
    },
  };
}

/** The stable provider row's `name` — see the module docstring. */
export const MOCK_PROVIDER_NAME = "e2e-mock-llm";
/** The stable model row's `display_name` — see the module docstring. */
export const MOCK_MODEL_DISPLAY_NAME = "E2E Mock LLM";
const MOCK_MODEL_IDENTIFIER = "e2e-mock-model";

async function getOrReuseStableProvider(
  client: CollHiveClient,
  baseUrl: string
): Promise<ProviderResponse> {
  const providers = await client.admin.listProviders();
  const existing = providers.find((p) => p.name === MOCK_PROVIDER_NAME);
  if (!existing) {
    return client.admin.createProvider({
      name: MOCK_PROVIDER_NAME,
      kind: "openai_compatible",
      base_url: baseUrl,
      api_key: "e2e-mock-llm-fake-key-not-real",
    });
  }

  // A fresh ephemeral mock server listens on a new random port every run —
  // the stable row's base_url from a previous run points at a now-dead
  // port and must be repointed, every time, or the backend dials nothing.
  let provider = existing;
  if (provider.base_url !== baseUrl) {
    provider = await client.admin.patchProvider(provider.id, { base_url: baseUrl });
  }
  if (!provider.enabled) {
    provider = await client.admin.enableProvider(provider.id);
  }
  return provider;
}

async function getOrReuseStableModel(
  client: CollHiveClient,
  providerId: string
): Promise<ModelResponse> {
  const models = await client.admin.listModels(providerId);
  const existing = models.find((m) => m.display_name === MOCK_MODEL_DISPLAY_NAME);
  if (!existing) {
    return client.admin.createModel(providerId, {
      model_identifier: MOCK_MODEL_IDENTIFIER,
      display_name: MOCK_MODEL_DISPLAY_NAME,
    });
  }
  if (!existing.enabled) {
    return client.admin.enableModel(providerId, existing.id);
  }
  return existing;
}

/** The `system_config` model settings a caller may point at the mock
 * (`guard`: the chat-policy guard, the save-time screen; `summary`: the
 * rolling conversation summary). Each is
 * one ordered model list (`<setting>_models`); pointing one at
 * the mock sets that list to just the mock model. */
export const MOCK_TARGET_FIELDS = ["admin_agent", "supervisor", "guard", "summary"] as const;
type MockTargetField = (typeof MOCK_TARGET_FIELDS)[number];

/**
 * Points one or more `system_config` model fields at the shared mock LLM
 * (creating/reusing its stable provider+model rows — see
 * `setUpMockLlmProvider`), and returns a `restore()` that puts every field
 * it touched back to its PRIOR value (including `null`, the unconfigured
 * state) before tearing the ephemeral mock server down. Call `restore()` in
 * a `finally`, always, even when the spec's own assertions throw.
 *
 * Generic over which field(s) so a future consumer (e.g. `apps/web`'s
 * chat harness, which needs the `supervisor` list for the
 * Supervisor's own routing/answering calls rather than
 * `admin_agent`) doesn't need a third near-duplicate fixture —
 * `pointAdminAgentModelAtMockLlm` below is just this called with one field.
 *
 * Pointing the `supervisor` list at the mock also turns chaining OFF for the spec (the
 * workspace's most personas per turn set to 1, put back by `restore()`): the mock plays its
 * script one response per request, so a second persona's step would take the next scripted
 * response (or find none) instead of what the spec scripted. A spec that tests the chained
 * turn passes `{ chaining: true }` and scripts the router's `route`/`done` itself.
 */
export async function pointModelAtMockLlm(
  client: CollHiveClient,
  fields: readonly MockTargetField[],
  options: { chaining?: boolean } = {}
): Promise<{
  server: MockLlmServer;
  script(responses: ScriptedResponse[]): void;
  requests(): CapturedRequest[];
  restore(): Promise<void>;
}> {
  const fixture = await setUpMockLlmProvider(client);
  const priorConfig = await client.admin.getSystemConfig();
  // Each setting's whole prior list, restored as it was (an empty list is
  // the unconfigured state).
  const priorValues = Object.fromEntries(
    fields.map((field) => [`${field}_models`, priorConfig[`${field}_models`] ?? []])
  );

  const chainingOff = fields.includes("supervisor") && !options.chaining;
  await client.admin.patchSystemConfig({
    ...Object.fromEntries(
      fields.map((field) => [`${field}_models`, [{ model_id: fixture.modelId }]])
    ),
    ...(chainingOff ? { chat_max_personas_per_turn: 1 } : {}),
  });

  return {
    server: fixture.server,
    script: fixture.script,
    requests: fixture.requests,
    async restore() {
      try {
        await client.admin.patchSystemConfig({
          ...priorValues,
          ...(chainingOff
            ? { chat_max_personas_per_turn: priorConfig.chat_max_personas_per_turn }
            : {}),
        });
      } catch (err) {
        // Not swallowed silently — a failed
        // restore leaves `system_config` pointing at the mock model, which
        // is exactly the state `globalTeardown.ts`'s FK-nulling backstop
        // exists to catch, but that backstop is best-effort too, so this
        // should be visible in the run's output rather than silent.
        console.warn(
          `mockLlm: failed to restore system_config field(s) [${fields.join(", ")}]: ${err}`
        );
      }
      await fixture.cleanup();
    },
  };
}

export async function pointAdminAgentModelAtMockLlm(client: CollHiveClient): Promise<{
  server: MockLlmServer;
  script(responses: ScriptedResponse[]): void;
  requests(): CapturedRequest[];
  restore(): Promise<void>;
}> {
  return pointModelAtMockLlm(client, ["admin_agent"]);
}
