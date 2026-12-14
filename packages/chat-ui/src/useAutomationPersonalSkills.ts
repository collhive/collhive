/**
 * The owner's personal skills on an own automation's persona — the composer's "Your skills" group. A failed fetch drops
 * just that group (the rest of the composer is unaffected), like the block
 * catalogue's per-kind degrade.
 */
import type { AutomationPersonalSkillOption } from "@collhive/types";
import { useEffect, useState } from "react";

export interface AutomationPersonalSkillsClient {
  listAutomationPersonalSkills: (id: string) => Promise<AutomationPersonalSkillOption[]>;
}

export function useAutomationPersonalSkills(
  client: AutomationPersonalSkillsClient,
  automationId: string
): { loading: boolean; personalSkills: AutomationPersonalSkillOption[] } {
  const [loading, setLoading] = useState(true);
  const [personalSkills, setPersonalSkills] = useState<AutomationPersonalSkillOption[]>([]);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    client
      .listAutomationPersonalSkills(automationId)
      .then((list) => {
        if (!cancelled) setPersonalSkills(list);
      })
      .catch(() => {
        if (!cancelled) setPersonalSkills([]);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [client, automationId]);

  return { loading, personalSkills };
}
