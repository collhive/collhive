"use client";

import type {
  AuditEventResponse,
  AutomationRunsSummary,
  BackendSchemasSkillsSkillResponse,
  BlueprintAdminListItem,
  PersonaListItem,
  ProviderResponse,
} from "@collhive/types";
import { Cpu, Plus, ScrollText, Server, UserPlus, Zap } from "lucide-react";
import { useRouter } from "next/navigation";
import type { CSSProperties } from "react";
import { useCallback, useEffect, useState } from "react";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { useClient } from "@/lib/client";
import { Btn } from "./_components/Btn";
import { Card } from "./_components/Card";
import { ChatRunnersPanel } from "./_components/ChatRunnersPanel";
import { MetricCard } from "./_components/MetricCard";
import { PageHeader } from "./_components/PageHeader";
import { Pill } from "./_components/Pill";
import { PlatformStatusPill } from "./_components/PlatformStatusPill";
import { RunningVersion } from "./_components/RunningVersion";
import { StatusBadge } from "./_components/StatusBadge";
import { relativeTime } from "./_lib/relativeTime";

/**
 * `/admin` — the restyled Overview (there is no separate
 * light design — the light rendering follows the
 * same tokens every other admin surface does):
 * a 4-up metric row (`MetricCard`), then two columns of activity/summary
 * `Card`s, sharp corners, tokens only. Replaces the old ad-hoc bento grid
 * (`StatCard`/a hand-rolled 3-column grid) entirely — `StatCard.tsx` and
 * `AuditEventUserCell.tsx` are deleted with it (both had exactly one
 * caller, this file, and neither fits the restyled row/card shapes).
 * `PlatformStatusPill` survives, restyled to sharp corners: it is a REAL
 * live `GET /api/health` poll, not decoration, and the design's own
 * absence of an equivalent control doesn't outweigh keeping a genuine
 * signal that already existed and cost nothing to keep.
 *
 * **Metric row — what's real, and what isn't (report this gap, don't
 * silently invent numbers):** the design draws
 * Users / Active automations / Runs today / Failed runs — all four are
 * real, matching the design exactly.
 *  - **Users** — real: `total` from `GET /api/admin/users` (paged;
 *    `limit: 1` here since only the count is needed).
 *  - **Active automations** — real, but PARTIAL: the sum of
 *    `enabled_instance_count` (not `instance_count`, which counts every instance regardless of
 *    `AutomationInstance.enabled`; a soft-disabled instance is not
 *    "active" by any reasonable reading, so the metric sums only
 *    the enabled ones) across every admin-authored blueprint
 *    (`GET /api/admin/automation-blueprints`) — "how many users
 *    currently have their own ENABLED instance of an admin blueprint."
 *    There is no admin-wide visibility into a user's own PRIVATE
 *    automations at all (by design — see
 *    `backend/services/automations.py::list_automations`, user-scoped
 *    only), so this still undercounts the design's literal "Active
 *    automations" concept. Reported, not hidden behind a plausible-
 *    looking number.
 *  - **Runs today** / **Failed runs** — read from
 *    `GET /api/admin/automations/runs/summary` (`backend/services/
 *    automation_runs_admin.py` — counts by `AutomationRunStatus`, two
 *    fixed time windows, no per-run payload, admin-wide), since every other `automation_runs` read is scoped to
 *    the calling user's own automation/instance. **Runs today** reads
 *    `today.total`; **Failed runs** reads
 *    `today.failed` — was `today.error` alone, silently undercounting a run
 *    that failed via `rbac_denied`/`policy_blocked`/`autonomy_denied`
 *    instead: three of the four ways a run can actually fail. `failed`
 *    is `error + rbac_denied + policy_blocked + autonomy_denied`,
 *    computed server-side — see `AutomationRunsStatusCounts`'s own
 *    field doc) — the endpoint's own `last_7_days` window isn't
 *    surfaced here (nothing on the design asks for it), but is there for
 *    a future consumer, and the same aggregate backs the
 *    `automation_runs_summary` Admin Control tool (parity rule).
 *  - Deltas ("+8 this week") are omitted throughout: no endpoint here
 *    exposes a time-windowed count to compute one honestly.
 *
 * **"Recent activity"** reuses the same `GET /api/admin/audit-events`
 * (`limit: 5`) the old page's "Recent Audit Events" table read — real
 * rows, but NOT the design's own narrative copy ("Priya Nair granted Sales
 * Team access to google-calendar"): `AuditEventResponse` carries no
 * human narrative field, only actor/skill/tool/status, so each row reads
 * "{skill or tool} — {actor}" instead. A disclosed, not silent,
 * departure from the design's illustrative text. The status pill itself
 * is `StatusBadge` (was a
 * hand-rolled `AuditStatus -> Pill variant` map that only knew five
 * buckets and relabelled everything into them, e.g. `rbac_denied`/
 * `policy_blocked`/`failed` all became a generic "error" `Pill`, losing
 * the distinct label each one has): `StatusBadge` already carries the
 * full `AuditStatus` CHECK vocabulary with its own human label per value
 * (`backend/db/constants.py`'s enum — "RBAC Denied", "Policy Blocked",
 * "Clarification", …), so reusing it here is strictly more accurate,
 * not just less code. Its rounded shape (not sharp-cornered like every
 * other admin primitive) is unchanged — restyling it is out of scope here.
 *
 * **"Quick actions"** — not drawn on the design at all; added as a
 * deliverable alongside the metric row and the activity list. Two buttons straight to the
 * create routes (`/admin/users/new`,
 * `/admin/tools/mcp-servers/new`; the former "New role" went with the Access
 * page).
 */
