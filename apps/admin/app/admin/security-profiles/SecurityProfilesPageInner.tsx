"use client";

import type { McpServerResponse, SecurityProfileListItem } from "@collhive/types";
import { Plus } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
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
import { DeleteSecurityProfileModal } from "./_components/DeleteSecurityProfileModal";
import { EditSecurityProfilePanel } from "./_components/EditSecurityProfilePanel";
import { SecurityProfileEditor } from "./_components/SecurityProfileEditor";
import { WorkspaceDefaultSection } from "./_components/WorkspaceDefaultSection";

function plural(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}

function entriesLabel(p: SecurityProfileListItem): string {
  const parts = [
    p.server_entry_count ? plural(p.server_entry_count, "server", "servers") : null,
    p.tool_entry_count ? plural(p.tool_entry_count, "tool", "tools") : null,
  ].filter(Boolean);
  return parts.length ? parts.join(" · ") : "no entries";
}

function matches(p: SecurityProfileListItem, query: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  return p.name.toLowerCase().includes(q) || (p.description ?? "").toLowerCase().includes(q);
}

/**
 * The admin Security profiles page.
 *
 * Top: the WORKSPACE DEFAULT chat policy (`system_config`, decided
 * 2026-09-23) — what every user follows unless their profile overrides it.
 * Below: the profiles — each narrows what its users reach with allow/deny
 * lists over MCP servers and MCP tools (never skills — migration 0109),
 * plus an optional chat
 * policy of its own. Create and edit are inline panels (no dialog with
 * typed input); delete is a yes/no confirm. Profiles are assigned from
 * each user's row on the Users page.
 */
export function SecurityProfilesPageInner() {
  const client = useClient();
  const [profiles, setProfiles] = useState<SecurityProfileListItem[]>([]);
  const [servers, setServers] = useState<McpServerResponse[]>([]);
  const [loading, setLoading] = useState(true);
  const [search, setSearch] = useState("");
  const [creating, setCreating] = useState(false);
  const [createDirty, setCreateDirty] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<SecurityProfileListItem | null>(null);

  const load = useCallback(async () => {
    setProfiles(await client.admin.listSecurityProfiles());
  }, [client]);

  useEffect(() => {
    load()
      .catch(() => {})
      .finally(() => setLoading(false));
  }, [load]);

  useEffect(() => {
    client.admin
      .listMcpServers()
      .then(setServers)
      .catch(() => {});
  }, [client]);

  useAgentNavigateReload(load);

  function closeEdit() {
    const prev = editingId;
    setEditingId(null);
    if (prev) document.getElementById(rowMenuTriggerId(prev))?.focus();
  }

  const filtered = profiles.filter((p) => matches(p, search));

  const columns: DataTableColumn<SecurityProfileListItem>[] = [
    {
      key: "profile",
      header: "Profile",
      render: (p) => (
        <div className="flex flex-col py-1">
          <span style={{ color: "var(--color-text-primary)" }}>{p.name}</span>
          {p.description && (
            <span className="truncate text-xs" style={{ color: "var(--color-text-muted)" }}>
              {p.description}
            </span>
          )}
        </div>
      ),
    },
    {
      key: "entries",
      header: "Entries",
      render: (p) => <span className="whitespace-nowrap">{entriesLabel(p)}</span>,
    },
    {
      key: "chat",
      header: "Chat policy",
      render: (p) =>
        p.chat_policy_override ? (
          <Pill variant="accent-outline">Own policy</Pill>
        ) : (
          <Pill variant="muted">Workspace default</Pill>
        ),
    },
    {
      key: "users",
      header: "Users",
      render: (p) => (
        <span className="whitespace-nowrap" data-agent-id={`profile-users-${p.id}`}>
          {plural(p.user_count, "user", "users")}
        </span>
      ),
    },
    {
      key: "warnings",
      header: "Warnings",
      render: (p) =>
        p.warning_count > 0 ? (
          <span data-agent-id={`profile-warning-count-${p.id}`}>
            <Pill variant="warn">{plural(p.warning_count, "warning", "warnings")}</Pill>
          </span>
        ) : null,
    },
  ];

  function rowMenuItemsFor(p: SecurityProfileListItem): RowMenuItem[] {
    return [
      {
        label: "Edit",
        dataAgentId: `profile-edit-${p.id}`,
        onSelect: () => {
          setCreating(false);
          setEditingId(p.id);
        },
      },
      {
        label: "Delete",
        dataAgentId: `profile-delete-${p.id}`,
        danger: true,
        separatorBefore: true,
        onSelect: () => setDeleting(p),
      },
    ];
  }

  function renderBelowRow(p: SecurityProfileListItem) {
    if (editingId !== p.id) return null;
    return (
      <EditSecurityProfilePanel
        profileId={p.id}
        profileName={p.name}
        servers={servers}
        onClose={closeEdit}
        onSaved={() => {
          load().catch(() => {});
          closeEdit();
        }}
      />
    );
  }

  return (
    <div className="flex flex-1 flex-col gap-4 overflow-y-auto p-4 sm:p-8">
      <PageHeader
        title="Security profiles"
        description="Narrow what users reach: allow and deny MCP servers and tools, and set a chat policy per profile. A user with no profile is not narrowed."
        actions={
          <Btn
            data-agent-id="btn-new-security-profile"
            icon={<Plus size={13} />}
            onClick={() => {
              setEditingId(null);
              setCreating(true);
            }}
            disabled={creating}
          >
            New profile
          </Btn>
        }
      />

      <WorkspaceDefaultSection />

      {creating && (
        <InlinePanel
          title="New security profile"
          onClose={() => setCreating(false)}
          dirty={createDirty}
        >
          <SecurityProfileEditor
            servers={servers}
            onDirtyChange={setCreateDirty}
            onCancel={() => setCreating(false)}
            onSaved={() => {
              setCreating(false);
              load().catch(() => {});
            }}
          />
        </InlinePanel>
      )}

      <FilterRow
        search={{
          value: search,
          onChange: setSearch,
          placeholder: "Search profiles…",
          "aria-label": "Search security profiles",
        }}
        count={plural(filtered.length, "profile", "profiles")}
      />

      <DataTable
        aria-label="Security profiles"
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
        emptyMessage="No security profiles yet — every user reaches everything their personas offer."
        renderBelowRow={renderBelowRow}
      />

      {deleting && (
        <DeleteSecurityProfileModal
          profile={deleting}
          onClose={() => setDeleting(null)}
          onDeleted={() => {
            setDeleting(null);
            setEditingId((prev) => (prev === deleting.id ? null : prev));
            load().catch(() => {});
          }}
        />
      )}
    </div>
  );
}
