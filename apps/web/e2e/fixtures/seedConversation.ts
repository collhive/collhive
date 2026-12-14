import { randomUUID } from "node:crypto";
import { psql } from "../../../admin/e2e/fixtures/db";
import { deriveUserDek } from "./seedDelivery";

export interface SeededConversation {
  id: string;
  title: string;
}

/**
 * Seeds one titled conversation for *userId* with the given persona selection
 * (`conversation_personas`, in order) — what the sidebar's conversation
 * groups partition by. Direct SQL: nothing but a real first chat
 * turn writes a selection, and a spec about the sidebar's grouping does not
 * need a model call per row. The title is encrypted with the user's real DEK
 * (`deriveUserDek`) so the list read decrypts it. The rows go with the user's
 * conversations (`client.deleteAllConversations()` in the spec's cleanup).
 */
export function seedConversation(
  userId: string,
  opts: { title: string; personaIds: string[]; minutesAgo?: number; pinned?: boolean }
): SeededConversation {
  const id = randomUUID();
  const dek = deriveUserDek(userId);
  const title = opts.title.replace(/'/g, "''");
  psql(
    `INSERT INTO conversations (id, user_id, title, pinned, last_message_at) ` +
      `VALUES ('${id}', '${userId}', pgp_sym_encrypt('${title}', '${dek}'), ` +
      `${opts.pinned ? "true" : "false"}, now() - interval '${opts.minutesAgo ?? 0} minutes');`
  );
  opts.personaIds.forEach((personaId, position) => {
    psql(
      `INSERT INTO conversation_personas (id, conversation_id, persona_id, position) ` +
        `VALUES ('${randomUUID()}', '${id}', '${personaId}', ${position});`
    );
  });
  return { id, title: opts.title };
}
