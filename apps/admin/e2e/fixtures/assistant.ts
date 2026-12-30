import { expect, type Page } from "@playwright/test";

/**
 * Type a prompt into the Studio Assistant and send it, once the panel is
 * ready (its socket open and the saved conversation loaded), then wait for the
 * user's own message bubble: proof the prompt was taken, so a later wait on
 * the answer or the confirm gate is about the backend and not a lost Enter.
 */
export async function askAssistant(page: Page, text: string): Promise<void> {
  const textarea = page.getByPlaceholder("Ask the assistant…");
  await expect(textarea).toHaveAttribute("data-ready", "true");
  await textarea.fill(text);
  await textarea.press("Enter");
  await expect(page.getByText(text, { exact: true }).first()).toBeVisible();
}
