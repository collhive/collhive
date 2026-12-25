import type { EmployeeSkill } from "@collhive/chat-core";
import type { EmployeePersona } from "@collhive/types";

/**
 * What the chat column shows under its top bar: the conversation
 * (thread + composer), or one of the screens that open in the same panel. The
 * sidebar and the top bar stay mounted whichever it is.
 *
 * `newPersona` / `persona` is the persona whose Workforce card opened
 * "+ New automation" — carried through the creation
 * screen into the Automations screen's create flow; null for every other way
 * in (the settings menu, an Edit), where that screen asks for the persona first.
 */
export type ChatPanel =
  | { kind: "chat" }
  | { kind: "teach"; persona: EmployeePersona; editingSkill: EmployeeSkill | null }
  | {
      kind: "automations";
      newPersona: { id: string; name: string } | null;
      /**
       * Open this automation's composer straight away (an own
       * automation page's Edit). Back from it returns to that automation's page.
       */
      openAutomationId?: string;
    }
  | { kind: "automationNew"; persona: { id: string; name: string } | null }
  | { kind: "automationInstance"; automationId: string }
  /** Everything happening across the employee's personas; opens only from its sidebar entry. */
  | { kind: "dashboard" };
