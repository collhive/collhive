"use client";

import type { PersonaListItem, PersonaResponse } from "@collhive/types";
import { Plus } from "lucide-react";
import { useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { useClient } from "@/lib/client";
import { Btn } from "../_components/Btn";
import type { DataTableColumn } from "../_components/DataTable";
import { DataTable } from "../_components/DataTable";
import { FilterRow } from "../_components/FilterRow";
import { InlinePanel } from "../_components/InlinePanel";
import { PageHeader } from "../_components/PageHeader";
import { Pill } from "../_components/Pill";
import type { RowMenuItem } from "../_components/RowMenu";
import { rowMenuTriggerId } from "../_components/RowMenu";
import { AttachAutomationsPanel } from "./_components/AttachAutomationsPanel";
import { AttachServersPanel } from "./_components/AttachServersPanel";
import { AttachSkillsPanel } from "./_components/AttachSkillsPanel";
import { DeletePersonaModal } from "./_components/DeletePersonaModal";
import { PersonaAvatar } from "./_components/PersonaAvatar";
import { PersonaEditForm } from "./_components/PersonaEditForm";
import { PersonaModelsForm } from "./_components/PersonaModelsForm";

const PERSONA_QUERY_PARAM = "persona";

type PanelKind = "edit" | "models" | "attach-skills" | "servers" | "attach-automation";
interface ActivePanel {
  personaId: string;
  kind: PanelKind;
}

/**
 * Unit-bearing count text in the
 * cells ("6 skills", "1 automation", "no automations").
 * The Skills/Automations columns used to render
 * bare integers.
 */
function countLabel(count: number, singular: string, plural: string): string {
  if (count === 0) return `no ${plural}`;
  return count === 1 ? `1 ${singular}` : `${count} ${plural}`;
}

function matchesSearch(p: PersonaListItem, query: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  if (p.name.toLowerCase().includes(q)) return true;
  return (p.description ?? "").toLowerCase().includes(q);
}

/**
 * The admin Personas page (migrated onto the shared
 * primitives and off every form dialog): `PageHeader`/`FilterRow`/`DataTable`/
 * `RowMenu`, replacing the old `HideableListPanel` master/detail layout.
 *
 * **Dialog → replacement table** (see UX.md for the full writeup):
 *   - Attach-skills full-page route (`/admin/personas/[id]/attach-skills`)
 *     → `AttachSkillsPanel` under the row, an `InlinePanel`.
 *   - `AttachAutomationModal` → `AttachAutomationsPanel` under the row,
 *     the SAME `InlinePanel` pattern.
 *   - The old detail pane's inline `PersonaEditForm` → the SAME form, now
 *     the content of an "Edit" `InlinePanel` under the row — less the
 *     model setting, which has its own "Models" panel (`PersonaModelsForm`),
 *     second in the row menu.
 *   - `DeletePersonaModal` — kept as-is (a `ConfirmModal`, nothing typed
 *     to lose — matches the design's "confirmations stay modal" rule).
 *
 * **Deviation from the design** (documented in UX.md): the earlier detail
 * pane's read-only Skills/Automations attachment lists (with hover-to-
 * detach) and the read-only Access role chips + "Manage in Access ›" link
 * have no home on the design's table-only list — that capability now lives
 * inside the Attach panels themselves (an attached row shows a working
 * Detach button there instead of a static "already attached" marker). The
 * Access (role) column is gone entirely: roles no longer grant
 * persona access — the Users column counts the persona's connections.
 *
 * Only ONE row's panel is open at a time (`activePanel`), same "single
 * expanded row" convention as `UsersPageInner`'s change-role band.
 *
 * "Servers & tools" — the MCP servers a persona
 * attaches, all tools or a chosen subset — is a fourth row panel
 * (`AttachServersPanel`); the Servers column counts them.
 *
 * Deep link: `?persona=<id>` (written by `/admin/personas/new`'s redirect)
 * scrolls the new row into view and focuses its kebab trigger — this page
 * has no separate detail pane left to "select" into.
 */
export function PersonasPageInner() {
  const client = useClient();
  const router = useRouter();
  const searchParams = useSearchParams();

  const [personas, setPersonas] = useState<PersonaListItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [search, setSearch] = useState("");
  const [activePanel, setActivePanel] = useState<ActivePanel | null>(null);
  // Resets on EVERY activePanel
  // transition (open/close/switch), same pattern as
  // McpServersPageInner's own editDirty. Shared by the two form panels
  // (Edit, Models): only one panel is open at a time.
  const [editDirty, setEditDirty] = useState(false);
  // biome-ignore lint/correctness/useExhaustiveDependencies: deliberate reset-on-panel-change, activePanel's VALUE isn't read inside — only its identity changing matters
  useEffect(() => {
    setEditDirty(false);
  }, [activePanel]);
  const [deleting, setDeleting] = useState<PersonaListItem | null>(null);

  // Captured once, via a ref — see AutomationsPageInner.tsx's identical
  // comment for why this isn't read reactively.
  const deepLinkIdRef = useRef(searchParams.get(PERSONA_QUERY_PARAM));

  const load = useCallback(async () => {
    setPersonas(await client.admin.listPersonas());
  }, [client]);

  useEffect(() => {
    load()
      .catch(() => {})
      .finally(() => setLoading(false));
  }, [load]);

  useAgentNavigateReload(load);

  useEffect(() => {
    const id = deepLinkIdRef.current;
    if (!id || loading) return;
    if (!personas.some((p) => p.id === id)) return;
    deepLinkIdRef.current = null;
    document.querySelector(`[data-agent-id="${id}"]`)?.scrollIntoView?.({ block: "center" });
    document.getElementById(rowMenuTriggerId(id))?.focus();
  }, [personas, loading]);

  function focusRowKebab(personaId: string) {
    document.getElementById(rowMenuTriggerId(personaId))?.focus();
  }

  // Reads `activePanel` directly
  // rather than doing the focus-restore side effect INSIDE the
  // setActivePanel updater — updaters must be pure, and React may invoke
  // one twice (e.g. under StrictMode's double-render). No `setTimeout`
  // needed either (unlike UsersPageInner's own `closeReveal`): these
  // panels render via DataTable's `renderBelowRow` (an ADDITIONAL row
  // beneath, never replacing the row itself), so the row's own kebab
  // trigger is never removed from the DOM and is safe to focus
  // synchronously.
  function closePanel() {
    const prev = activePanel;
    setActivePanel(null);
    if (prev) focusRowKebab(prev.personaId);
  }

  function replacePersonaFields(updated: PersonaResponse) {
    setPersonas((prev) =>
      prev.map((p) =>
        p.id === updated.id
          ? {
              ...p,
              name: updated.name,
              description: updated.description,
              prompt: updated.prompt,
              icon_url: updated.icon_url,
              models: updated.models,
              enabled: updated.enabled,
              // The Models panel's tool-call limits.
              tool_call_hard_limit: updated.tool_call_hard_limit,
              tool_call_soft_limit: updated.tool_call_soft_limit,
              automation_tool_call_hard_limit: updated.automation_tool_call_hard_limit,
              tool_failure_retry_limit: updated.tool_failure_retry_limit,
            }
          : p
      )
    );
  }

  // Shared by Edit and Models: both PATCH the persona and
  // refresh the row from the response.
  function handleEditSaved(updated: PersonaResponse) {
    replacePersonaFields(updated);
    closePanel();
  }

  function handleDeleted() {
    if (!deleting) return;
    setPersonas((prev) => prev.filter((p) => p.id !== deleting.id));
    setActivePanel((prev) => (prev?.personaId === deleting.id ? null : prev));
    setDeleting(null);
  }

  const filtered = personas.filter((p) => matchesSearch(p, search));

  const columns: DataTableColumn<PersonaListItem>[] = [
    {
      key: "persona",
      header: "Persona",
      render: (p) => (
        <div className="flex items-center gap-2.5 py-1">
          <PersonaAvatar name={p.name} size={26} />
          <div className="min-w-0">
            <div className="flex items-center gap-2" style={{ color: "var(--color-text-primary)" }}>
              {p.name}
              {!p.enabled && (
                <span data-testid={`persona-disabled-${p.id}`}>
                  <Pill variant="muted">Disabled</Pill>
                </span>
              )}
            </div>
            {p.description && (
              <div
                className="truncate text-xs"
                style={{ color: "var(--color-text-muted)", maxWidth: 360 }}
              >
                {p.description}
              </div>
            )}
          </div>
        </div>
      ),
    },
    {
      key: "skills",
      header: "Skills",
      // `whitespace-nowrap` —
      // "6 skills"/"10 automations" wrapping onto a second line inside
      // an ~80px column is exactly what pushed the row past the design's
      // 44px.
      render: (p) => (
        <span className="whitespace-nowrap">{countLabel(p.skill_count, "skill", "skills")}</span>
      ),
    },
    {
      // MCP servers attached to the persona —
      // managed from the row's "Servers & tools" panel.
      key: "servers",
      header: "Servers",
      render: (p) => (
        <span className="whitespace-nowrap" data-agent-id={`persona-server-count-${p.id}`}>
          {countLabel(p.server_count ?? 0, "server", "servers")}
        </span>
      ),
    },
    {
      key: "automations",
      header: "Automations",
      render: (p) => (
        <span className="whitespace-nowrap">
          {countLabel(p.automation_count, "automation", "automations")}
        </span>
      ),
    },
    {
      // Users connected to this persona — the
      // connections themselves are managed from each user's row on the
      // Users page.
      key: "users",
      header: "Users",
      render: (p) => (
        <span className="whitespace-nowrap" data-agent-id={`persona-users-${p.id}`}>
          {countLabel(p.connected_user_count, "user", "users")}
        </span>
      ),
    },
  ];

  function rowMenuItemsFor(p: PersonaListItem): RowMenuItem[] {
    return [
      {
        label: "Edit",
        dataAgentId: `persona-edit-${p.id}`,
        onSelect: () => setActivePanel({ personaId: p.id, kind: "edit" }),
      },
      {
        // The persona's model list,
        // second for every persona.
        label: "Models",
        dataAgentId: `persona-models-${p.id}`,
        onSelect: () => setActivePanel({ personaId: p.id, kind: "models" }),
      },
      {
        label: "Attach skills",
        dataAgentId: `persona-attach-skills-${p.id}`,
        onSelect: () => setActivePanel({ personaId: p.id, kind: "attach-skills" }),
      },
      {
        // The MCP servers a persona attaches.
        label: "Servers & tools",
        dataAgentId: `persona-servers-${p.id}`,
        onSelect: () => setActivePanel({ personaId: p.id, kind: "servers" }),
      },
      {
        label: "Attach automation",
        dataAgentId: `btn-attach-automation-${p.id}`,
        onSelect: () => setActivePanel({ personaId: p.id, kind: "attach-automation" }),
      },
      {
        label: "Delete",
        dataAgentId: `persona-delete-${p.id}`,
        danger: true,
        separatorBefore: true,
        onSelect: () => setDeleting(p),
      },
    ];
  }

  function renderBelowRow(p: PersonaListItem) {
    if (activePanel?.personaId !== p.id) return null;
    if (activePanel.kind === "edit") {
      return (
        <InlinePanel title={`Edit ${p.name}`} onClose={closePanel} dirty={editDirty}>
          <PersonaEditForm
            persona={p}
            onSaved={handleEditSaved}
            onCancel={closePanel}
            onDirtyChange={setEditDirty}
          />
        </InlinePanel>
      );
    }
    if (activePanel.kind === "models") {
      return (
        <InlinePanel title={`Models for ${p.name}`} onClose={closePanel} dirty={editDirty}>
          <PersonaModelsForm
            persona={p}
            onSaved={handleEditSaved}
            onCancel={closePanel}
            onDirtyChange={setEditDirty}
          />
        </InlinePanel>
      );
    }
    if (activePanel.kind === "attach-skills") {
      return (
        <InlinePanel title={`Attach skills to ${p.name}`} onClose={closePanel}>
          <AttachSkillsPanel
            personaId={p.id}
            onAttached={() => {
              load();
              closePanel();
            }}
            onChanged={load}
            onCancel={closePanel}
          />
        </InlinePanel>
      );
    }
    if (activePanel.kind === "servers") {
      return (
        <InlinePanel title={`Servers & tools for ${p.name}`} onClose={closePanel}>
          <AttachServersPanel personaId={p.id} onChanged={load} onCancel={closePanel} />
        </InlinePanel>
      );
    }
    return (
      <InlinePanel title={`Attach automations to ${p.name}`} onClose={closePanel}>
        <AttachAutomationsPanel
          personaId={p.id}
          onAttached={() => {
            load();
            closePanel();
          }}
          onChanged={load}
          onCancel={closePanel}
        />
      </InlinePanel>
    );
  }

  return (
    <div className="flex-1 overflow-y-auto p-4 sm:p-8">
      <PageHeader
        title="Personas"
        description="AI teammates employees talk to in chat — each with a model, skills and automations."
        actions={
          <Btn
            variant="primary"
            data-agent-id="btn-new-persona"
            onClick={() => router.push("/admin/personas/new")}
          >
            <Plus size={13} /> New persona
          </Btn>
        }
      />

      <FilterRow
        search={{
          value: search,
          onChange: setSearch,
          placeholder: "Search personas…",
          "aria-label": "Search personas",
        }}
        count={`${filtered.length} persona${filtered.length === 1 ? "" : "s"}`}
      />

      <DataTable
        aria-label="Personas"
        columns={columns}
        rows={filtered}
        getRowId={(p) => p.id}
        rowMenu={rowMenuItemsFor}
        rowMenuLabel={(p) => `Actions for ${p.name}`}
        page={1}
        pageSize={Math.max(filtered.length, 1)}
        totalCount={filtered.length}
        onPageChange={() => {}}
        hideFooter
        loading={loading}
        emptyMessage="No personas defined yet."
        emptyAction={{ label: "New persona", onClick: () => router.push("/admin/personas/new") }}
        renderBelowRow={renderBelowRow}
      />

      {deleting && (
        <DeletePersonaModal
          persona={deleting}
          onClose={() => setDeleting(null)}
          onDeleted={handleDeleted}
        />
      )}
    </div>
  );
}
