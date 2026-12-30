import { expect, type Locator } from "@playwright/test";

/**
 * Types *text* into the composer and sends it with Enter, once the Send
 * button is enabled.
 *
 * The composer textarea stays enabled (placeholder "Message…")
 * while a turn is in flight, and streamed text is visible before the final
 * `response` frame. So a spec can no longer use "the textarea is usable" as
 * its "previous turn finished" wait: a `fill` + Enter that lands mid-turn is
 * not sent. Send is enabled only once the engine can send again, so waiting on
 * it after filling is the real signal. Use this for EVERY message, the first
 * included: on a fresh page the "Message…" placeholder only appears
 * once the persona list has loaded and the only persona is selected (Send is
 * rendered but disabled until then), and until then Enter is ignored, so a fill + Enter right after load is dropped and the
 * reply never comes. `waitForChatReady` does not cover that, since it accepts
 * the "Choose who to talk to" placeholder too.
 */
export async function sendMessage(textarea: Locator, text: string): Promise<void> {
  await textarea.fill(text);
  await expect(textarea.page().getByRole("button", { name: "Send", exact: true })).toBeEnabled({
    timeout: 15_000,
  });
  await textarea.press("Enter");
}
