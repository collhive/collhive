import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId, toolEnum } from "./fixtures/mockModel";
import { selectPersona } from "./fixtures/personaPicker";
import { type SeededPersona, seedPersonaForDevAdmin } from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";
import {
  getCapturedChatFrames,
  getCapturedTraceEvents,
  installChatSocketCapture,
} from "./fixtures/wsCapture";

/**
 * The dispatch flip, end to end in the
 * employee web app on the shared mock LLM.
 *
 *   1. One selected persona that ATTACHES a server: no routing call at all
 *      — the persona's own run is offered the attached tool, calls it
 *      (`tool_selected`, then `tool_called`). The seeded server is a LOCAL one
 *      and a browser has no desktop, so the turn PAUSES at
 *      the call ("Needs your desktop"; Stop ends it). Its own words are checked
 *      in a second test, with no tool call: the answer streams in several
 *      `text_chunk` frames on one `turn_id` — the client's own turn id, echoed
 *      — and the bubble shows a partial answer BEFORE the
 *      `response` frame arrives.
 *   2. Two selected personas, one skill invoked through the composer's `/`
 *      picker: still no routing call — the invocation names the persona —
 *      and the skill's instructions reach the run. The NEXT message,
 *      without the chip, is routed again (an invoked skill lasts one turn).
 *
 * Each test seeds and sweeps its own entities (`E2E Chat ` prefix,
 * `globalTeardown.ts` backstop).
 */

interface CapturedRequest {
  tools?: unknown[];
  messages?: { role?: string; content?: unknown }[];
}

function offeredToolNames(request: CapturedRequest): string[] {
  return (request.tools ?? []).map(
    (t) => (t as { function?: { name?: string } }).function?.name ?? ""
  );
}

function systemText(request: CapturedRequest): string {
  return (request.messages ?? [])
    .filter((m) => m.role === "system")
    .map((m) => (typeof m.content === "string" ? m.content : JSON.stringify(m.content)))
    .join("\n");
}

