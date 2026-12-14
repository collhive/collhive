import type { CollHiveClient } from "@collhive/api-client";

/**
 * Seeds ONE persona (on the mock model, plus one skill on a `local`-kind
 * MCP server, attached to the persona at creation via `persona_id` —
 * there are no skill groups) for a chat-turn spec that
 * needs to distinguish MULTIPLE personas by name — the persona-selection
 * and handoff specs — as opposed to `seedChatSkillForDevAdmin`
 * (`fixtures/seedChatSkill.ts`), which seeds exactly one, always-connected
 * persona for the routing smoke spec.
 *
 * **Access is persona CONNECTIONS only.** A user
 * reaches a skill iff a persona they are connected to (`user_personas`)
 * offers it — role grants no longer grant anything. So "make this persona
 * usable by the dev admin" means connecting the dev-admin USER to the
 * persona, exactly what an admin does on the Users page
 * (`POST /api/admin/users/{user_id}/personas/{persona_id}`). The backend
 * connects the dev admin to every persona that exists when it is first
 * created and at each boot with `DEV_AUTH_BYPASS` on — but a persona a spec
 * seeds AFTER boot is NOT auto-connected, so this fixture connects it
 * explicitly unless `connect: false` (a deliberately UNCONNECTED persona
 * for a negative case).
 *
 * Same "why the tool is never actually dispatched" reasoning as
 * `seedChatSkillForDevAdmin` applies unchanged — see that fixture's own
 * docstring.
 */
export interface SeededPersona {
  personaId: string;
  personaName: string;
  skillId: string;
  /**
   * The skill's slug (`skills.name`) — what the routing call's `route` tool
   * takes as `skill_name`, and `consult_persona` as `skill`.
   */
  skillName: string;
  /** The skill's display name — what the `/` picker lists. */
  skillDisplayName: string;
  serverId: string;
  cleanup(): Promise<void>;
}

/** The dev-admin identity's own `users.id` (the `"dev"` bearer token authenticates as it). */
export async function devAdminUserId(client: CollHiveClient): Promise<string> {
  const me = await client.getMe();
  return me.id;
}

/** Connects the dev-admin user to *personaId*, as an admin would on the Users page. */
export async function connectDevAdmin(client: CollHiveClient, personaId: string): Promise<void> {
  await client.admin.connectUserPersona(await devAdminUserId(client), personaId);
}

/** Disconnects the dev-admin user from *personaId*. */
export async function disconnectDevAdmin(client: CollHiveClient, personaId: string): Promise<void> {
  await client.admin.disconnectUserPersona(await devAdminUserId(client), personaId);
}

export async function seedPersonaForDevAdmin(
  client: CollHiveClient,
  mockModelId: string,
  opts: {
    label: string;
    connect?: boolean;
    /**
     * The tools the server's manifest declares and the skill uses — default `["mock_tool"]`. With more than one, the model-facing
     * tool names are `${skillName}__${tool}`. All read-only.
     */
    tools?: string[];
    /**
     * Also attach the server to the persona (`persona_servers`,
     * every manifest tool) — what a persona's OWN run registers. Off by
     * default: a persona with no attachment answers tool-less, and a skill
     * is then reached only when the employee invokes it.
     */
    attachServer?: boolean;
    /** The seeded skill's `instructions` (the invoked skill's task text). */
    instructions?: string;
  }
): Promise<SeededPersona> {
  const connect = opts.connect ?? true;
  const toolNames = opts.tools ?? ["mock_tool"];
  const suffix = `${opts.label}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;

  const server = await client.admin.createLocalMcpServer({
    display_name: `E2E Chat Persona Server ${suffix}`,
    command: "true", // never actually spawned — this tool is never dispatched
    args: [],
    declared_manifest: {
      tools: toolNames.map((name) => ({
        name,
        description: "E2E mock tool — a local tool the web app cannot actually dispatch.",
        inputSchema: { type: "object", properties: {} },
        // Read-only, so a failed dispatch (the web app has no desktop
        // relay) is fed back to the model under the default
        // `retry_read_only` tool-error policy instead of ending the turn.
        annotations: { readOnlyHint: true },
      })),
    },
  });

  let persona: Awaited<ReturnType<CollHiveClient["admin"]["createPersona"]>> | undefined;
  let skill: Awaited<ReturnType<CollHiveClient["admin"]["createSkill"]>> | undefined;
  const cleanup = async () => {
    // FK-safe order: the skill (skill_tools / persona_skills CASCADE),
    // then the persona (its user_personas connections and persona_servers
    // CASCADE), then the server (skill_tools RESTRICT it while a skill
    // declares it).
    if (skill) await client.admin.deleteSkill(skill.id).catch(() => {});
    if (persona) await client.admin.deletePersona(persona.id).catch(() => {});
    await client.admin.deleteLocalMcpServer(server.id).catch(() => {});
  };

  try {
    persona = await client.admin.createPersona({
      name: `E2E Chat Persona ${suffix}`,
      models: [{ model_id: mockModelId }],
    });

    skill = await client.admin.createSkill({
      display_name: `E2E Chat Persona Skill ${suffix}`,
      persona_id: persona.id,
      ...(opts.instructions ? { instructions: opts.instructions } : {}),
      tools: toolNames.map((name) => ({
        mcp_server_id: server.mcp_server_id,
        mcp_tool: name,
        mutating: false,
      })),
    });

    if (opts.attachServer) {
      await client.admin.setPersonaServer(persona.id, server.mcp_server_id, { tool_names: null });
    }
    if (connect) await connectDevAdmin(client, persona.id);

    return {
      personaId: persona.id,
      personaName: persona.name,
      skillId: skill.id,
      skillName: skill.name,
      skillDisplayName: skill.display_name,
      serverId: server.mcp_server_id,
      cleanup,
    };
  } catch (err) {
    await cleanup();
    throw err;
  }
}
