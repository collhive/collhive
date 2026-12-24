import { expect, type Page } from "@playwright/test";

/**
 * The persona card named *personaName* in the real `PersonaSelector`
 * (`packages/chat-ui/src/components/PersonaSelector.tsx`), scoped to the
 * selector's own `data-testid` root — a bare `getByRole("button", { name })`
 * collides in strict mode with the Workforce sidebar's
 * `aria-label="Expand persona <name>"` rows.
 */
export function personaCard(page: Page, personaName: string) {
  return page.getByTestId("persona-selector").getByRole("button", { name: personaName });
}

/**
 * Makes sure *personaName* is selected in the picker for a NEW conversation
 * (a new conversation cannot be sent without a selection). A
 * caller connected to exactly one persona has it pre-selected already, so
 * this only clicks when the card is not already pressed — clicking a
 * pre-selected card would TOGGLE it off.
 */
export async function selectPersona(page: Page, personaName: string): Promise<void> {
  const card = personaCard(page, personaName);
  await expect(card).toBeVisible();
  if ((await card.getAttribute("aria-pressed")) !== "true") {
    await card.click();
  }
  await expect(card).toHaveAttribute("aria-pressed", "true");
}

/**
 * Expands *personaName*'s card in the Workforce sidebar
 * (`WorkforceSection`), unless it is expanded already. The section
 * default-expands the current selection's first persona, and
 * a caller connected to exactly one persona has it
 * pre-selected on a new conversation — so that persona's card is usually
 * expanded without a click, and its collapsed row's "Expand persona <name>"
 * button isn't rendered at all. Retried as a unit because the pre-selection
 * (and so the auto-expand) lands a render after the personas load.
 *
 * "Expanded" is detected by that persona's own "Collapse persona <name>"
 * header and its Skills "+" action ("Teach <name> a skill"). Both are named
 * for the persona and rendered for every open card whether or not it has
 * skills, so this is safe while other persona cards are open too.
 */
export async function expandWorkforcePersona(page: Page, personaName: string): Promise<void> {
  const expandButton = page.getByRole("button", {
    name: `Expand persona ${personaName}`,
    exact: true,
  });
  const collapseButton = page.getByRole("button", {
    name: `Collapse persona ${personaName}`,
    exact: true,
  });
  const teachAction = page.getByRole("button", {
    name: `Teach ${personaName} a skill`,
    exact: true,
  });
  await expect(async () => {
    if (await expandButton.isVisible()) await expandButton.click({ timeout: 2000 });
    await expect(collapseButton).toBeVisible({ timeout: 2000 });
    await expect(teachAction).toBeVisible({ timeout: 2000 });
  }).toPass({ timeout: 15000 });
}
