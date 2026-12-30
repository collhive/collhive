import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * (decisions 2026-10-29) — the built-in `ask_user` tool, end to end in the
 * employee web app on the shared mock LLM.
 *
 * A persona with the tool attached is offered it; the scripted model calls it.
 * The turn pauses and the answer bubble shows the question card (a fieldset
 * whose legend is the question, a radio group, Other, Submit and Skip). A reload
 * brings the unanswered card back (the stored pause). Picking an option and
 * Submit resumes the SAME run: the model's next request carries the call's
 * result with the choice, and it answers; the card collapses to "You chose: …",
 * kept after a reload. Skip gives the model `{declined: true}`.
 *
 * Each test seeds and sweeps its own entities (`E2E Chat ` prefix).
 */

interface MockRequest {
  messages?: { role?: string; content?: unknown }[];
  tools?: { function?: { name?: string } }[];
}

function toolMessages(requests: readonly unknown[]): string[] {
  return (requests as MockRequest[]).flatMap((r) =>
    (r.messages ?? []).filter((m) => m.role === "tool").map((m) => String(m.content))
  );
}

test.describe("the model asks the employee to choose", () => {
  test("the card, a reload, an answer that resumes the same run, and the collapsed card", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const question = `E2E Chat ask-user which contract ${suffix}?`;
    const reply = `E2E Chat ask-user reply ${suffix}: updating the chosen contract.`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "ask" });
      const builtin = await client.admin.getBuiltinTools();
      await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
        tool_names: ["ask_user"],
      });

      await page.goto("/");
      await waitForChatReady(page);

      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            {
              name: "ask_user",
              arguments: {
                question,
                options: [
                  { label: "Contract A", description: "Signed in March" },
                  { label: "Contract B", description: "Signed in June" },
                  { label: "Contract C" },
                ],
              },
            },
          ],
        },
        { type: "text", content: reply },
      ]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(page, composer, "Update the contract.");

      // The turn pauses on the card; nothing is answered yet.
      const card = page.getByRole("group", { name: question });
      await expect(card).toBeVisible({ timeout: 20000 });
      await expect(card.getByRole("radio")).toHaveCount(4); // three options + Other
      await expect(card.getByText("Signed in March")).toBeVisible();
      await expect(card.getByRole("button", { name: "Submit" })).toBeDisabled();
      await expect(page.getByText(reply)).toHaveCount(0);
      // The model was offered the tool.
      const requests = [...mockLlm.requests()] as MockRequest[];
      expect((requests[0].tools ?? []).map((t) => t.function?.name)).toEqual(["ask_user"]);

      // A reload: the unanswered card comes back from the stored pause.
      await page.reload();
      await waitForChatReady(page);
      const reloaded = page.getByRole("group", { name: question });
      await expect(reloaded).toBeVisible({ timeout: 15000 });

      // Pick one and submit with the keyboard-reachable controls.
      await reloaded.getByRole("radio", { name: /Contract B/ }).check();
      await reloaded.getByRole("button", { name: "Submit" }).click();

      // The same run resumes: it answers, and its request carried the choice.
      await expect(page.getByText(reply)).toBeVisible({ timeout: 20000 });
      expect(toolMessages(mockLlm.requests()).some((m) => m.includes("Contract B"))).toBe(true);
      const summary = page.getByTestId("user-choice-summary");
      await expect(summary).toContainText(question);
      await expect(summary).toContainText("You chose: Contract B");
      await expect(page.getByRole("group", { name: question })).toHaveCount(0);

      // Kept on reload, stored with the answer.
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(reply)).toBeVisible({ timeout: 15000 });
      await expect(page.getByTestId("user-choice-summary")).toContainText("You chose: Contract B");
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });

  test("Skip resumes the run with declined, and the card reads 'No answer, skipped'", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const question = `E2E Chat ask-user skip ${suffix}?`;
    const reply = `E2E Chat ask-user skipped reply ${suffix}: I will decide myself.`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "skip" });
      const builtin = await client.admin.getBuiltinTools();
      await client.admin.setPersonaServer(seeded.personaId, builtin.server_id, {
        tool_names: ["ask_user"],
      });
      await page.goto("/");
      await waitForChatReady(page);

      mockLlm.script([
        {
          type: "tool_calls",
          calls: [
            {
              name: "ask_user",
              arguments: {
                question,
                options: [{ label: "Yes" }, { label: "No" }],
                multiple: true,
                allow_other: false,
              },
            },
          ],
        },
        { type: "text", content: reply },
      ]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(page, composer, "Should I proceed?");

      const card = page.getByRole("group", { name: question });
      await expect(card).toBeVisible({ timeout: 20000 });
      await expect(card.getByRole("checkbox")).toHaveCount(2); // several answers allowed
      await expect(card.getByRole("textbox")).toHaveCount(0); // allow_other: false
      await card.getByRole("button", { name: "Skip" }).click();

      await expect(page.getByText(reply)).toBeVisible({ timeout: 20000 });
      expect(toolMessages(mockLlm.requests()).some((m) => m.includes("declined"))).toBe(true);
      await expect(page.getByTestId("user-choice-summary")).toContainText("No answer, skipped");
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
