import type { CollHiveClient } from "@collhive/api-client";
import type { AutomationDraftClient } from "@collhive/chat-ui";
import type {
  AutomationOut,
  AutomationStepOut,
  BlueprintAdminDetail,
  BlueprintAdminStepOut,
} from "@collhive/types";

/**
 * Bridges the admin blueprint API (`BlueprintAdminDetail`/`BlueprintAdminStepOut`
 * — deliberately leaner than the employee automation API's own
 * `AutomationOut`/`AutomationStepOut`, since a blueprint has no per-owner
 * instance to project runtime fields from) onto the shape the SHARED
 * `@collhive/chat-ui` composer (`AutomationGraphComposer`, via
 * `useAutomationDraft`) actually needs.
 *
 * `AutomationBoardStepCard`,
 * `AutomationCanvas`, and `AutomationStepConfigPanel` all read the step's
 * write preview to render the "writes — unavailable in
 * automations" marker. `BlueprintAdminStepOut.blocked_write_tools` (the one preview field)
 * carries it: the
 * server computes the admin preview for every persona the blueprint is
 * attached to (the worst case, each persona tool named with its persona)
 * plus the step skill's declared tools — passed straight through here.
 */
export function stepToAutomationStepOut(s: BlueprintAdminStepOut): AutomationStepOut {
  return {
    id: s.id,
    block_id: s.block_id,
    role: s.role,
    position: s.position,
    params: s.params ?? {},
    output_key: s.output_key ?? null,
    container_step_id: s.container_step_id ?? null,
    // A blueprint carries no per-owner runtime state — these two fields
    // exist only on an AutomationInstance's own projection.
    next_run_at: null,
    delivery_conversation_id: null,
    blocked_write_tools: s.blocked_write_tools ?? [],
    schedule_summary: s.schedule_summary ?? null,
  };
}

export function blueprintDetailToAutomationOut(b: BlueprintAdminDetail): AutomationOut {
  return {
    id: b.id,
    // A blueprint has no instance of its own (an admin never enables their
    // own blueprint) — reusing the blueprint id for both keeps every
    // identity-based check (e.g. the draft hook's re-seed-on-id-change
    // guard) working unchanged.
    instance_id: b.id,
    blueprint_id: b.id,
    display_name: b.display_name,
    enabled: b.published,
    status: b.published ? "active" : "disabled",
    last_run_at: null,
    last_error: null,
    created_at: b.created_at,
    updated_at: b.updated_at,
    steps: (b.steps ?? []).map(stepToAutomationStepOut),
    edges: b.edges ?? [],
    paths: b.paths ?? [],
    // A blueprint save never mints a webhook secret FOR ITSELF (the mint,
    // when the confirm-gated add path fires, targets each existing
    // INSTANCE and the resulting secret is discarded server-side) — so `webhooks` stays empty on every admin response, and the
    // shared composer's one-time reveal queue is simply never populated
    // here.
    webhooks: [],
    delivery_webhook_secret: null,
    delivery_webhook_auth_type: null,
    delivery_webhook_signature_header: null,
  };
}

/**
 * The `AutomationDraftClient` adapter for the admin blueprint composer —
 * the ONE place `BlueprintGraphSave`'s admin-only confirm flags
 * (`confirm_trigger_webhook_addition`/`_removal`) get merged into the save
 * body forwarded by `useAutomationDraft`'s generic `extra` parameter.
 */
export function makeBlueprintDraftClient(client: CollHiveClient): AutomationDraftClient {
  return {
    saveAutomationGraph: (id, body, extra) =>
      client.admin
        .saveBlueprintGraph(id, { ...body, ...extra })
        .then(blueprintDetailToAutomationOut),
    validateAutomationGraph: (id, body) => client.admin.validateBlueprintGraph(id, body),
    getAutomation: (id) => client.admin.getBlueprint(id).then(blueprintDetailToAutomationOut),
    previewSchedule: (body) => client.previewSchedule(body),
  };
}
