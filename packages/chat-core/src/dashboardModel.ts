import type {
  ActiveTurnConfirmOut,
  ConversationActivity,
  DashboardOut,
  DashboardRun,
  EmployeePersona,
} from "@collhive/types";
import type { ToolConfirmPrompt } from "./types";

/**
 * The Dashboard: one picture of everything happening across the employee's
 * personas, derived from three things the chat already holds - `GET /api/dashboard`
 * (conversations with their dots, paused turns, automation runs), the persona list
 * (each persona's own automations) and the clock. Pure: no fetching, no React.
 */

/** How many items a section shows before "Show all". */
export const DASHBOARD_SECTION_LIMIT = 5;
/** How far ahead "Coming up" looks. */
export const DASHBOARD_COMING_UP_DAYS = 7;

export type DashboardItemKind =
  // Needs you
  | "confirm"
  | "tool_limit"
  | "question"
  | "paused"
  | "failed"
  | "automation_approval"
  | "automation_error"
  | "automation_reconsent"
  // Running now
  | "chat_running"
  | "run_running"
  // Results ready
  | "chat_ready"
  // Coming up
  | "scheduled"
  // Recently
  | "conversation"
  | "run";

export interface DashboardItem {
  key: string;
  kind: DashboardItemKind;
  title: string;
  /** The personas it belongs to (a chat can have several). */
  personaIds: string[];
  /** The time the item is ordered by (ISO), when it has one. */
  at: string | null;
  conversationId?: string;
  /** The automation's blueprint id (the automation page's key). */
  automationId?: string;
  activity?: ConversationActivity | null;
  /** A paused tool confirm: the card to show and answer. */
  confirm?: ToolConfirmPrompt;
  /** An automation run's status word. */
  runStatus?: string;
  runId?: string;
  tokenUsage?: Record<string, unknown> | null;
}

export interface DashboardSection {
  /** Every item, in order; the view shows the first five until "Show all". */
  items: DashboardItem[];
  total: number;
}

export interface DashboardModel {
  needsYou: DashboardSection;
  running: DashboardSection;
  ready: DashboardSection;
  comingUp: DashboardSection;
  /** The last five conversations and the last five automation runs. */
  recentConversations: DashboardItem[];
  recentRuns: DashboardItem[];
  /** The badge: how many items need the employee. */
  needsCount: number;
  /** The server cut the conversation list: the counts of the conversation-fed
   * sections and the badge are lower bounds (shown "200+"). */
  countsCut: boolean;
}

/** A count as the view prints it: "12", or "12+" when the list was cut. */
export function countLabel(n: number, cut: boolean): string {
  return cut ? `${n}+` : String(n);
}

function section(items: DashboardItem[]): DashboardSection {
  return { items, total: items.length };
}

/** A stored tool card, as the prompt the conversation's own card component takes. */
export function confirmToPrompt(confirm: ActiveTurnConfirmOut): ToolConfirmPrompt {
  return {
    requestId: confirm.request_id,
    tool: confirm.tool,
    server: confirm.server,
    arguments: (confirm.arguments ?? []).map((a) => ({
      name: a.name,
      value: a.value,
      truncated: a.truncated === true,
    })),
    moreArguments: confirm.more_arguments ?? 0,
    dontAskAgainOffered: confirm.dont_ask_again_offered === true,
    destructive: confirm.destructive === true,
  };
}

function byTimeDesc(a: DashboardItem, b: DashboardItem): number {
  return (b.at ?? "").localeCompare(a.at ?? "");
}

function byTimeAsc(a: DashboardItem, b: DashboardItem): number {
  return (a.at ?? "").localeCompare(b.at ?? "");
}

function runItem(run: DashboardRun, kind: "run" | "run_running"): DashboardItem {
  return {
    key: `run:${run.run_id}`,
    kind,
    title: run.display_name,
    personaIds: run.persona_id ? [run.persona_id] : [],
    at: run.started_at,
    automationId: run.automation_id,
    conversationId: run.conversation_id ?? undefined,
    runStatus: run.status,
    runId: run.run_id,
    tokenUsage: run.token_usage ?? null,
  };
}

