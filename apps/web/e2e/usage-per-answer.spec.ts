import { expect, type Page, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { MOCK_PROVIDER_NAME, pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import {
  devAdminUserId,
  type SeededPersona,
  seedPersonaForDevAdmin,
} from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";
import { getCapturedChatFrames, installChatSocketCapture } from "./fixtures/wsCapture";

/**
 * The model, tokens and estimated cost of an answer, end to end
 * in the employee web app on the shared mock LLM. Who sees what is the per-user
 * admin setting, three independent boxes (Model, Tokens, Cost), and nothing
 * reaches the browser for a box that is off: asserted on the real `/ws/chat`
 * frames and on the conversation reads the browser makes, not only on what the
 * page draws. The line has no hover box; the in/out token split is its native
 * `title`, present only with Tokens.
 *
 * The mock model is priced at $10 / $20 per 1k input / output tokens and every
 * mock call is 1 input + 1 output token, so one persona run is "2 tokens ·
 * ≈ $0.030". The dev admin holds the DEBUG grant, which would show everything
 * whatever the setting says, so each test revokes it LAST: the dev-bypass
 * Bearer client re-grants it on every request it makes, the browser's cookie
 * session does not.
 *
 * Each test seeds and sweeps its own entities (`E2E Chat ` prefix).
 */

type Boxes = { model: boolean; tokens: boolean; cost: boolean };
const NONE: Boxes = { model: false, tokens: false, cost: false };
const MODEL_NAME = "E2E Mock LLM";

async function setUp(page: Page, usage: Boxes, label: string) {
  const client = adminApiClient();
  const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
  const mockModelId = await getMockModelId(client);
  const provider = (await client.admin.listProviders()).find((p) => p.name === MOCK_PROVIDER_NAME);
  if (!provider) throw new Error("mock provider missing");
  await installChatSocketCapture(page);
  await loginAsDevAdmin(page);
  await client.deleteAllConversations().catch(() => {});
  const seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: `usage-${label}` });
  await client.admin.patchModel(provider.id, mockModelId, {
    cost_per_1k_input_tokens: "10",
    cost_per_1k_output_tokens: "20",
  });
  const userId = await devAdminUserId(client);
  await client.admin.setUserUsageVisibility(userId, usage);
  // Last client call: the DEBUG grant goes (the page's cookie session keeps it off).
  await client.admin.setUserDebug(userId, { debug_enabled: false });
  await page.goto("/");
  await waitForChatReady(page);
  await expect(page.getByText("DEBUG", { exact: true })).toHaveCount(0);

  return {
    client,
    mockLlm,
    seeded,
    async cleanup(s: SeededPersona | undefined) {
      await client.admin.setUserUsageVisibility(userId, NONE).catch(() => {});
      await client.admin
        .patchModel(provider.id, mockModelId, {
          cost_per_1k_input_tokens: null,
          cost_per_1k_output_tokens: null,
        })
        .catch(() => {});
      await client.deleteAllConversations().catch(() => {});
      await s?.cleanup();
      await mockLlm.restore();
    },
  };
}

async function ask(
  page: Page,
  mockLlm: Awaited<ReturnType<typeof setUp>>["mockLlm"],
  reply: string
) {
  mockLlm.script([{ type: "text", content: reply }]);
  const composer = page.getByPlaceholder("Message…");
  await sendMessage(page, composer, "What is the plan?");
  await expect(page.getByText(reply)).toBeVisible({ timeout: 20000 });
}

function rowOfConversation(page: Page) {
  return page.getByRole("button", { name: /Conversation from/ }).locator("xpath=..");
}

async function responseFrames(page: Page): Promise<Record<string, unknown>[]> {
  return ((await getCapturedChatFrames(page)) as Record<string, unknown>[]).filter(
    (f) => f.type === "response"
  );
}

