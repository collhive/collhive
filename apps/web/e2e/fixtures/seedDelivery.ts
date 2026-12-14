import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import path from "node:path";
import type { CollHiveClient } from "@collhive/api-client";
import { psql } from "../../../admin/e2e/fixtures/db";

// Repo root, four levels up from apps/web/e2e/fixtures/ — where
// `.venv/bin/python3` lives and `backend` is importable (needed to mint a genuinely decryptable seeded message — see
// `deriveUserDek` below).
const REPO_ROOT = path.resolve(__dirname, "../../../..");

/**
 * Computes the SAME per-user pgcrypto DEK the backend derives
 * (`backend/services/_conversations_crypto.py::derive_user_dek` — HKDF-
 * SHA256, salted with the user's own id, over `MESSAGE_ENCRYPTION_KEY`) by
 * shelling out to the repo's own `.venv` Python — the pure, DB-free half of
 * that module, no async session needed. This is what lets this Node-side
 * fixture mint a message whose ciphertext the real `GET
 * /api/conversations/{id}` round trip can actually decrypt, rather than seeding zero messages.
 *
 * Relies on the SAME `MESSAGE_ENCRYPTION_KEY` (or its absence) being visible
 * to both this process and the backend process under test — exactly the
 * `WEB_SESSION_SIGNING_KEY`/`DEFAULT_SIGNING_KEY` precedent
 * `../../../admin/e2e/fixtures/db.ts` already establishes for this harness:
 * leave `MESSAGE_ENCRYPTION_KEY` UNSET on both sides (the documented way to
 * run this harness) and both independently fall back to the identical
 * `DEFAULT_MESSAGE_ENCRYPTION_KEY` dev default
 * (`backend/constants.py`) — the same posture as `PGCRYPTO_KEY=
 * dev-pgcrypto-key-change-in-prod` elsewhere in this repo's dev/e2e docs.
 * Setting a custom `MESSAGE_ENCRYPTION_KEY` for the backend under test
 * requires exporting the identical value in the shell this fixture runs
 * from too, or decryption (and this fixture) breaks.
 */
export function deriveUserDek(userId: string): string {
  return execFileSync(
    ".venv/bin/python3",
    [
      "-c",
      "from backend.services._conversations_crypto import derive_user_dek; " +
        "from uuid import UUID; import sys; " +
        "print(derive_user_dek(UUID(sys.argv[1])))",
      userId,
    ],
    { cwd: REPO_ROOT, encoding: "utf-8" }
  ).trim();
}

/**
 * Seeds one chat-bound automation run delivery for the dev-admin user — backs the delivery-thread e2e specs
 * (`delivery-thread.spec.ts`, `persona-card-automations.spec.ts`, ...).
 *
 * Direct-SQL, like `../../../admin/e2e/fixtures/db.ts`'s own `psql` helper —
 * for the SAME class of reason that file documents (nothing on this
 * surface has an API): there is no REST endpoint that mints a completed
 * `automation_runs`/`automation_run_deliveries` row (those are written only
 * by the graph runner mid-run, never directly) and no admin authoring
 * surface for `persona_automations` yet — see
 * `backend/db/models/personas.py::PersonaAutomation`'s own docstring
 * ("Not read by anything yet" until this change). Driving the real automation
 * compose API + scheduler + graph runner just to get one delivery row would
 * multiply this fixture's surface (seeded blocks, a real ai_step model call,
 * schedule timing) for no additional coverage of the THING this spec exists
 * to prove — that the sidebar renders and opens an already-delivered run —
 * so the chain is inserted directly instead, exactly at the fidelity the
 * backend's own read query needs (`backend.services.automation_deliveries`).
 *
 * Seeds exactly ONE `messages` row (the original
 * version of this fixture seeded zero, making the spec's message-count
 * assertion pass even for a hardcoded `message_count = 0`), encrypted with
 * the real per-user DEK via `deriveUserDek` + Postgres's own
 * `pgp_sym_encrypt` — genuinely decryptable by the real
 * `GET /api/conversations/{id}` round trip, not a placeholder ciphertext.
 */
export interface SeededDelivery {
  automationId: string;
  instanceId: string;
  runId: string;
  deliveryId: string;
  conversationId: string;
  displayName: string;
  messageCount: number;
  /** The automation's run log conversation, when seeded with `withRunLog`. */
  runLogConversationId: string | null;
  cleanup(): Promise<void>;
}

