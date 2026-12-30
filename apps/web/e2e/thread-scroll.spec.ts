import { randomUUID } from "node:crypto";
import { deflateSync } from "node:zlib";
import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { psql } from "../../admin/e2e/fixtures/db";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { seedConversation } from "./fixtures/seedConversation";
import { deriveUserDek } from "./fixtures/seedDelivery";
import {
  devAdminUserId,
  type SeededPersona,
  seedPersonaForDevAdmin,
} from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";

/**
 * The thread opens at its end in the first painted frame (no frame of
 * the top, no scroll animation), and a reader who scrolled up mid-stream is not
 * pulled down; scrolling back to the end follows the answer again.
 */

const TURNS = 60; // user/assistant pairs
const THREAD = '[data-testid="message-thread"]';

/** ~60 turns of encrypted history, tall enough that the thread scrolls a long way. */
function seedHistory(userId: string, conversationId: string, tag = "E2E thread-scroll") {
  const dek = deriveUserDek(userId);
  const rows: string[] = [];
  for (let i = 0; i < TURNS; i++) {
    const body = `${tag} turn ${i}: ${"some history that takes up room in the thread. ".repeat(6)}`;
    for (const [offset, role] of [
      [0, "user"],
      [1, "assistant"],
    ] as const) {
      rows.push(
        `('${randomUUID()}', '${conversationId}', ${i * 2 + offset}, '${role}', pgp_sym_encrypt('${body}', '${dek}'))`
      );
    }
  }
  psql(
    `INSERT INTO messages (id, conversation_id, sequence, role, content) VALUES ${rows.join(", ")};`
  );
}

/** A small valid RGB PNG (base64) of the given size; its pixels differ per seed. */
function png(w: number, h: number, seed: number): string {
  const crcTable = Array.from({ length: 256 }, (_, n) => {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    return c >>> 0;
  });
  const crc32 = (buf: Buffer) => {
    let crc = 0xffffffff;
    for (const b of buf) crc = crcTable[(crc ^ b) & 0xff] ^ (crc >>> 8);
    return (crc ^ 0xffffffff) >>> 0;
  };
  const chunk = (type: string, data: Buffer) => {
    const len = Buffer.alloc(4);
    len.writeUInt32BE(data.length);
    const body = Buffer.concat([Buffer.from(type), data]);
    const crc = Buffer.alloc(4);
    crc.writeUInt32BE(crc32(body));
    return Buffer.concat([len, body, crc]);
  };
  const raw = Buffer.alloc((w * 3 + 1) * h);
  for (let y = 0; y < h; y++) {
    for (let x = 0; x < w; x++) {
      const o = y * (w * 3 + 1) + 1 + x * 3;
      raw[o] = (x * seed) & 255;
      raw[o + 1] = (y * 7 + seed) & 255;
      raw[o + 2] = ((x ^ y) + seed) & 255;
    }
  }
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(w, 0);
  ihdr.writeUInt32BE(h, 4);
  ihdr[8] = 8;
  ihdr[9] = 2;
  return Buffer.concat([
    Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]),
    chunk("IHDR", ihdr),
    chunk("IDAT", deflateSync(raw)),
    chunk("IEND", Buffer.alloc(0)),
  ]).toString("base64");
}

/**
 * Assistant answers in Markdown (headings, lists, a table, code), many over 2 KB so
 * they parse in the worker and reformat after the thread opens.
 */
function seedMarkdown(userId: string, conversationId: string, tag: string) {
  const dek = deriveUserDek(userId);
  const rows: string[] = [];
  const block = (i: number) =>
    `${tag} turn ${i}\n\n## Heading ${i}\n\n- first point with **bold** text\n- second point\n  - nested point\n\n| col a | col b | col c |\n|---|---|---|\n| 1 | 2 | 3 |\n| 4 | 5 | 6 |\n\n\`\`\`\nconst x = ${i};\nconsole.log(x);\n\`\`\`\n\nA closing paragraph with [docs ${i}](https://example.com/${i}).\n\n`;
  for (let i = 0; i < TURNS; i++) {
    const md =
      i % 2 === 0
        ? block(i).repeat(i % 4 === 0 || i >= 50 ? 12 : 1)
        : `${tag} turn ${i}: ${"plain words # not a heading * star ".repeat(3)}\n\n1. one\n2. two\n3. three`;
    rows.push(
      `('${randomUUID()}', '${conversationId}', ${i * 2}, 'user', pgp_sym_encrypt('${tag} question ${i}', '${dek}'))`,
      `('${randomUUID()}', '${conversationId}', ${i * 2 + 1}, 'assistant', pgp_sym_encrypt(E'${md.replace(/\n/g, "\\n")}', '${dek}'))`
    );
  }
  psql(
    `INSERT INTO messages (id, conversation_id, sequence, role, content) VALUES ${rows.join(", ")};`
  );
}

