import { ApiError, type createClient } from "@collhive/api-client";
import type { ConversationPersonasResult } from "@collhive/types";
import { useCallback, useEffect, useState } from "react";

type Client = ReturnType<typeof createClient> | null;

/** Shown when the re-pick request fails for a reason the server did not explain. */
export const REPICK_FAILED_MESSAGE = "Could not update this conversation's personas. Try again.";

export interface UsePersonaRepickResult {
  /** The picker is open. */
  open: boolean;
  /** Persona ids picked so far, in the order they were picked. */
  selectedIds: string[];
  submitting: boolean;
  error: string | null;
  start: () => void;
  cancel: () => void;
  toggle: (personaId: string) => void;
  /** Send the pick; resolves once the server answered and `onChanged` ran. */
  submit: () => Promise<void>;
}

/**
 * The in-conversation persona re-pick: for an EXISTING
 * conversation with no persona the caller can still reach, open a picker of
 * the caller's connected personas, send the pick to
 * `PUT /api/conversations/{id}/personas`, then hand back to the screen via
 * `onChanged` so it re-reads the conversation (its chips flip to
 * available, and the composer re-enables). A 409 means the conversation's
 * selection is usable again after all (e.g. an admin re-enabled its
 * persona) — the screen re-reads it the same way, so the notice simply
 * disappears. Any other failure keeps the picker open with the server's
 * detail (422 names the unavailable persona case) or a generic message.
 *
 * State resets whenever the conversation changes. Shared by web/desktop
 * (@collhive/chat-ui ChatScreen) and mobile.
 */
export function usePersonaRepick(
  client: Client,
  conversationId: string | null,
  onChanged: (result: ConversationPersonasResult | null) => void | Promise<void>
): UsePersonaRepickResult {
  const [open, setOpen] = useState(false);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // biome-ignore lint/correctness/useExhaustiveDependencies: reset on conversation change only
  useEffect(() => {
    setOpen(false);
    setSelectedIds([]);
    setSubmitting(false);
    setError(null);
  }, [conversationId]);

  const start = useCallback(() => {
    setOpen(true);
    setSelectedIds([]);
    setError(null);
  }, []);

  const cancel = useCallback(() => {
    setOpen(false);
    setSelectedIds([]);
    setError(null);
  }, []);

  const toggle = useCallback((personaId: string) => {
    setSelectedIds((prev) =>
      prev.includes(personaId) ? prev.filter((id) => id !== personaId) : [...prev, personaId]
    );
  }, []);

  const submit = useCallback(async () => {
    if (!client || conversationId === null || selectedIds.length === 0 || submitting) return;
    setSubmitting(true);
    setError(null);
    try {
      const result = await client.repickConversationPersonas(conversationId, selectedIds);
      await onChanged(result);
      setOpen(false);
      setSelectedIds([]);
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        await onChanged(null);
        setOpen(false);
        setSelectedIds([]);
      } else if (err instanceof ApiError && err.status === 422 && typeof err.detail === "string") {
        setError(err.detail);
      } else {
        setError(REPICK_FAILED_MESSAGE);
      }
    } finally {
      setSubmitting(false);
    }
  }, [client, conversationId, selectedIds, submitting, onChanged]);

  return { open, selectedIds, submitting, error, start, cancel, toggle, submit };
}