/** Resets the browser's default `<button>` chrome so a `Card` header's
 * `action` slot (a plain link-styled affordance — Card already colours/
 * sizes its wrapping `<span>`) reads as text, not a button. */
const LINK_ACTION_STYLE: CSSProperties = {
  background: "none",
  border: "none",
  padding: 0,
  color: "inherit",
  font: "inherit",
  cursor: "pointer",
};

export default function OverviewPage() {
  const client = useClient();
  const router = useRouter();
  const [userTotal, setUserTotal] = useState(0);
  const [blueprints, setBlueprints] = useState<BlueprintAdminListItem[]>([]);
  const [runsSummary, setRunsSummary] = useState<AutomationRunsSummary | null>(null);
  const [auditEvents, setAuditEvents] = useState<AuditEventResponse[]>([]);
  const [personas, setPersonas] = useState<PersonaListItem[]>([]);
  const [skills, setSkills] = useState<BackendSchemasSkillsSkillResponse[]>([]);
  const [providers, setProviders] = useState<ProviderResponse[]>([]);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    const [users, bp, runs, events, g, sk, p] = await Promise.all([
      client.admin.listUsers({ limit: 1 }),
      client.admin.listBlueprints(),
      client.admin.getAutomationRunsSummary(),
      client.admin.listAuditEvents({ limit: 5 }).then((page) => page.items),
      client.admin.listPersonas(),
      client.admin.listSkills(),
      client.admin.listProviders(),
    ]);
    setUserTotal(users.total);
    setBlueprints(bp);
    setRunsSummary(runs);
    setAuditEvents(events);
    setPersonas(g);
    setSkills(sk);
    setProviders(p);
  }, [client]);

  useEffect(() => {
    load()
      .catch(() => {})
      .finally(() => setLoading(false));
  }, [load]);

  useAgentNavigateReload(load);

  const activeAutomations = blueprints.reduce((sum, b) => sum + b.enabled_instance_count, 0);

  return (
    <div className="flex flex-1 flex-col gap-6 overflow-y-auto p-4 sm:p-8">
      <PageHeader
        title="Overview"
        description="Platform status across personas, automations, and providers."
      />

      <PlatformStatusPill />
      <RunningVersion />

      <div
        className="grid gap-4"
        style={{ gridTemplateColumns: "repeat(auto-fit, minmax(min(9rem, 100%), 1fr))" }}
        data-testid="overview-metric-row"
      >
        <MetricCard value={loading ? "—" : userTotal} label="Users" />
        <MetricCard value={loading ? "—" : activeAutomations} label="Active automations" />
        <MetricCard value={loading ? "—" : (runsSummary?.today.total ?? 0)} label="Runs today" />
        <MetricCard value={loading ? "—" : (runsSummary?.today.failed ?? 0)} label="Failed runs" />
      </div>

      <ChatRunnersPanel />

      <div className="flex flex-wrap items-center gap-3" data-testid="overview-quick-actions">
        <span
          className="text-[11px] font-semibold uppercase"
          style={{ letterSpacing: "0.06em", color: "var(--color-text-muted)" }}
        >
          Quick actions
        </span>
        <Btn
          variant="secondary"
          size="sm"
          icon={<UserPlus size={13} />}
          onClick={() => router.push("/admin/users/new")}
        >
          New user
        </Btn>
        <Btn
          variant="secondary"
          size="sm"
          icon={<Plus size={13} />}
          onClick={() => router.push("/admin/tools/mcp-servers/new")}
        >
          Add server
        </Btn>
      </div>

      <div
        className="grid gap-4"
        style={{ gridTemplateColumns: "repeat(auto-fit, minmax(min(20rem, 100%), 1fr))" }}
      >
        <Card
          header={{
            title: (
              <span className="inline-flex items-center gap-2">
                <ScrollText size={14} style={{ color: "var(--color-accent-text)" }} />
                Recent activity
              </span>
            ),
            action: (
              <button
                type="button"
                style={LINK_ACTION_STYLE}
                onClick={() => router.push("/admin/audit")}
              >
                View audit log ›
              </button>
            ),
          }}
        >
          {auditEvents.length === 0 ? (
            <p className="text-sm" style={{ color: "var(--color-text-muted)" }}>
              No activity yet.
            </p>
          ) : (
            <div className="flex flex-col">
              {auditEvents.map((e) => (
                <div
                  key={e.id}
                  className="flex items-center gap-3 border-b py-3 text-[12.5px] last:border-b-0"
                  style={{ borderColor: "var(--color-border-dark)" }}
                >
                  <div className="min-w-0 flex-1">
                    <div style={{ color: "var(--color-text-primary)" }}>
                      {e.skill_name ?? e.mcp_tool ?? "Action"}
                      {" — "}
                      {e.user_display_name ?? e.user_email ?? "Unknown user"}
                    </div>
                    <div
                      className="mt-0.5 text-[11px]"
                      style={{ color: "var(--color-text-muted)" }}
                    >
                      {relativeTime(e.timestamp)}
                      {e.skill_group ? ` · ${e.skill_group}` : ""}
                    </div>
                  </div>
                  <StatusBadge status={e.status} />
                </div>
              ))}
            </div>
          )}
        </Card>

        <div className="flex flex-col gap-4">
          <Card
            header={{
              title: (
                <span className="inline-flex items-center gap-2">
                  <Zap size={14} style={{ color: "var(--color-accent-text)" }} />
                  Skills &amp; Personas
                </span>
              ),
              action: (
                <button
                  type="button"
                  style={LINK_ACTION_STYLE}
                  onClick={() => router.push("/admin/automations/skills")}
                >
                  Manage ›
                </button>
              ),
            }}
          >
            {personas.length === 0 ? (
              <p className="text-sm" style={{ color: "var(--color-text-muted)" }}>
                No personas yet.
              </p>
            ) : (
              <div className="flex flex-col">
                {personas.slice(0, 3).map((p) => (
                  <div
                    key={p.id}
                    className="flex items-center justify-between border-b py-2.5 text-[12.5px] last:border-b-0"
                    style={{ borderColor: "var(--color-border-dark)" }}
                  >
                    <span style={{ color: "var(--color-text-primary)" }}>{p.name}</span>
                    <span
                      className="font-mono text-xs"
                      style={{ color: "var(--color-text-muted)" }}
                    >
                      {p.skill_count} skills
                    </span>
                  </div>
                ))}
              </div>
            )}
            <div className="mt-3 flex gap-6">
              <div>
                <p
                  className="font-mono text-lg font-semibold"
                  style={{ color: "var(--color-text-primary)" }}
                >
                  {personas.length}
                </p>
                <p className="text-[11px]" style={{ color: "var(--color-text-muted)" }}>
                  Personas
                </p>
              </div>
              <div>
                <p
                  className="font-mono text-lg font-semibold"
                  style={{ color: "var(--color-text-primary)" }}
                >
                  {skills.length}
                </p>
                <p className="text-[11px]" style={{ color: "var(--color-text-muted)" }}>
                  Skills
                </p>
              </div>
            </div>
          </Card>

          <Card
            header={{
              title: (
                <span className="inline-flex items-center gap-2">
                  <Cpu size={14} style={{ color: "var(--color-accent-text)" }} />
                  Providers
                </span>
              ),
              action: (
                <button
                  type="button"
                  style={LINK_ACTION_STYLE}
                  onClick={() => router.push("/admin/providers")}
                >
                  Manage providers ›
                </button>
              ),
            }}
          >
            {providers.length === 0 ? (
              <p className="text-sm" style={{ color: "var(--color-text-muted)" }}>
                No providers configured.
              </p>
            ) : (
              <div className="flex flex-col">
                {providers.map((p) => (
                  <div
                    key={p.id}
                    className="flex items-center justify-between border-b py-2.5 text-[12.5px] last:border-b-0"
                    style={{ borderColor: "var(--color-border-dark)" }}
                  >
                    <span
                      className="inline-flex items-center gap-2"
                      style={{ color: "var(--color-text-primary)" }}
                    >
                      <Server size={12} style={{ color: "var(--color-text-muted)" }} />
                      {p.name}
                    </span>
                    <Pill variant={p.enabled ? "success" : "muted"}>
                      {p.enabled ? "enabled" : "disabled"}
                    </Pill>
                  </div>
                ))}
              </div>
            )}
          </Card>
        </div>
      </div>
    </div>
  );
}
