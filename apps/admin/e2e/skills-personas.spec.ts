import { expect, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { seedEmployeeSession } from "./fixtures/db";
import { loginAsDevAdmin } from "./fixtures/login";

/**
 * Skill groups are gone.
 *
 * Skills page: one flat list; each row names the personas offering the
 * skill ("No persona" when none) and there is no group affordance left.
 *
 * Personas page: an employee's taught skill (it lives on its
 * home persona, no private persona exists) is invisible to the admin. The
 * Enabled toggle disables a persona (Disabled pill; the API reads
 * enabled=false).
 */
const BACKEND = process.env.E2E_BACKEND_URL ?? "http://localhost:8000";

test.describe("Skills page without groups", () => {
  test("rows name the personas offering each skill; an unattached skill reads 'No persona'; no group UI", async ({
    page,
  }) => {
    const client = adminApiClient();
    const stamp = Date.now();
    let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;
    const skillIds: string[] = [];
    try {
      deps = await seedMinimalSkillDependencies(client);
      const offered = await client.admin.createSkill({
        display_name: `E2E skills-personas Offered ${stamp}`,
        persona_id: deps.persona.id,
        tools: [{ mcp_server_id: deps.server.id, mcp_tool: "e2e_skills_offered" }],
      });
      skillIds.push(offered.id);
      const loose = await client.admin.createSkill({
        display_name: `E2E skills-personas Loose ${stamp}`,
        tools: [{ mcp_server_id: deps.server.id, mcp_tool: "e2e_skills_loose" }],
      });
      skillIds.push(loose.id);
      expect((offered.personas ?? []).map((p) => p.id)).toEqual([deps.persona.id]);
      expect(loose.personas ?? []).toEqual([]);

      await loginAsDevAdmin(page);
      await page.goto("/admin/automations/skills");

      await expect(page.getByTestId(`skill-personas-${offered.id}`)).toContainText(
        deps.persona.name
      );
      await expect(page.getByTestId(`skill-personas-${loose.id}`)).toContainText("No persona");
      await expect(page.locator('[data-agent-id="btn-create-skill"]').first()).toBeVisible();
      await expect(page.getByText(/skill group/i)).toHaveCount(0);
      await expect(page.getByRole("button", { name: /New Group/i })).toHaveCount(0);

      // The filter finds a skill by its tool name.
      await page.getByPlaceholder("Filter by skill or tool…").fill("e2e_skills_loose");
      await expect(page.getByTestId(`skill-row-${loose.id}`)).toBeVisible();
      await expect(page.getByTestId(`skill-row-${offered.id}`)).toHaveCount(0);
    } finally {
      for (const id of skillIds) await client.admin.deleteSkill(id).catch(() => {});
      await deps?.cleanup();
    }
  });
});

test.describe("Personas page: no private personas, and the Enabled toggle", () => {
  test("an employee's taught skill is invisible to the admin: no private persona, no owner, not counted or listed", async ({
    page,
  }) => {
    const client = adminApiClient();
    const stamp = Date.now();
    let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;
    let employee: Awaited<ReturnType<typeof seedEmployeeSession>> | undefined;
    let shared: Awaited<ReturnType<typeof client.admin.createSkill>> | undefined;
    let local: Awaited<ReturnType<typeof client.admin.createLocalMcpServer>> | undefined;
    try {
      deps = await seedMinimalSkillDependencies(client);
      shared = await client.admin.createSkill({
        display_name: `E2E skills-personas Shared ${stamp}`,
        persona_id: deps.persona.id,
        tools: [{ mcp_server_id: deps.server.id, mcp_tool: "e2e_skills_tool" }],
      });
      // A local server whose declared manifest has a tool the persona can
      // attach (the teach checklist is the persona's attached tools).
      local = await client.admin.createLocalMcpServer({
        display_name: `E2E skills-personas Local ${stamp}`,
        command: "true",
        args: [],
        declared_manifest: {
          tools: [
            {
              name: "e2e_skills_tool",
              description: "E2E tool",
              inputSchema: { type: "object", properties: {} },
              annotations: { readOnlyHint: true },
            },
          ],
        },
      });
      employee = await seedEmployeeSession();
      await client.admin.connectUserPersona(employee.userId, deps.persona.id);
      const personasBefore = await client.admin.listPersonas();

      // The employee teaches a skill on the shared persona (it lives on that persona, no private persona is created). The
      // persona must attach the server for its tool to be teachable.
      await client.admin.setPersonaServer(deps.persona.id, local.mcp_server_id, {
        tool_names: null,
      });
      const taughtName = `E2E skills-personas Taught ${stamp}`;
      const res = await fetch(`${BACKEND}/api/skills`, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${employee.token}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          display_name: taughtName,
          persona_id: deps.persona.id,
          tools: [{ mcp_server_id: local.mcp_server_id, mcp_tool: "e2e_skills_tool" }],
        }),
      });
      expect(res.status).toBe(201);
      const taught: { persona_ids: string[]; personal: boolean } = await res.json();
      expect(taught.personal).toBe(true);
      expect(taught.persona_ids).toEqual([deps.persona.id]);

      // No new persona, no owner field on any row, the shared skill count
      // unchanged, and the skill is in no admin listing.
      const personasAfter = await client.admin.listPersonas();
      expect(personasAfter.map((p) => p.id).sort()).toEqual(personasBefore.map((p) => p.id).sort());
      expect(personasAfter.every((p) => !("owner_user_id" in p) && !("owner_email" in p))).toBe(
        true
      );
      const row = personasAfter.find((p) => p.id === deps?.persona.id);
      expect(row?.skill_count).toBe(1);
      const detail = await client.admin.getPersona(deps.persona.id);
      expect((detail.skills ?? []).map((sk) => sk.display_name)).toEqual([shared.display_name]);

      await loginAsDevAdmin(page);
      await page.goto("/admin/personas");
      await expect(page.locator(`[data-agent-id="${deps.persona.id}"]`)).toBeVisible();
      await expect(page.getByLabel("Show private personas")).toHaveCount(0);
      await expect(page.getByRole("columnheader", { name: "Owner" })).toHaveCount(0);
      await expect(page.getByText("My skills")).toHaveCount(0);

      await page.goto("/admin/automations/skills");
      await expect(page.getByText(shared.display_name)).toBeVisible();
      await expect(page.getByText(taughtName)).toHaveCount(0);
    } finally {
      // Deleting the home persona cascades the employee's personal skill.
      await employee?.cleanup().catch(() => {});
      if (shared) await client.admin.deleteSkill(shared.id).catch(() => {});
      await deps?.cleanup();
      if (local) await client.admin.deleteLocalMcpServer(local.id).catch(() => {});
    }
  });

  test("the Enabled toggle disables a persona: Disabled pill, enabled=false over the API", async ({
    page,
  }) => {
    const client = adminApiClient();
    let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;
    try {
      deps = await seedMinimalSkillDependencies(client);
      await loginAsDevAdmin(page);
      await page.goto(`/admin/personas?persona=${deps.persona.id}`);
      await page.getByRole("button", { name: `Actions for ${deps.persona.name}` }).click();
      await page.getByRole("menuitem", { name: "Edit" }).click();
      const toggle = page.locator(`#form-persona-enabled-${deps.persona.id}`);
      await expect(toggle).toHaveAttribute("aria-checked", "true");
      await toggle.click();
      await page.getByRole("button", { name: "Save", exact: true }).click();

      await expect(page.getByTestId(`persona-disabled-${deps.persona.id}`)).toBeVisible();
      const personaId = deps.persona.id;
      await expect.poll(async () => (await client.admin.getPersona(personaId)).enabled).toBe(false);
    } finally {
      await deps?.cleanup();
    }
  });
});
