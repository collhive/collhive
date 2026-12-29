import type {
  SecurityProfileCreate,
  SecurityProfileResponse,
  SecurityProfileUpdate,
} from "@collhive/types";

export type Effect = "allow" | "deny";

export const EFFECT_OPTIONS = [
  { value: "allow" as const, label: "Allow" },
  { value: "deny" as const, label: "Deny" },
];

export interface ServerEntryDraft {
  mcp_server_id: string;
  effect: Effect;
}

export interface ToolEntryDraft {
  mcp_server_id: string;
  mcp_tool: string;
  effect: Effect;
}

/** The editable shape of one security profile. */
export interface ProfileDraft {
  name: string;
  description: string;
  /** Whitelist mode for the server list. Profiles
   * restrict servers and tools only — no skill list (migration 0109). */
  restrict_servers: boolean;
  /** Employees may stop being asked for a tool from its approval card. */
  allow_dont_ask_again: boolean;
  /** The assistant may ask these employees for a secret (a password, a code) a tool uses. */
  allow_secret_questions: boolean;
  chat_policy_override: boolean;
  chat_policy_enabled: boolean;
  chat_policy_whitelist: string;
  chat_policy_blacklist: string;
  chat_policy_refusal_message: string;
  servers: ServerEntryDraft[];
  tools: ToolEntryDraft[];
}

export function emptyDraft(): ProfileDraft {
  return {
    name: "",
    description: "",
    restrict_servers: false,
    allow_dont_ask_again: true,
    allow_secret_questions: true,
    chat_policy_override: false,
    chat_policy_enabled: false,
    chat_policy_whitelist: "",
    chat_policy_blacklist: "",
    chat_policy_refusal_message: "",
    servers: [],
    tools: [],
  };
}

export function draftFromProfile(p: SecurityProfileResponse): ProfileDraft {
  return {
    name: p.name,
    description: p.description ?? "",
    restrict_servers: p.restrict_servers,
    allow_dont_ask_again: p.allow_dont_ask_again ?? true,
    allow_secret_questions: p.allow_secret_questions ?? true,
    chat_policy_override: p.chat_policy_override ?? false,
    chat_policy_enabled: p.chat_policy_enabled ?? false,
    chat_policy_whitelist: p.chat_policy_whitelist ?? "",
    chat_policy_blacklist: p.chat_policy_blacklist ?? "",
    chat_policy_refusal_message: p.chat_policy_refusal_message ?? "",
    servers: p.servers.map((e) => ({
      mcp_server_id: e.mcp_server_id,
      effect: e.effect,
    })),
    tools: p.tools.map((e) => ({
      mcp_server_id: e.mcp_server_id,
      mcp_tool: e.mcp_tool,
      effect: e.effect,
    })),
  };
}

function textOrNull(value: string): string | null {
  const trimmed = value.trim();
  return trimmed ? trimmed : null;
}

/** The request body for both create and update — lists are written whole. */
export function draftToBody(d: ProfileDraft): SecurityProfileCreate & SecurityProfileUpdate {
  return {
    name: d.name.trim(),
    description: textOrNull(d.description),
    restrict_servers: d.restrict_servers,
    allow_dont_ask_again: d.allow_dont_ask_again,
    allow_secret_questions: d.allow_secret_questions,
    chat_policy_override: d.chat_policy_override,
    chat_policy_enabled: d.chat_policy_enabled,
    chat_policy_whitelist: textOrNull(d.chat_policy_whitelist),
    chat_policy_blacklist: textOrNull(d.chat_policy_blacklist),
    chat_policy_refusal_message: textOrNull(d.chat_policy_refusal_message),
    servers: d.servers,
    tools: d.tools,
  };
}