test.describe("model, tokens and estimated cost of an answer", () => {
  test("Model, Tokens and Cost: the line, its tooltip, no hover box, the ⋯ Usage panel, a reload", async ({
    page,
  }) => {
    const ctx = await setUp(page, { model: true, tokens: true, cost: true }, "all");
    const reply = `E2E Chat usage reply ${Date.now()}`;
    try {
      await ask(page, ctx.mockLlm, reply);

      // The line under the answer: Model · Tokens · Cost.
      const line = page.getByTestId("usage-line");
      await expect(line).toHaveText(`${MODEL_NAME} · 2 tokens · ≈ $0.030`);
      // The in/out split is a native tooltip; hovering or clicking opens no box.
      await expect(line).toHaveAttribute("title", "1 in / 1 out");
      await line.hover();
      await line.click();
      await expect(page.getByTestId("usage-breakdown")).toHaveCount(0);
      await expect(line.getByRole("button")).toHaveCount(0);

      // The server sent it: the real response frame carries all three.
      const [frame] = await responseFrames(page);
      const usage = frame.usage as {
        cost_usd?: string;
        total_tokens?: number;
        models: string[];
      };
      expect(usage.cost_usd).toBe("0.03000000");
      expect(usage.total_tokens).toBe(2);
      expect(usage.models).toEqual([MODEL_NAME]);
      expect(usage).not.toHaveProperty("calls");

      // The conversation's Usage, from its ⋯ menu.
      const row = rowOfConversation(page);
      await row.hover();
      await row.getByRole("button", { name: "Conversation options" }).click();
      await page.getByRole("menuitem", { name: "Usage" }).click();
      const dialog = page.getByRole("dialog");
      await expect(dialog.getByTestId("usage-total")).toHaveText("2 tokens · ≈ $0.030");
      await expect(dialog.getByTestId("usage-model-row")).toHaveCount(1);
      await page.keyboard.press("Escape");

      // A reload shows the stored snapshot again (the message read carries it).
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(reply)).toBeVisible({ timeout: 15000 });
      await expect(page.getByTestId("usage-line")).toHaveText(
        `${MODEL_NAME} · 2 tokens · ≈ $0.030`
      );
    } finally {
      await ctx.cleanup(ctx.seeded);
    }
  });

  test("Tokens only: the line has tokens and a tooltip, no model and no cost reach the browser", async ({
    page,
  }) => {
    const ctx = await setUp(page, { model: false, tokens: true, cost: false }, "tokens");
    const reply = `E2E Chat usage tokens reply ${Date.now()}`;
    try {
      await ask(page, ctx.mockLlm, reply);
      const line = page.getByTestId("usage-line");
      await expect(line).toHaveText("2 tokens");
      await expect(line).toHaveAttribute("title", "1 in / 1 out");

      const [frame] = await responseFrames(page);
      expect(JSON.stringify(frame.usage)).not.toContain("cost");
      expect(JSON.stringify(frame.usage)).not.toContain(MODEL_NAME);

      const row = rowOfConversation(page);
      await row.hover();
      await row.getByRole("button", { name: "Conversation options" }).click();
      await page.getByRole("menuitem", { name: "Usage" }).click();
      await expect(page.getByRole("dialog").getByTestId("usage-total")).toHaveText("2 tokens");

      // The reads the browser makes carry no cost value and no model name either.
      const reads = await page.evaluate(async () => {
        const list = await (await fetch("/api/conversations")).json();
        const id = list[0].id;
        const detail = await (await fetch(`/api/conversations/${id}`)).text();
        const usage = await (await fetch(`/api/conversations/${id}/usage`)).text();
        return { detail, usage };
      });
      // No cost VALUE: a cost field is null, never a number.
      expect(reads.detail).not.toMatch(/"cost_usd":"|"cost_partial":(true|false)/);
      expect(reads.usage).not.toMatch(/"cost_usd":"|"cost_partial":(true|false)/);
      // (The trace's own model step is gated separately; only the usage object is asserted.)
      const usages = JSON.parse(reads.detail).messages.map((m: { usage: unknown }) => m.usage);
      expect(JSON.stringify(usages)).not.toContain(MODEL_NAME);
    } finally {
      await ctx.cleanup(ctx.seeded);
    }
  });

  test("Cost without Tokens: the line is the cost alone, no token count anywhere, no tooltip", async ({
    page,
  }) => {
    const ctx = await setUp(page, { model: false, tokens: false, cost: true }, "cost");
    const reply = `E2E Chat usage cost reply ${Date.now()}`;
    try {
      await ask(page, ctx.mockLlm, reply);
      const line = page.getByTestId("usage-line");
      await expect(line).toHaveText("≈ $0.030");
      await expect(line).not.toHaveAttribute("title", /.+/);

      const [frame] = await responseFrames(page);
      expect((frame.usage as { cost_usd?: string }).cost_usd).toBe("0.03000000");
      expect(JSON.stringify(frame.usage)).not.toMatch(/"(input|output|total)_tokens":\d/);

      const reads = await page.evaluate(async () => {
        const list = await (await fetch("/api/conversations")).json();
        const id = list[0].id;
        const detail = await (await fetch(`/api/conversations/${id}`)).text();
        const usage = await (await fetch(`/api/conversations/${id}/usage`)).text();
        return { detail, usage };
      });
      expect(reads.detail).not.toMatch(/"(input|output|total)_tokens":\d/);
      expect(reads.usage).not.toMatch(/"(input|output|total)_tokens":\d/);
    } finally {
      await ctx.cleanup(ctx.seeded);
    }
  });

  test("Model only: the line is the model name; no ⋯ Usage menu and a refused usage endpoint", async ({
    page,
  }) => {
    const ctx = await setUp(page, { model: true, tokens: false, cost: false }, "model");
    const reply = `E2E Chat usage model reply ${Date.now()}`;
    try {
      await ask(page, ctx.mockLlm, reply);
      await expect(page.getByTestId("usage-line")).toHaveText(MODEL_NAME);

      const [frame] = await responseFrames(page);
      expect(JSON.stringify(frame.usage)).not.toMatch(/cost_usd|"(input|output|total)_tokens":\d/);

      // Model alone adds only names to the line: the conversation Usage is not offered.
      const row = rowOfConversation(page);
      await row.hover();
      await expect(row.getByRole("button", { name: "Rename conversation" })).toBeVisible();
      await expect(page.getByRole("button", { name: "Conversation options" })).toHaveCount(0);
      const status = await page.evaluate(async () => {
        const list = await (await fetch("/api/conversations")).json();
        return (await fetch(`/api/conversations/${list[0].id}/usage`)).status;
      });
      expect(status).toBe(403);
    } finally {
      await ctx.cleanup(ctx.seeded);
    }
  });

  test("No box: no line, no menu, and no usage in the frames or the reads", async ({ page }) => {
    const ctx = await setUp(page, NONE, "none");
    const reply = `E2E Chat usage none reply ${Date.now()}`;
    try {
      await ask(page, ctx.mockLlm, reply);
      await expect(page.getByTestId("usage-line")).toHaveCount(0);

      const row = rowOfConversation(page);
      await row.hover();
      await expect(row.getByRole("button", { name: "Rename conversation" })).toBeVisible();
      await expect(page.getByRole("button", { name: "Conversation options" })).toHaveCount(0);

      // Nothing about usage in the real frames...
      const frames = await getCapturedChatFrames(page);
      expect(JSON.stringify(frames)).not.toMatch(/"usage"|cost_usd|total_tokens/);

      // ...nor in the reads, and the usage endpoint refuses.
      const reads = await page.evaluate(async () => {
        const list = await (await fetch("/api/conversations")).json();
        const id = list[0].id;
        const detail = await (await fetch(`/api/conversations/${id}`)).json();
        const usage = await fetch(`/api/conversations/${id}/usage`);
        return { messages: detail.messages, usageStatus: usage.status };
      });
      expect(reads.usageStatus).toBe(403);
      for (const m of reads.messages) expect(m.usage ?? null).toBeNull();

      // A reload still shows no line.
      await page.reload();
      await waitForChatReady(page);
      await expect(page.getByText(reply)).toBeVisible({ timeout: 15000 });
      await expect(page.getByTestId("usage-line")).toHaveCount(0);
    } finally {
      await ctx.cleanup(ctx.seeded);
    }
  });
});
