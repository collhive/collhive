import type { createClient } from "@collhive/api-client";
import type { BackendApiEmployeeSkillResponse } from "@collhive/types";
import { useEffect, useState } from "react";

type Client = ReturnType<typeof createClient> | null;

/** One skill the caller may reach — the shape `GET /api/skills` returns
 * `expects` (added this change) is the
 * admin-authored "what this skill needs from the caller" hint the
 * Workforce sidebar surfaces as the load-a-skill prompt-for-input line;
 * `None`/absent when the admin never set one. */
export type EmployeeSkill = BackendApiEmployeeSkillResponse;

interface UseSkillsResult {
  skills: EmployeeSkill[];
  loading: boolean;
  /** `silent` keeps `loading` false: a refresh behind a list already on
   * screen (a turn changed it) must not flash a loading state. */
  refetch: (opts?: { silent?: boolean }) => Promise<void>;
}

/**
 * The skills the caller may reach — backs the Workforce sidebar's
 * per-persona Skills sub-list. Mirrors
 * `usePersonas`'s shape exactly. Already access-filtered and
 * `enabled`-filtered by the server, so rendering it verbatim never leaks a
 * skill the caller can't reach. Each skill carries `persona_ids` — the caller's connected personas that offer it — and a persona's
 * sub-list is every skill whose `persona_ids` includes that persona (one
 * skill can appear under several personas).
 */
export function useSkills(client: Client): UseSkillsResult {
  const [skills, setSkills] = useState<EmployeeSkill[]>([]);
  const [loading, setLoading] = useState(true);

  async function refetch(opts?: { silent?: boolean }) {
    if (!client) return;
    if (opts?.silent !== true) setLoading(true);
    try {
      const list = await client.listSkills();
      setSkills(list);
    } catch {
      // swallow — the sidebar shows no skills until retried
    } finally {
      setLoading(false);
    }
  }

  // biome-ignore lint/correctness/useExhaustiveDependencies: refetch is stable when client is stable
  useEffect(() => {
    if (!client) return;
    void refetch();
  }, [client]);

  return { skills, loading, refetch };
}
