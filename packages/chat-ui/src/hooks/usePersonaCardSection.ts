import { useState } from "react";
import {
  getPersonaCardSection,
  type PersonaCardSection,
  setPersonaCardSection,
} from "../localUserSettings";

/**
 * Whether a collapsible section of a persona's Workforce card is expanded
 *remembered per viewer and per persona in the local user
 * settings. Seeded once from the settings the way `WorkforceToolsSection`
 * seeds its own (the card only mounts on the client, after the personas
 * load); an unreadable setting is the section's default.
 */
export function usePersonaCardSection(
  personaId: string,
  section: PersonaCardSection
): [boolean, () => void] {
  const [expanded, setExpanded] = useState<boolean>(() =>
    getPersonaCardSection(personaId, section)
  );
  function toggle() {
    const next = !expanded;
    setExpanded(next);
    setPersonaCardSection(personaId, section, next);
  }
  return [expanded, toggle];
}
