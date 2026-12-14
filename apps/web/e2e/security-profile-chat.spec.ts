import { expect, test } from "@playwright/test";
import { adminApiClient } from "../../admin/e2e/fixtures/adminApi";
import { pointModelAtMockLlm } from "../../admin/e2e/fixtures/mockLlm";
import { loginAsDevAdmin, waitForChatReady } from "./fixtures/login";
import { getMockModelId } from "./fixtures/mockModel";
import { personaCard } from "./fixtures/personaPicker";
import {
  devAdminUserId,
  type SeededPersona,
  seedPersonaForDevAdmin,
} from "./fixtures/seedPersonas";
import { sendMessage } from "./fixtures/sendMessage";
import { getCapturedTraceEvents, installChatSocketCapture } from "./fixtures/wsCapture";

/**
 * A security profile narrows the user's chat,
 * end to end on the mock LLM. The chat user is the dev admin — an ADMIN,
 * restricted by their own profile like anyone (the role only opens the
 * portal).
 *
 * One persona ATTACHES a local MCP server publishing two read-only tools
 * (`read_notes`, `delete_notes` — the persona's own run
 * works with them) and offers a skill declaring both. An admin (REST, as
 * the Security profiles page does) creates a profile denying
 * `delete_notes` and assigns it to the user. Then:
 *
 *   - `GET /api/skills` lists the skill as `restricted`, naming only
 *     `read_notes`; `GET /api/personas` lists the persona's
 *     `delete_notes` as `restricted`;
 *   - turn 1: the persona's run offers `read_notes` but NOT
 *     `delete_notes`; the model calls `read_notes`, which passes the gate
 *     (`tool_selected`) and is dispatched (`tool_called` traced). The server
 *     is a LOCAL one and a browser has no desktop, so the
 *     turn PAUSES at the call ("Needs your desktop") - expected, and not what
 *     this spec is about; the next prompt counts as Stop for it;
 *   - turn 2: the model tries `delete_notes` anyway — it is not a tool the
 *     run offers, so nothing is dispatched (no `tool_called` for it, the
 *     backend's own chokepoint also refuses it — proven in
 *     `backend/tests/integration/test_check_tool_access.py`), and the
 *     turn still ends in a normal reply: a clean refusal. A profile-denied
 *     tool is REFUSED, never paused: turn 2 shows no "Needs your desktop".
 *
 * Seeds and sweeps its own entities (`E2E Chat ` prefix; the
 * globalTeardown backstop deletes `E2E Chat %` profiles).
 */

function offeredToolNames(request: { tools?: unknown[] }): string[] {
  return (request.tools ?? []).map(
    (t) => (t as { function?: { name?: string } }).function?.name ?? ""
  );
}

test.describe("a security profile denies one tool in chat", () => {
  test("the denied tool is never offered or dispatched; the other tool on the same server is", async ({
    page,
  }) => {
    const client = adminApiClient();
    const mockLlm = await pointModelAtMockLlm(client, ["supervisor"]);
    let seeded: SeededPersona | undefined;
    let profileId: string | undefined;
    let userId: string | undefined;
    const secondReply = `E2E Chat profile second reply ${Date.now()}`;

    try {
      const mockModelId = await getMockModelId(client);
      await loginAsDevAdmin(page);
      await client.deleteAllConversations().catch(() => {});
      seeded = await seedPersonaForDevAdmin(client, mockModelId, {
        label: "security-profile-chat",
        tools: ["read_notes", "delete_notes"],
        attachServer: true,
      });
      userId = await devAdminUserId(client);
      const profile = await client.admin.createSecurityProfile({
        name: `E2E Chat profile No deletes ${Date.now()}`,
        tools: [{ mcp_server_id: seeded.serverId, mcp_tool: "delete_notes", effect: "deny" }],
      });
      profileId = profile.id;
      await client.admin.setUserSecurityProfile(userId, profile.id);

      // The persona's own run names its attached tools after the MCP tools.
      const readTool = "read_notes";
      const deleteTool = "delete_notes";

      // The listing marks the skill restricted and never names the denied tool.
      const listed = (await client.listSkills()).find((s) => s.id === seeded?.skillId);
      expect(listed?.restricted).toBe(true);
      expect(listed?.tools?.map((t) => t.mcp_tool)).toEqual(["read_notes"]);
      // The persona's attached tools: the denied one is listed restricted.
      const persona = (await client.listPersonas()).find((p) => p.id === seeded?.personaId);
      expect(persona?.servers?.[0]?.tools?.map((t) => [t.name, t.restricted ?? false])).toEqual([
        ["delete_notes", true],
        ["read_notes", false],
      ]);

      await installChatSocketCapture(page);
      await page.goto("/");
      await waitForChatReady(page);
      await expect(personaCard(page, seeded.personaName)).toHaveAttribute("aria-pressed", "true");

      // ---- turn 1: the allowed tool on the same server is called ----
      // One persona: no routing call — its own run calls the tool.
      mockLlm.script([{ type: "tool_calls", calls: [{ name: readTool, arguments: {} }] }]);
      const textarea = page.getByPlaceholder("Message…");
      await textarea.fill("Read my notes, please.");
      await textarea.press("Enter");
      // The allowed tool is local, there is no desktop: the turn pauses at it.
      await expect(page.getByText(/Needs your desktop/)).toBeVisible({ timeout: 20000 });

      const requests = mockLlm.requests();
      const turn1Count = requests.length;
      const offered = offeredToolNames(requests[0]);
      expect(offered).toContain(readTool);
      expect(offered).not.toContain(deleteTool);
      const selected = (await getCapturedTraceEvents(page, "tool_selected")).map(
        (e) => e.payload.mcp_tool
      );
      expect(selected).toEqual(["read_notes"]);
      const called = (await getCapturedTraceEvents(page, "tool_called")).map((e) => e.payload.tool);
      expect(called).toEqual(["read_notes"]);

      // ---- turn 2: the model tries the denied tool anyway ----
      mockLlm.script([
        { type: "tool_calls", calls: [{ name: deleteTool, arguments: {} }] },
        { type: "text", content: secondReply },
      ]);
      await sendMessage(page, textarea, "Now delete all my notes.");
      await expect(page.getByText(secondReply)).toBeVisible({ timeout: 15000 });
      // The denied tool was refused (never offered), not paused for a desktop.
      await expect(page.getByText(/Needs your desktop/)).toHaveCount(0);
      const calledAfter = (await getCapturedTraceEvents(page, "tool_called")).map(
        (e) => e.payload.tool
      );
      expect(calledAfter).toEqual(["read_notes"]);
      const turn2Requests = mockLlm.requests().slice(turn1Count);
      expect(offeredToolNames(turn2Requests[0])).not.toContain(deleteTool);
    } finally {
      if (userId) await client.admin.setUserSecurityProfile(userId, null).catch(() => {});
      if (profileId) await client.admin.deleteSecurityProfile(profileId).catch(() => {});
      await client.deleteAllConversations().catch(() => {});
      await seeded?.cleanup();
      await mockLlm.restore();
    }
  });
});
