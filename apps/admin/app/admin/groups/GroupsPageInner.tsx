"use client";

import type { AdminGroupListItem } from "@collhive/types";
import { Plus } from "lucide-react";
import { useSearchParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { useClient } from "@/lib/client";
import { Btn } from "../_components/Btn";
import type { DataTableColumn } from "../_components/DataTable";
import { DataTable } from "../_components/DataTable";
import { FilterRow } from "../_components/FilterRow";
import { PageHeader } from "../_components/PageHeader";
import type { RowMenuItem } from "../_components/RowMenu";
import { rowMenuTriggerId } from "../_components/RowMenu";
import { DeleteGroupModal } from "./_components/DeleteGroupModal";
import { EditGroupPanel } from "./_components/EditGroupPanel";
import { GroupBadges } from "./_components/GroupBadges";
import { GroupOrderButtons } from "./_components/GroupOrderButtons";
import { NewGroupPanel } from "./_components/NewGroupPanel";
import { apiErrorText } from "./_lib/apiErrorText";

/** `?group=<id>` opens that group's edit panel (the Studio Assistant links to it). */
const GROUP_QUERY_PARAM = "group";

function plural(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}

/**
 * The admin Groups page. A group is a named set of users an
 * admin gives access to together: personas, a security profile, DEBUG, Show
 * usage and, optionally, admin. The list is in precedence order — the order
 * decides which group's security profile applies to a user in several — and
 * is changed with Move up / Move down buttons (saved at once through
 * `PUT /precedence`). Create and edit are inline panels; delete is a confirm
 * that says what the members lose.
 */
export function GroupsPageInner() {
  const client = useClient();
  const searchParams = useSearchParams();
  const [groups, setGroups] = useState<AdminGroupListItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [search, setSearch] = useState("");
  const [creating, setCreating] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [scrollTo, setScrollTo] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<AdminGroupListItem | null>(null);
  const [orderError, setOrderError] = useState<string | null>(null);
  const [announcement, setAnnouncement] = useState("");
  // Reorders are sent one at a time, so the server applies them in the order they were made;
  // moves made while one is in flight coalesce into the latest order.
  const desiredOrder = useRef<string[] | null>(null);
  const savingOrder = useRef(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const pendingFocus = useRef<string | null>(null);

  const load = useCallback(async () => {
    setGroups(await client.admin.listGroups());
  }, [client]);

  const loadWithError = useCallback(async () => {
    setLoadError(null);
    try {
      await load();
    } catch (e) {
      setLoadError(apiErrorText(e, "Couldn't load the groups."));
    }
  }, [load]);

  useEffect(() => {
    loadWithError().finally(() => setLoading(false));
  }, [loadWithError]);

  // The group a `?group=` link has already opened, so closing its panel is not undone by the
  // next reload. A navigation the assistant makes clears it, so the same link opens it again.
  const openedFromLink = useRef<string | null>(null);
  // Bumped on every assistant navigation: the open editor remounts and refetches its group, so
  // it never keeps (and saves back) values the assistant just changed.
  const [reloadCount, setReloadCount] = useState(0);
  useAgentNavigateReload(() => {
    openedFromLink.current = null;
    setReloadCount((n) => n + 1);
    return load();
  });

  const linkedGroupId = searchParams.get(GROUP_QUERY_PARAM);
  useEffect(() => {
    if (!linkedGroupId || loading || openedFromLink.current === linkedGroupId) return;
    if (!groups.some((g) => g.id === linkedGroupId)) return;
    openedFromLink.current = linkedGroupId;
    setCreating(false);
    setEditingId(linkedGroupId);
    setScrollTo(linkedGroupId);
  }, [linkedGroupId, groups, loading]);

  // After the editor has rendered, bring its row into view.
  useEffect(() => {
    if (!scrollTo || editingId !== scrollTo) return;
    setScrollTo(null);
    document.querySelector(`[data-agent-id="${scrollTo}"]`)?.scrollIntoView?.({ block: "center" });
  }, [scrollTo, editingId]);

  // After a move the row has a new place: put focus back on the button that was used.
  useEffect(() => {
    const id = pendingFocus.current;
    if (!id) return;
    pendingFocus.current = null;
    const button = document.getElementById(id) as HTMLButtonElement | null;
    if (button && !button.disabled) {
      button.focus();
      return;
    }
    const other = id.startsWith("group-move-up-")
      ? id.replace("group-move-up-", "group-move-down-")
      : id.replace("group-move-down-", "group-move-up-");
    document.getElementById(other)?.focus();
  });

  async function move(group: AdminGroupListItem, delta: -1 | 1) {
    const index = groups.findIndex((g) => g.id === group.id);
    const target = index + delta;
    if (index < 0 || target < 0 || target >= groups.length) return;
    const next = [...groups];
    next.splice(index, 1);
    next.splice(target, 0, group);
    setGroups(next);
    setOrderError(null);
    setAnnouncement(`${group.name} moved to position ${target + 1} of ${next.length}`);
    pendingFocus.current = `group-move-${delta === -1 ? "up" : "down"}-${group.id}`;
    desiredOrder.current = next.map((g) => g.id);
    await flushOrder();
  }

  async function flushOrder() {
    if (savingOrder.current) return;
    savingOrder.current = true;
    try {
      while (desiredOrder.current) {
        const ids = desiredOrder.current;
        desiredOrder.current = null;
        try {
          const saved = await client.admin.reorderGroups(ids);
          // A newer move is waiting: its answer will replace this one.
          if (!desiredOrder.current) setGroups(saved);
        } catch (e) {
          desiredOrder.current = null;
          setOrderError(apiErrorText(e, "Failed to save the order"));
          await load().catch(() => {});
        }
      }
    } finally {
      savingOrder.current = false;
    }
  }

  function closeEdit() {
    const prev = editingId;
    setEditingId(null);
    if (prev) document.getElementById(rowMenuTriggerId(prev))?.focus();
  }

  const query = search.trim().toLowerCase();
  const filtered = query ? groups.filter((g) => g.name.toLowerCase().includes(query)) : groups;
  // While searching, the order buttons would move a row among hidden ones; show them only on the full list.
  const reorderable = !query;

  const columns: DataTableColumn<AdminGroupListItem>[] = [
    ...(reorderable
      ? [
          {
            key: "order",
            header: "Order",
            render: (g: AdminGroupListItem) => {
              const index = groups.findIndex((x) => x.id === g.id);
              return (
                <GroupOrderButtons
                  groupId={g.id}
                  name={g.name}
                  position={index + 1}
                  isFirst={index === 0}
                  isLast={index === groups.length - 1}
                  onMove={(delta) => move(g, delta)}
                />
              );
            },
          },
        ]
      : []),
    {
      key: "group",
      header: "Group",
      render: (g) => <span style={{ color: "var(--color-text-primary)" }}>{g.name}</span>,
    },
    {
      key: "members",
      header: "Members",
      render: (g) => (
        <span className="whitespace-nowrap" data-agent-id={`group-members-${g.id}`}>
          {plural(g.member_count, "member", "members")}
        </span>
      ),
    },
    {
      key: "personas",
      header: "Personas",
      render: (g) => (
        <span className="whitespace-nowrap" data-agent-id={`group-personas-${g.id}`}>
          {plural(g.persona_count, "persona", "personas")}
        </span>
      ),
    },
    { key: "settings", header: "Settings", render: (g) => <GroupBadges group={g} /> },
  ];

  function rowMenuItemsFor(g: AdminGroupListItem): RowMenuItem[] {
    return [
      {
        label: "Edit",
        dataAgentId: `group-edit-${g.id}`,
        onSelect: () => {
          setCreating(false);
          setEditingId(g.id);
        },
      },
      {
        label: "Delete",
        dataAgentId: `group-delete-${g.id}`,
        danger: true,
        separatorBefore: true,
        onSelect: () => setDeleting(g),
      },
    ];
  }

  return (
    <div className="flex flex-1 flex-col gap-4 overflow-y-auto p-4 sm:p-8">
      <PageHeader
        title="Groups"
        description="Give a set of users the same access: personas, a security profile, DEBUG, Show usage and, if you choose, admin. Members are added here; a user's own settings always count too."
        actions={
          <Btn
            data-agent-id="btn-new-group"
            icon={<Plus size={13} />}
            onClick={() => {
              setEditingId(null);
              setCreating(true);
            }}
            disabled={creating}
          >
            New group
          </Btn>
        }
      />

      {creating && (
        <NewGroupPanel
          onClose={() => setCreating(false)}
          onCreated={(g) => {
            setCreating(false);
            setEditingId(g.id);
            load().catch(() => {});
          }}
        />
      )}

      <FilterRow
        search={{
          value: search,
          onChange: setSearch,
          placeholder: "Search groups…",
          "aria-label": "Search groups",
        }}
        count={plural(filtered.length, "group", "groups")}
      />
      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        The order is the precedence. When a user is in several groups with a security profile, the
        topmost group's profile applies. A profile set on the user always wins over any group's.
      </p>
      {loadError && (
        <div role="alert" className="flex items-center gap-3 text-xs">
          <span style={{ color: "var(--color-error)" }}>{loadError}</span>
          <Btn size="sm" variant="ghost" onClick={() => void loadWithError()}>
            Retry
          </Btn>
        </div>
      )}
      {orderError && (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {orderError}
        </p>
      )}

      <DataTable
        aria-label="Groups"
        columns={columns}
        rows={filtered}
        getRowId={(g) => g.id}
        rowMenu={rowMenuItemsFor}
        rowMenuLabel={(g) => `Actions for ${g.name}`}
        page={1}
        pageSize={Math.max(filtered.length, 1)}
        totalCount={filtered.length}
        onPageChange={() => {}}
        hideFooter
        loading={loading}
        emptyMessage={
          loadError
            ? "The groups could not be loaded."
            : "No groups yet. Create one to give several users the same access."
        }
        renderBelowRow={(g) =>
          editingId === g.id ? (
            <EditGroupPanel
              key={`${g.id}-${reloadCount}`}
              groupId={g.id}
              groupName={g.name}
              onChanged={() => load().catch(() => {})}
              onClose={closeEdit}
            />
          ) : null
        }
      />
      <span aria-live="polite" className="sr-only">
        {announcement}
      </span>

      {deleting && (
        <DeleteGroupModal
          group={deleting}
          onClose={() => setDeleting(null)}
          onDeleted={() => {
            setEditingId((prev) => (prev === deleting.id ? null : prev));
            setDeleting(null);
            load().catch(() => {});
          }}
        />
      )}
    </div>
  );
}