export async function seedDeliveryForDevAdmin(
  client: CollHiveClient,
  personaId: string,
  opts: {
    label: string;
    /**
     * Also pin *personaId* onto the seeded delivery conversation via a
     * `conversation_personas` row — what the
     * real runner does at delivery-conversation CREATION time today
     * (`backend.automations.runner._pin_delivery_persona`), so a
     * follow-up typed into this seeded thread routes to the SAME persona
     * that "delivered" it, exactly like a real delivery thread. Default
     * `false` — an unpinned conversation, for specs that never send a
     * follow-up (pinning would be untested scope creep there).
     */
    pinPersona?: boolean;
    /** run status (default 'success') — a failed run's delivery thread. */
    status?: string;
    /**
     * Also give the automation's instance a run log - its read-only monitoring
     * conversation (`automation_instances.conversation_id`) - holding one
     * message.
     */
    withRunLog?: boolean;
  }
): Promise<SeededDelivery> {
  const me = await client.getMe();
  const userId = me.id;
  const suffix = `${opts.label}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  const displayName = `E2E Chat Delivery ${suffix}`;
  const status = opts.status ?? "success";

  const automationId = randomUUID();
  const instanceId = randomUUID();
  const conversationId = randomUUID();
  const blockId = randomUUID();
  const stepId = randomUUID();
  const runId = randomUUID();
  const deliveryId = randomUUID();
  const messageId = randomUUID();
  const personaAutomationId = randomUUID();
  const conversationPersonaId = randomUUID();
  const runLogId = opts.withRunLog ? randomUUID() : null;
  const runLogMessageId = randomUUID();

  psql(
    // An owned automation belongs to one persona (schema CHECK).
    `INSERT INTO automations (id, user_id, persona_id, display_name) ` +
      `VALUES ('${automationId}', '${userId}', '${personaId}', '${displayName}');`
  );
  if (runLogId !== null) {
    psql(`INSERT INTO conversations (id, user_id) VALUES ('${runLogId}', '${userId}');`);
  }
  psql(
    `INSERT INTO automation_instances (id, blueprint_id, user_id, enabled, status, conversation_id) ` +
      `VALUES ('${instanceId}', '${automationId}', '${userId}', true, 'active', ` +
      `${runLogId === null ? "NULL" : `'${runLogId}'`});`
  );
  psql(`INSERT INTO conversations (id, user_id) VALUES ('${conversationId}', '${userId}');`);
  psql(
    `INSERT INTO automation_blocks (id, kind, subtype, display_name, config, parameter_schema) ` +
      `VALUES ('${blockId}', 'delivery', 'chat', 'E2E Chat Delivery Block ${suffix}', '{}'::jsonb, '{}'::jsonb);`
  );
  psql(
    `INSERT INTO automation_steps (id, automation_id, block_id, role, position) ` +
      `VALUES ('${stepId}', '${automationId}', '${blockId}', 'delivery', 0);`
  );
  psql(
    `INSERT INTO automation_runs (id, instance_id, trigger, status, started_at) ` +
      `VALUES ('${runId}', '${instanceId}', 'scheduled', '${status}', now());`
  );
  psql(
    `INSERT INTO automation_run_deliveries (id, run_id, step_id, conversation_id) ` +
      `VALUES ('${deliveryId}', '${runId}', '${stepId}', '${conversationId}');`
  );

  const dek = deriveUserDek(userId);
  const messageText = `E2E seeded delivery message ${suffix}`;
  psql(
    `INSERT INTO messages (id, conversation_id, sequence, role, content, automation_run_id) ` +
      `VALUES ('${messageId}', '${conversationId}', 0, 'assistant', ` +
      `pgp_sym_encrypt('${messageText}', '${dek}'), '${runId}');`
  );

  if (runLogId !== null) {
    psql(
      `INSERT INTO messages (id, conversation_id, sequence, role, content) ` +
        `VALUES ('${runLogMessageId}', '${runLogId}', 0, 'assistant', ` +
        `pgp_sym_encrypt('E2E seeded run log message ${suffix}', '${dek}'));`
    );
  }

  psql(
    `INSERT INTO persona_automations (id, persona_id, automation_id) ` +
      `VALUES ('${personaAutomationId}', '${personaId}', '${automationId}');`
  );

  if (opts.pinPersona) {
    psql(
      `INSERT INTO conversation_personas (id, conversation_id, persona_id, position) ` +
        `VALUES ('${conversationPersonaId}', '${conversationId}', '${personaId}', 0);`
    );
  }

  return {
    automationId,
    instanceId,
    runId,
    deliveryId,
    conversationId,
    displayName,
    messageCount: 1,
    runLogConversationId: runLogId,
    async cleanup() {
      // FK-safe order — children before parents (mirrors seedPersonas.ts's
      // own cleanup ordering convention).
      if (opts.pinPersona) {
        psql(`DELETE FROM conversation_personas WHERE id = '${conversationPersonaId}';`);
      }
      psql(`DELETE FROM messages WHERE id = '${messageId}';`);
      if (runLogId !== null) {
        psql(`DELETE FROM messages WHERE id = '${runLogMessageId}';`);
      }
      psql(`DELETE FROM automation_run_deliveries WHERE id = '${deliveryId}';`);
      psql(`DELETE FROM automation_runs WHERE id = '${runId}';`);
      psql(`DELETE FROM persona_automations WHERE id = '${personaAutomationId}';`);
      psql(`DELETE FROM automation_steps WHERE id = '${stepId}';`);
      psql(`DELETE FROM automation_instances WHERE id = '${instanceId}';`);
      psql(`DELETE FROM automations WHERE id = '${automationId}';`);
      psql(`DELETE FROM automation_blocks WHERE id = '${blockId}';`);
      psql(`DELETE FROM conversations WHERE id = '${conversationId}';`);
      if (runLogId !== null) {
        psql(`DELETE FROM conversations WHERE id = '${runLogId}';`);
      }
    },
  };
}