test.describe("a persona runs with its attached tools; skills are invoked", () => {
  test("one selected persona calls its attached tool with no routing call (a local tool with no desktop pauses)", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, {
        label: "tool",
        tools: ["lookup_account"],
        attachServer: true,
      });

      await installChatSocketCapture(page);
      await page.goto("/");
      await waitForChatReady(page);
      await selectPersona(page, seeded.personaName);

      // The seeded server is a LOCAL one (a tool only the desktop app can run). A
      // browser has no desktop, so the turn pauses at the call
      // instead of failing it: "Needs your desktop", with Stop.
      mockLlm.script([{ type: "tool_calls", calls: [{ name: "lookup_account", arguments: {} }] }]);
      const textarea = page.getByPlaceholder("Message…");
      await textarea.fill("Look up the Meridian account.");
      await textarea.press("Enter");
      await expect(page.getByText(/Needs your desktop/)).toBeVisible({ timeout: 20000 });

      // No routing call: the persona's own run made the one request, and it
      // offered the attached tool under its MCP name.
      const requests = [...mockLlm.requests()] as CapturedRequest[];
      expect(requests).toHaveLength(1);
      expect(toolEnum(requests[0], "route", "persona_id")).toBeUndefined();
      expect(offeredToolNames(requests[0])).toEqual(["lookup_account"]);

      const routed = await getCapturedTraceEvents(page, "group_routed");
      expect(routed.at(-1)?.payload.reason).toBe("single_persona");
      const selected = await getCapturedTraceEvents(page, "tool_selected");
      expect(selected.map((e) => e.payload)).toEqual([
        expect.objectContaining({ persona_name: seeded.personaName, mcp_tool: "lookup_account" }),
      ]);
      const called = await getCapturedTraceEvents(page, "tool_called");
      expect(called.map((e) => e.payload.tool)).toEqual(["lookup_account"]);
      expect(called[0].sequence).toBeGreaterThan(selected[0].sequence);
      // No skill was selected - the persona called its own tool.
      expect(await getCapturedTraceEvents(page, "skill_selected")).toEqual([]);

      // Stop ends the paused turn ("You stopped this turn.").
      await page.getByRole("button", { name: "Stop", exact: true }).click();
      await expect(page.getByText("You stopped this turn.")).toBeVisible({ timeout: 15000 });
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });

  test("a persona's answer streams in several chunks on the client's own turn id, with no routing call", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    // Longer than the backend's stream hold-back (STREAM_TEXT_HOLDBACK_CHARS).
    const replyText = `E2E Chat dispatch streamed reply ${Date.now()}: the Meridian account renewed in March for three years, owned by Dana, with the support tier unchanged. The uplift is ten percent on the platform fee, billed annually in advance, and the next review is due in September.`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      // (No tool is called here: the answer is the persona's own words.)
      seeded = await seedPersonaForDevAdmin(client, mockModelId, {
        label: "stream",
        tools: ["lookup_account"],
        attachServer: true,
      });

      await installChatSocketCapture(page);
      await page.goto("/");
      await waitForChatReady(page);
      await selectPersona(page, seeded.personaName);

      mockLlm.script([{ type: "text", content: replyText, chunkSize: 12, chunkDelayMs: 120 }]);
      const textarea = page.getByPlaceholder("Message…");
      await textarea.fill("Tell me about the Meridian account.");
      await textarea.press("Enter");

      // Progressive rendering: while no `response` frame has arrived, the page
      // already shows the answer's first part (the backend holds back its first
      // 120 characters, then streams) but not the whole of it.
      await page.waitForFunction(
        ({ head, full }) => {
          const frames =
            (window as unknown as { __e2eChatFrames?: { type?: string }[] }).__e2eChatFrames ?? [];
          if (frames.some((f) => f.type === "response")) return false;
          const text = document.body.innerText;
          return text.includes(head) && !text.includes(full);
        },
        { head: replyText.slice(0, 120), full: replyText },
        { timeout: 15000 }
      );
      await expect(page.getByText(replyText)).toBeVisible({ timeout: 15000 });

      // No routing call: the persona's own run made the only request.
      const requests = [...mockLlm.requests()] as CapturedRequest[];
      expect(requests).toHaveLength(1);
      expect(toolEnum(requests[0], "route", "persona_id")).toBeUndefined();

      // The answer streamed: several text_chunk frames, one turn id, whose
      // concatenation is the answer.
      const chunks = (await getCapturedChatFrames(page)).filter(
        (f): f is { type: string; content: string; turn_id: string } =>
          (f as { type?: string }).type === "text_chunk"
      );
      expect(chunks.length).toBeGreaterThan(1);
      expect(chunks.map((c) => c.content).join("")).toBe(replyText);
      expect(new Set(chunks.map((c) => c.turn_id)).size).toBe(1);
      const responses = (await getCapturedChatFrames(page)).filter(
        (f): f is { type: string; turn_id: string } => (f as { type?: string }).type === "response"
      );
      expect(responses.at(-1)?.turn_id).toBe(chunks[0].turn_id);
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });

  test("a skill invoked through `/` runs under its persona with no routing call — for one turn", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let personaA: SeededPersona | undefined;
    let personaB: SeededPersona | undefined;
    const instructions = `Answer in exactly one sentence ${Date.now()}.`;
    const skillReply = `E2E Chat dispatch skill reply ${Date.now()}`;
    const routedReply = `E2E Chat dispatch routed reply ${Date.now()}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      personaA = await seedPersonaForDevAdmin(client, mockModelId, { label: "dispatch-a" });
      personaB = await seedPersonaForDevAdmin(client, mockModelId, {
        label: "dispatch-b",
        instructions,
      });

      await installChatSocketCapture(page);
      await page.goto("/");
      await waitForChatReady(page);
      await selectPersona(page, personaA.personaName);
      await selectPersona(page, personaB.personaName);

      // `/` lists both selected personas' skills; filter to B's and pick it.
      const textarea = page.getByPlaceholder("Message…");
      await textarea.fill("/");
      const picker = page.getByTestId("skill-picker");
      await expect(picker).toContainText(personaA.skillDisplayName);
      await expect(picker).toContainText(personaB.skillDisplayName);
      await textarea.fill(`/${personaB.skillName}`);
      await expect(picker.getByTestId("skill-picker-row")).toHaveCount(1);
      await textarea.press("Enter");
      const chip = page.getByTestId("invoked-skill-chip");
      await expect(chip).toContainText(personaB.skillDisplayName);
      await expect(chip).toContainText(personaB.personaName);

      mockLlm.script([{ type: "text", content: skillReply }]);
      await sendMessage(page, textarea, "Summarise the renewal.");
      await expect(page.getByText(skillReply)).toBeVisible({ timeout: 15000 });
      await expect(chip).toHaveCount(0);

      // Two personas selected, yet no routing call: the skill's run is the
      // only request, with the skill's instructions in its system prompt.
      const turn1 = [...mockLlm.requests()] as CapturedRequest[];
      expect(turn1).toHaveLength(1);
      expect(toolEnum(turn1[0], "route", "persona_id")).toBeUndefined();
      expect(systemText(turn1[0])).toContain(instructions);
      const routed = await getCapturedTraceEvents(page, "group_routed");
      expect(routed.at(-1)?.payload.reason).toBe("skill_invoked");
      expect(routed.at(-1)?.payload.persona_id).toBe(personaB.personaId);
      expect(routed.at(-1)?.payload.skill_id).toBe(personaB.skillId);

      // The next message carries no skill: the Supervisor picks a persona.
      mockLlm.script([
        {
          type: "tool_calls",
          calls: [{ name: "route", arguments: { persona_id: personaA.personaId } }],
        },
        { type: "text", content: routedReply },
      ]);
      await sendMessage(page, textarea, "And who owns it?");
      await expect(page.getByText(routedReply)).toBeVisible({ timeout: 15000 });
      const turn2 = ([...mockLlm.requests()] as CapturedRequest[]).slice(turn1.length);
      expect(turn2).toHaveLength(2);
      expect(toolEnum(turn2[0], "route", "persona_id")?.sort()).toEqual(
        [personaA.personaId, personaB.personaId].sort()
      );
      expect(systemText(turn2[1])).not.toContain(instructions);
      const routedAgain = await getCapturedTraceEvents(page, "group_routed");
      expect(routedAgain.at(-1)?.payload.reason).toBe("routed");
    } finally {
      await client.deleteAllConversations().catch(() => {});
      await personaA?.cleanup();
      await personaB?.cleanup();
      await mockLlm.restore();
    }
  });
});