const UNTITLED = "Untitled conversation";

export function deriveDashboard(
  data: DashboardOut | null,
  personas: EmployeePersona[],
  now: Date = new Date()
): DashboardModel {
  const needs: DashboardItem[] = [];
  const running: DashboardItem[] = [];
  const ready: DashboardItem[] = [];
  const recentConversations: DashboardItem[] = [];

  for (const row of data?.conversations ?? []) {
    const c = row.conversation;
    const base = {
      key: `conversation:${c.id}`,
      title: c.title ?? UNTITLED,
      personaIds: (c.personas ?? []).map((p) => p.id),
      at: c.last_message_at,
      conversationId: c.id,
      activity: c.activity ?? null,
    };
    if (c.activity === "needs_input") {
      const reason = row.pause?.reason;
      const confirm = row.pause?.confirm;
      const kind: DashboardItemKind =
        reason === "tool_confirm" && confirm
          ? "confirm"
          : reason === "tool_limit"
            ? "tool_limit"
            : reason === "user_choice"
              ? "question"
              : "paused";
      needs.push({ ...base, kind, confirm: confirm ? confirmToPrompt(confirm) : undefined });
    } else if (c.activity === "failed") {
      needs.push({ ...base, kind: "failed" });
    } else if (c.activity === "busy") {
      running.push({ ...base, kind: "chat_running" });
    } else if (c.activity === "ready") {
      ready.push({ ...base, kind: "chat_ready" });
    }
    // An automation's own run log is no conversation of the employee's.
    if (!c.is_monitoring) recentConversations.push({ ...base, kind: "conversation" });
  }

  for (const run of data?.running_runs ?? []) running.push(runItem(run, "run_running"));

  // Automations: the persona list already carries each one's state and next run.
  const seen = new Set<string>();
  const comingUp: DashboardItem[] = [];
  const from = now.getTime();
  const horizon = from + DASHBOARD_COMING_UP_DAYS * 86_400_000;
  for (const persona of personas) {
    for (const a of persona.automations ?? []) {
      if (seen.has(a.blueprint_id)) continue;
      seen.add(a.blueprint_id);
      const base = {
        key: `automation:${a.blueprint_id}`,
        title: a.display_name,
        personaIds: [persona.id],
        at: a.next_run_at ?? null,
        automationId: a.blueprint_id,
      };
      if (a.status === "paused_reconsent") {
        needs.push({ ...base, kind: "automation_reconsent", at: null });
      } else if (a.status === "error") {
        needs.push({ ...base, kind: "automation_error", at: null });
      } else if (a.needs_tool_approval) {
        needs.push({ ...base, kind: "automation_approval", at: null });
      }
      if (a.enabled && a.status === "active" && a.next_run_at) {
        const t = new Date(a.next_run_at).getTime();
        if (!Number.isNaN(t) && t >= from && t <= horizon)
          comingUp.push({ ...base, kind: "scheduled" });
      }
    }
  }

  needs.sort(byTimeDesc);
  running.sort(byTimeDesc);
  ready.sort(byTimeDesc);
  comingUp.sort(byTimeAsc);
  recentConversations.sort(byTimeDesc);
  const recentRuns = (data?.recent_runs ?? [])
    .map((r) => runItem(r, "run"))
    .sort(byTimeDesc)
    .slice(0, DASHBOARD_SECTION_LIMIT);

  return {
    needsYou: section(needs),
    running: section(running),
    ready: section(ready),
    comingUp: section(comingUp),
    recentConversations: recentConversations.slice(0, DASHBOARD_SECTION_LIMIT),
    recentRuns,
    needsCount: needs.length,
    countsCut: data?.truncated === true,
  };
}
