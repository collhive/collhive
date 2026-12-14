/**
 * Explicit skill invocation — the composer's `/` picker. A turn goes to the persona, which works with
 * the tools it attaches; a SKILL is something extra the employee asks for:
 * typing `/` lists the selected personas' invocable skills, picking one
 * attaches a chip to the composer, and the next send carries its id
 * (`skill_id`) for that ONE turn. Pure rules here, shared by web, desktop
 * (via `@collhive/chat-ui`) and mobile.
 */
import type { EmployeePersona } from "@collhive/types";
import type { EmployeeSkill } from "./useSkills";

/** The words after the lock icon in chat-ui's marker (web renders a Lock icon, not the emoji). */
export const PERSONAL_SKILL_MARKER_WORDS = "only you";
/** The marker text on a personal skill — mobile still renders it as is. */
export const PERSONAL_SKILL_MARKER_TEXT = "🔒 only you";
/** Its accessible name / title — shared by web, desktop and mobile. */
export const PERSONAL_SKILL_LABEL = "Private skill: only you can see and use it.";

/** The skill a send will invoke — what the composer chip shows. */
export interface InvokedSkill {
  id: string;
  displayName: string;
  /** The persona it runs under: the first selected persona offering it. */
  personaName: string;
}

/** One row of the `/` picker. */
export interface InvocableSkill {
  skill: EmployeeSkill;
  /** The persona it runs under — the first selected persona offering it. */
  persona: EmployeePersona;
  /** How many tools the skill declares that the persona does not attach. */
  extraToolCount: number;
}

/**
 * The selected personas' invocable skills, in selection order (each
 * persona's skills in listing order), each once — under the FIRST selected
 * persona offering it, exactly as the server resolves an invocation.
 * `selectedPersonaIds` is the conversation's selection (or the pending one
 * for a new conversation); personas the caller does not reach are skipped.
 */
export function invocableSkills(
  skills: readonly EmployeeSkill[],
  personas: readonly EmployeePersona[],
  selectedPersonaIds: readonly string[]
): InvocableSkill[] {
  const byId = new Map(personas.map((p) => [p.id, p]));
  const seen = new Set<string>();
  const out: InvocableSkill[] = [];
  for (const personaId of selectedPersonaIds) {
    const persona = byId.get(personaId);
    if (!persona) continue;
    const attached = new Set(
      (persona.servers ?? []).flatMap((s) =>
        (s.tools ?? []).map((t) => `${s.mcp_server_id}/${t.name}`)
      )
    );
    for (const skill of skills) {
      if (seen.has(skill.id) || !(skill.persona_ids ?? []).includes(personaId)) continue;
      seen.add(skill.id);
      const extraToolCount = (skill.tools ?? []).filter(
        (t) => !attached.has(`${t.mcp_server_id}/${t.mcp_tool}`)
      ).length;
      out.push({ skill, persona, extraToolCount });
    }
  }
  return out;
}

/**
 * The picker's filter text when the composer holds a `/` command — the
 * text starts with `/` and has no whitespace yet (`"/"` -> `""`,
 * `"/inv"` -> `"inv"`); `null` otherwise (the picker is closed).
 */
export function slashQuery(inputText: string): string | null {
  const match = /^\/(\S*)$/.exec(inputText);
  return match ? match[1] : null;
}

/** The rows matching *query* by display name or name, case-insensitive. */
export function filterInvocable(rows: readonly InvocableSkill[], query: string): InvocableSkill[] {
  const q = query.trim().toLowerCase();
  if (!q) return [...rows];
  return rows.filter(
    (r) => r.skill.display_name.toLowerCase().includes(q) || r.skill.name.toLowerCase().includes(q)
  );
}

/** "brings N extra tools" — `null` when the skill adds none. */
export function extraToolsLabel(count: number): string | null {
  if (count <= 0) return null;
  return `brings ${count} extra tool${count === 1 ? "" : "s"}`;
}
