import { expect, test } from "@playwright/test";
import { adminApiClient } from "./fixtures/adminApi";
import { loginAsDevAdmin } from "./fixtures/login";
import { pointAdminAgentModelAtMockLlm } from "./fixtures/mockLlm";

/**
 * The Admin Assistant's answer is drawn as Markdown. The shared
 * mock LLM answers with a heading and a table; the panel must show a real
 * <table> and a heading, never the raw pipes. A second answer over 2 KB goes
 * through the real parse worker (a short one is parsed on the main thread).
 */
const SHORT =
  "## Block report\n\n| name | state |\n|---|---|\n| alpha | on |\n| beta | off |\n\n- one\n  - nested\n- two\n\n1. first\n2. second\n";

function longAnswer(): string {
  const rows = Array.from({ length: 120 }, (_, i) => `| block-${i} | state-${i} |`).join("\n");
  return `## Long report\n\n| name | state |\n|---|---|\n${rows}\n\nSee [the docs](https://example.com/docs).`;
}

async function ask(page: import("@playwright/test").Page, text: string) {
  const textarea = page.getByPlaceholder("Ask the assistant…");
  await textarea.fill(text);
  await textarea.press("Enter");
}

test.describe("the Admin Assistant answers in Markdown", () => {
  test("a heading and a table render as elements, with no raw pipes", async ({ page }) => {
    const client = adminApiClient();
    const mockLlm = await pointAdminAgentModelAtMockLlm(client);
    try {
      await client.admin.resetAdminConversation();
      mockLlm.script([{ type: "text", content: SHORT }]);
      await loginAsDevAdmin(page);
      await ask(page, "Report on the blocks.");

      const bubble = page.getByTestId("assistant-bubble").last();
      await expect(bubble.locator("table")).toBeVisible({ timeout: 15000 });
      await expect(bubble.getByRole("heading", { name: "Block report" })).toBeVisible();
      await expect(bubble.locator("th")).toHaveCount(2);
      await expect(bubble.locator("td", { hasText: "alpha" })).toBeVisible();
      expect(await bubble.innerText()).not.toContain("|");
      // Tailwind's preflight removes list markers; the Markdown styles restore them.
      const listStyle = (sel: string) =>
        bubble
          .locator(sel)
          .first()
          .evaluate((el) => getComputedStyle(el).listStyleType);
      expect(await listStyle("ul")).toBe("disc");
      expect(await listStyle("ul ul")).toBe("circle");
      expect(await listStyle("ol")).toBe("decimal");
    } finally {
      await mockLlm.restore();
    }
  });

  test("an answer over 2 KB is parsed by the real worker and renders the same", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointAdminAgentModelAtMockLlm(client);
    const answer = longAnswer();
    expect(answer.length).toBeGreaterThan(2048);
    try {
      await client.admin.resetAdminConversation();
      await page.addInitScript(() => {
        const w = window as unknown as { __workers: number };
        w.__workers = 0;
        const Native = window.Worker;
        window.Worker = class extends Native {
          constructor(url: string | URL, opts?: WorkerOptions) {
            super(url, opts);
            w.__workers += 1;
          }
        } as typeof Worker;
      });
      mockLlm.script([{ type: "text", content: answer }]);
      await loginAsDevAdmin(page);
      await ask(page, "Give me the long report.");

      const bubble = page.getByTestId("assistant-bubble").last();
      await expect(bubble.locator("table")).toBeVisible({ timeout: 20000 });
      await expect(bubble.getByRole("heading", { name: "Long report" })).toBeVisible();
      await expect(bubble.locator("tbody tr")).toHaveCount(120);
      await expect(bubble.getByRole("link", { name: "the docs" })).toHaveAttribute(
        "href",
        "https://example.com/docs"
      );
      expect(await bubble.innerText()).not.toContain("|---");
      expect(
        await page.evaluate(() => (window as unknown as { __workers: number }).__workers)
      ).toBeGreaterThan(0);
    } finally {
      await mockLlm.restore();
    }
  });
});
