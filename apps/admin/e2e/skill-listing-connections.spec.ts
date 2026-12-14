import { expect, test } from "@playwright/test";
import { adminApiClient, seedMinimalSkillDependencies } from "./fixtures/adminApi";
import { seedEmployeeSession } from "./fixtures/db";

/**
 * REST-level, not UI — pins a fact rather than exercising a page.
 * Supersedes the earlier two-gate listing spec:
 * access is persona CONNECTIONS only — a user reaches a skill iff a persona
 * they are connected to (`user_personas`) offers it (`persona_skills`), and
 * `GET /api/skills` lists exactly that set, so the listing agrees with
 * dispatch. With no connection a plain `role: "user"` account lists
 * nothing (role grants are gone entirely). See
 * ARCHITECTURE.md's RBAC section.
 */
test.describe("GET /api/skills lists a skill only when a connected persona offers it", () => {
  test(
    "no connection lists nothing; connecting the user to a persona lists exactly that " +
      "persona's skills; disconnecting removes them again",
    async () => {
      const client = adminApiClient();
      const stamp = Date.now();
      let deps: Awaited<ReturnType<typeof seedMinimalSkillDependencies>> | undefined;
      let offered: Awaited<ReturnType<typeof client.admin.createSkill>> | undefined;
      let otherPersona: Awaited<ReturnType<typeof client.admin.createPersona>> | undefined;
      let otherSkill: Awaited<ReturnType<typeof client.admin.createSkill>> | undefined;
      let employee: Awaited<ReturnType<typeof seedEmployeeSession>> | undefined;

      // Seeding lives INSIDE the try so a throw partway through still runs
      // the finally below (globalTeardown's prefix sweep is the backstop).
      try {
        deps = await seedMinimalSkillDependencies(client);
        // Attached to the seed persona at creation (`persona_id`).
        offered = await client.admin.createSkill({
          display_name: `E2E Connection-Offered Skill ${stamp}`,
          persona_id: deps.persona.id,
          tools: [{ mcp_server_id: deps.server.id, mcp_tool: "e2e_tool_offered" }],
        });
        // A second persona whose skill the user is never connected to —
        // proves the listing filters rather than returning every skill.
        otherPersona = await client.admin.createPersona({
          name: `E2E Unconnected Persona ${stamp}`,
          models: [{ model_id: deps.model.id }],
        });
        otherSkill = await client.admin.createSkill({
          display_name: `E2E Unconnected Skill ${stamp}`,
          persona_id: otherPersona.id,
          tools: [{ mcp_server_id: deps.server.id, mcp_tool: "e2e_tool_other" }],
        });
        const persona = deps.persona;

        employee = await seedEmployeeSession();
        const employeeToken = employee.token;

        // The employee-facing `GET /api/skills` (backend/api/employee.py),
        // with the employee's own minted bearer — plain `fetch`, since the
        // token isn't the api-client's own `getToken()`.
        const listSkillIds = async (): Promise<string[]> => {
          const res = await fetch(
            `${process.env.E2E_BACKEND_URL ?? "http://localhost:8000"}/api/skills`,
            { headers: { Authorization: `Bearer ${employeeToken}` } }
          );
          expect(res.status).toBe(200);
          const listed: { id: string }[] = await res.json();
          return listed.map((s) => s.id);
        };

        // No connection: nothing listed.
        const beforeIds = await listSkillIds();
        expect(beforeIds).not.toContain(offered.id);
        expect(beforeIds).not.toContain(otherSkill.id);

        // Connect the employee to ONE persona: exactly its skill is listed.
        await client.admin.connectUserPersona(employee.userId, persona.id);
        const connectedIds = await listSkillIds();
        expect(connectedIds).toContain(offered.id);
        expect(connectedIds).not.toContain(otherSkill.id);

        // Disconnect: gone again.
        await client.admin.disconnectUserPersona(employee.userId, persona.id);
        const afterIds = await listSkillIds();
        expect(afterIds).not.toContain(offered.id);
        expect(afterIds).not.toContain(otherSkill.id);
      } finally {
        await employee?.cleanup().catch(() => {});
        if (offered) await client.admin.deleteSkill(offered.id).catch(() => {});
        if (otherSkill) await client.admin.deleteSkill(otherSkill.id).catch(() => {});
        if (otherPersona) await client.admin.deletePersona(otherPersona.id).catch(() => {});
        await deps?.cleanup();
      }
    }
  );
});