test.describe("the chat thread's scroll", () => {
  test("a long conversation is at its end in its first painted frame; a scrolled-up reader is not dragged by a stream", async ({
    page,
  }) => {
    test.setTimeout(150000);
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    const suffix = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    const lead = `E2E Chat scroll ${suffix}: `;
    const answer = `${lead}${"the answer keeps being written for a while. ".repeat(12)}The end.`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "scroll" });
      const userId = await devAdminUserId(client);
      const conv = seedConversation(userId, {
        title: "E2E Chat scroll long",
        personaIds: [seeded.personaId],
      });
      seedHistory(userId, conv.id);

      // Record the thread's distance from its end at every DOM change and frame,
      // and every scroll event, from before the page's own scripts run.
      await page.addInitScript((sel) => {
        const w = window as unknown as {
          __thread: { dist: number; tall: boolean }[];
          __scrolls: number[];
        };
        w.__thread = [];
        w.__scrolls = [];
        const sample = () => {
          const el = document.querySelector(sel) as HTMLElement | null;
          if (!el) return;
          w.__thread.push({
            dist: el.scrollHeight - el.scrollTop - el.clientHeight,
            tall: el.scrollHeight - el.clientHeight > 1500,
          });
        };
        new MutationObserver(sample).observe(document, { childList: true, subtree: true });
        const tick = () => {
          sample();
          requestAnimationFrame(tick);
        };
        requestAnimationFrame(tick);
        document.addEventListener(
          "scroll",
          (e) => {
            const t = e.target as HTMLElement;
            if (t?.matches?.(sel)) w.__scrolls.push(t.scrollTop);
          },
          true
        );
      }, THREAD);

      await page.goto("/");
      await waitForChatReady(page);
      await expect(page.getByText(/E2E thread-scroll turn 59/).first()).toBeVisible({
        timeout: 20000,
      });

      // Every observation of the loaded thread, from the first one on, is at its end.
      const samples = await page.evaluate(
        () => (window as unknown as { __thread: { dist: number; tall: boolean }[] }).__thread
      );
      const tall = samples.filter((s) => s.tall);
      expect(tall.length).toBeGreaterThan(0);
      for (const s of tall) expect(s.dist).toBeLessThanOrEqual(4);
      // No scroll event moved it up from near the top.
      const scrolls = await page.evaluate(
        () => (window as unknown as { __scrolls: number[] }).__scrolls
      );
      expect(scrolls.filter((top) => top < 100)).toEqual([]);

      // ---- send and stream; scroll up while the answer is being written ----
      mockLlm.script([{ type: "text", content: answer, chunkSize: 10, chunkDelayMs: 150 }]);
      const composer = page.getByPlaceholder("Message…");
      await sendMessage(page, composer, "Write the long answer.");
      await expect(page.getByText(lead, { exact: false })).toBeVisible({ timeout: 20000 });
      await expect(page.getByRole("button", { name: "Stop", exact: true })).toBeVisible();

      const thread = page.locator(THREAD);
      await thread.hover();
      await page.mouse.wheel(0, -3000);
      await expect
        .poll(() => thread.evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight))
        .toBeGreaterThan(200);
      const held = await thread.evaluate((el) => el.scrollTop);
      // The stream carries on for seconds; the position holds.
      await page.waitForTimeout(2500);
      await expect(page.getByRole("button", { name: "Stop", exact: true })).toBeVisible();
      expect(Math.abs((await thread.evaluate((el) => el.scrollTop)) - held)).toBeLessThanOrEqual(1);

      // Back to the end: the rest of the answer is followed.
      await thread.evaluate((el) => {
        el.scrollTop = el.scrollHeight;
      });
      await expect(page.getByText(/The end\./)).toBeVisible({ timeout: 60000 });
      await expect
        .poll(() => thread.evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight))
        .toBeLessThanOrEqual(4);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });

  test("opened from the sidebar, cached or not, a thread whose images decode late stays at its end", async ({
    page,
  }) => {
    test.setTimeout(150000);
    const client = adminApiClient();
    let seeded: SeededPersona | undefined;
    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "images" });
      const userId = await devAdminUserId(client);
      const seedOne = (title: string, tag: string, minutesAgo: number) => {
        const c = seedConversation(userId, {
          title,
          personaIds: [seeded?.personaId ?? ""],
          minutesAgo,
        });
        seedHistory(userId, c.id, tag);
        return c;
      };
      seedOne("E2E thread-scroll plain A", "E2E-thread-scroll-A", 0);
      const b = seedOne("E2E thread-scroll images B", "E2E-thread-scroll-B", 5);
      seedOne("E2E thread-scroll plain C", "E2E-thread-scroll-C", 9);
      for (const [title, tag, minutesAgo] of [
        ["E2E thread-scroll markdown M", "E2E-thread-scroll-M", 12],
        ["E2E thread-scroll markdown N", "E2E-thread-scroll-N", 15],
      ] as const) {
        const c = seedConversation(userId, {
          title,
          personaIds: [seeded?.personaId ?? ""],
          minutesAgo,
        });
        seedMarkdown(userId, c.id, tag);
      }

      // Twelve images of no fixed height on the last assistant messages of B: they
      // decode after the thread has opened and grow it in separate tasks.
      const imgs = Array.from({ length: 12 }, (_, i) => png(320, 200 + i * 10, i + 3));
      await page.route(`**/api/conversations/${b.id}`, async (route) => {
        const res = await route.fetch();
        const json = await res.json();
        const assistant = (json.messages ?? []).filter(
          (m: { role: string }) => m.role === "assistant"
        );
        assistant.slice(-12).forEach((m: { images?: unknown[] }, i: number) => {
          m.images = [{ data: imgs[i], media_type: "image/png" }];
        });
        await route.fulfill({ response: res, json });
      });

      await page.goto("/");
      await waitForChatReady(page);
      await expect(page.getByText(/E2E-thread-scroll-A turn 59/).first()).toBeVisible({
        timeout: 20000,
      });

      const thread = page.locator(THREAD);
      const dist = () => thread.evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight);
      // Uncached M and N (Markdown reformatting late), C, B (images); cached A, B, M.
      for (const [title, marker] of [
        ["E2E thread-scroll markdown M", /E2E-thread-scroll-M turn 59/],
        ["E2E thread-scroll markdown N", /E2E-thread-scroll-N turn 59/],
        ["E2E thread-scroll plain C", /E2E-thread-scroll-C turn 59/],
        ["E2E thread-scroll images B", /E2E-thread-scroll-B turn 59/],
        ["E2E thread-scroll plain A", /E2E-thread-scroll-A turn 59/],
        ["E2E thread-scroll images B", /E2E-thread-scroll-B turn 59/],
        ["E2E thread-scroll markdown M", /E2E-thread-scroll-M turn 59/],
      ] as const) {
        await page.getByText(title, { exact: true }).first().click();
        await expect(page.getByText(marker).first()).toBeVisible({ timeout: 20000 });
        await page.waitForTimeout(2000); // images decode and grow the thread
        expect(await dist()).toBeLessThanOrEqual(4);
      }
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
    }
  });

  test("focusing an earlier link keeps it in view, and growth above a scrolled-up reader does not move them", async ({
    page,
  }) => {
    test.setTimeout(150000);
    const client = adminApiClient();
    let seeded: SeededPersona | undefined;
    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, { label: "focus" });
      const userId = await devAdminUserId(client);
      const c = seedConversation(userId, {
        title: "E2E thread-scroll focus",
        personaIds: [seeded.personaId],
      });
      seedMarkdown(userId, c.id, "E2E-thread-scroll-F");

      await page.goto("/");
      await waitForChatReady(page);
      await expect(page.getByText(/E2E-thread-scroll-F turn 59/).first()).toBeVisible({
        timeout: 20000,
      });
      await page.waitForTimeout(2500); // Markdown reformatting settles

      // Pinned at the end: focus a link far above (what Tab, find-in-page and
      // scrollIntoView do). It must end up in view, and the thread must not snap back.
      const thread = page.locator(THREAD);
      const res = await page.evaluate(async (sel) => {
        const t = document.querySelector(sel) as HTMLElement;
        const links = Array.from(t.querySelectorAll("a")) as HTMLElement[];
        const target = links[Math.floor(links.length / 3)];
        target.focus();
        await new Promise((r) => setTimeout(r, 500));
        const tr = t.getBoundingClientRect();
        const r = target.getBoundingClientRect();
        return {
          focused: document.activeElement === target,
          visible: r.bottom > tr.top && r.top < tr.bottom,
          dist: t.scrollHeight - t.scrollTop - t.clientHeight,
        };
      }, THREAD);
      expect(res.focused).toBe(true);
      expect(res.visible).toBe(true);
      expect(res.dist).toBeGreaterThan(200);

      // Scrolled up there: content growing ABOVE the viewport must not move what they see.
      const probe = () =>
        page.evaluate((sel) => {
          const t = document.querySelector(sel) as HTMLElement;
          const top = t.getBoundingClientRect().top;
          for (const a of Array.from(t.querySelectorAll("a"))) {
            const r = a.getBoundingClientRect();
            if (r.top > top && r.bottom < top + t.clientHeight) return Math.round(r.top - top);
          }
          return null;
        }, THREAD);
      const before = await probe();
      expect(before).not.toBeNull();
      await thread.evaluate((el) => {
        const spacer = document.createElement("div");
        spacer.style.height = "900px";
        el.firstElementChild?.prepend(spacer);
      });
      await page.waitForTimeout(500);
      const after = await probe();
      expect(after).toBe(before);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
    }
  });
});
