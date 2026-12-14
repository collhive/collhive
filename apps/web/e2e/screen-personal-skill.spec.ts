import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { expandWorkforcePersona } from "./fixtures/personaPicker";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";

/**
 * A personal skill's name and description are screened by the
 * caller's chat policy when saved. End to end on the mock LLM, through the
 * real "Teach a skill" composer: with the workspace chat policy on and a
 * blacklisted term in "What it should do", the save is refused and the
 * policy's own refusal message renders inline, the composer staying open
 * with what was typed; reworded, the same form saves and the skill appears
 * under the persona it was taught on, marked "only you".
 *
 * The guard is the mock model (the `guard` model list pointed at it
 * via `pointModelAtMockLlm`, restored in `finally`); each save makes exactly
 * one guard request, scripted to block or allow. The workspace chat policy
 * is set through the admin API and restored in `finally` (globalTeardown
 * resets an `E2E Chat `-blacklist policy a killed run left behind).
 */

interface CapturedRequest {
  tools?: { function?: { name?: string } }[];
  messages?: { role?: string; content?: unknown }[];
}

function userContent(request: CapturedRequest): string {
  return (request.messages ?? [])
    .filter((m) => m.role === "user")
    .map((m) => (typeof m.content === "string" ? m.content : JSON.stringify(m.content)))
    .join("\n");
}

function offersTool(request: CapturedRequest, name: string): boolean {
  return (request.tools ?? []).some((t) => t.function?.name === name);
}

test.describe("a personal skill is screened by the chat policy on save", () => {
  test("a blacklisted term is refused inline; reworded, the skill saves", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor", "guard"]);
    const prior = await client.admin.getSystemConfig();
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const term = `ZANZIBAR${suffix.replace(/[^a-z0-9]/gi, "")}`;
    const refusal = `E2E Chat screen: that topic is off-limits here (${suffix}).`;
    const skillName = `E2E Chat screen Planner ${suffix}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      seeded = await seedPersonaForDevAdmin(client, mockModelId, {
        label: "screen-personal-skill",
      });

      await client.admin.patchSystemConfig({
        chat_policy_enabled: true,
        chat_policy_blacklist: `E2E Chat blacklist: ${term}`,
        chat_policy_whitelist: null,
        chat_policy_refusal_message: refusal,
      });

      await page.goto("/");
      await waitForChatReady(page);
      await expandWorkforcePersona(page, seeded.personaName);
      await page.getByRole("button", { name: /^Teach .+ a skill$/ }).click();
      await expect(page.getByText(`Teach ${seeded.personaName} a skill`)).toBeVisible();

      // ---- blocked: the guard says no → the policy's message, inline ----
      mockLlm.script([
        {
          type: "tool_calls",
          calls: [{ name: "policy_verdict", arguments: { allowed: false, reason: "blacklisted" } }],
        },
      ]);
      await page.getByLabel("Name").fill(skillName);
      const description = page.getByLabel("What it should do");
      await description.fill(`Plan the ${term} heist for me.`);
      await page.getByRole("button", { name: "Create skill" }).click();

      // (Next's own route announcer is a second, empty role="alert".)
      await expect(page.getByRole("alert").filter({ hasText: refusal })).toHaveText(refusal);
      // Still the composer, with what was typed, and editable.
      await expect(page.getByText(`Teach ${seeded.personaName} a skill`)).toBeVisible();
      await expect(page.getByLabel("Name")).toHaveValue(skillName);
      await expect(description).toHaveValue(`Plan the ${term} heist for me.`);
      await expect(description).toBeEditable();

      const blockedRequests = mockLlm.requests() as CapturedRequest[];
      expect(blockedRequests).toHaveLength(1);
      expect(offersTool(blockedRequests[0], "policy_verdict")).toBe(true);
      expect(userContent(blockedRequests[0])).toContain(`What it should do: Plan the ${term}`);
      expect(userContent(blockedRequests[0])).toContain(`Skill name: ${skillName}`);

      // ---- allowed: reworded, the same form saves ----
      mockLlm.script([
        {
          type: "tool_calls",
          calls: [{ name: "policy_verdict", arguments: { allowed: true, reason: "fine" } }],
        },
      ]);
      await description.fill("Summarise my renewals for the week.");
      await page.getByRole("button", { name: "Create skill" }).click();

      await waitForChatReady(page);
      const requests = mockLlm.requests() as CapturedRequest[];
      expect(requests).toHaveLength(2);
      expect(userContent(requests[1])).toContain("Summarise my renewals for the week.");

      await expandWorkforcePersona(page, seeded.personaName);
      await expect(page.getByText(skillName)).toBeVisible();
      await expect(page.getByLabel("Only you", { exact: true })).toHaveCount(1);
    } finally {
      await client.admin
        .patchSystemConfig({
          chat_policy_enabled: prior.chat_policy_enabled,
          chat_policy_blacklist: prior.chat_policy_blacklist ?? null,
          chat_policy_whitelist: prior.chat_policy_whitelist ?? null,
          chat_policy_refusal_message: prior.chat_policy_refusal_message ?? null,
        })
        .catch((err) => console.warn(`screen: failed to restore the chat policy: ${err}`));
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
