"use client";

import type { AdminGroupResponse, MemberCandidate } from "@collhive/types";
import { useCallback, useEffect, useState } from "react";
import { useClient } from "@/lib/client";
import { Btn } from "../../_components/Btn";
import { Input } from "../../_components/Input";
import { Pill } from "../../_components/Pill";
import { apiErrorText } from "../_lib/apiErrorText";
import { GroupSectionHeading } from "./GroupSectionHeading";

const CANDIDATE_LIMIT = 8;

/**
 * A group's members: the list (name, email, an Inactive flag),
 * remove one or several by ticking them, and add through a search over the
 * users who can be added (inactive ones flagged; a deactivated user may be
 * added and stays a member). A refused removal — the last-admin guard, a 409 —
 * shows its message and removes nobody.
 */
export function GroupMembersSection({
  group,
  onSaved,
}: {
  group: AdminGroupResponse;
  onSaved: (group: AdminGroupResponse) => void;
}) {
  const client = useClient();
  const [search, setSearch] = useState("");
  const [candidates, setCandidates] = useState<MemberCandidate[]>([]);
  const [ticked, setTicked] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [candidatesError, setCandidatesError] = useState(false);
  const memberCount = group.members.length;

  const loadCandidates = useCallback(
    () =>
      client.admin.listGroupMemberCandidates(group.id, {
        search: search.trim() || undefined,
        limit: CANDIDATE_LIMIT,
      }),
    [client, group.id, search]
  );

  useEffect(() => {
    let cancelled = false;
    loadCandidates()
      .then((c) => {
        if (cancelled) return;
        setCandidates(c);
        setCandidatesError(false);
      })
      .catch(() => {
        if (cancelled) return;
        setCandidates([]);
        setCandidatesError(true);
      });
    return () => {
      cancelled = true;
    };
  }, [loadCandidates]);

  async function run(call: () => Promise<{ group: AdminGroupResponse }>, fallback: string) {
    setBusy(true);
    setError(null);
    try {
      const result = await call();
      setTicked(new Set());
      onSaved(result.group);
      // A user just added is no longer a candidate, one just removed is again.
      loadCandidates()
        .then(setCandidates)
        .catch(() => {});
    } catch (e) {
      setError(apiErrorText(e, fallback));
    } finally {
      setBusy(false);
    }
  }

  function toggle(userId: string, on: boolean) {
    setTicked((prev) => {
      const next = new Set(prev);
      if (on) next.add(userId);
      else next.delete(userId);
      return next;
    });
  }

  return (
    <section aria-label="Members" className="flex flex-col gap-3">
      <GroupSectionHeading>Members</GroupSectionHeading>
      <div className="flex max-w-xl flex-col gap-2">
        <Input
          label="Add members"
          id={`group-member-search-${group.id}`}
          type="search"
          value={search}
          placeholder="Search by name or email…"
          onChange={(e) => setSearch(e.target.value)}
        />
        {candidatesError ? (
          <div role="alert" className="flex items-center gap-3 text-xs">
            <span style={{ color: "var(--color-error)" }}>
              Couldn't load the users who can be added.
            </span>
            <Btn
              size="sm"
              variant="ghost"
              onClick={() =>
                loadCandidates()
                  .then((c) => {
                    setCandidates(c);
                    setCandidatesError(false);
                  })
                  .catch(() => {})
              }
            >
              Retry
            </Btn>
          </div>
        ) : candidates.length === 0 ? (
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            {search.trim() ? "No users match." : "Everyone is already a member."}
          </p>
        ) : (
          <ul aria-label="Users who can be added" className="flex flex-col">
            {candidates.map((c) => (
              <li
                key={c.user_id}
                className="flex items-center justify-between gap-3 border-t py-2 text-sm"
                style={{ borderColor: "var(--color-border-dark)" }}
              >
                <span className="flex min-w-0 flex-col">
                  <span className="inline-flex items-center gap-2">
                    <span style={{ color: "var(--color-text-primary)" }}>{c.display_name}</span>
                    {!c.active && <Pill variant="muted">Inactive</Pill>}
                  </span>
                  <span className="truncate text-xs" style={{ color: "var(--color-text-muted)" }}>
                    {c.email}
                  </span>
                </span>
                <Btn
                  variant="ghost"
                  size="sm"
                  data-agent-id={`group-member-add-${c.user_id}`}
                  aria-label={`Add ${c.display_name}`}
                  onClick={() =>
                    run(
                      () => client.admin.addGroupMembers(group.id, [c.user_id]),
                      "Failed to add the member"
                    )
                  }
                  disabled={busy}
                >
                  Add
                </Btn>
              </li>
            ))}
          </ul>
        )}
      </div>

      <div className="flex max-w-xl items-center justify-between gap-3">
        <span className="text-xs" style={{ color: "var(--color-text-secondary)" }}>
          {memberCount === 1 ? "1 member" : `${memberCount} members`}
        </span>
        <Btn
          variant="danger"
          size="sm"
          data-agent-id={`group-members-remove-${group.id}`}
          onClick={() =>
            run(
              () => client.admin.removeGroupMembers(group.id, [...ticked]),
              "Failed to remove the members"
            )
          }
          disabled={busy || ticked.size === 0}
        >
          {ticked.size > 0 ? `Remove selected (${ticked.size})` : "Remove selected"}
        </Btn>
      </div>
      {memberCount === 0 ? (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          No members yet.
        </p>
      ) : (
        <ul aria-label={`Members of ${group.name}`} className="flex max-w-xl flex-col">
          {group.members.map((m) => (
            <li
              key={m.user_id}
              className="flex items-center gap-3 border-t py-2 text-sm"
              style={{ borderColor: "var(--color-border-dark)" }}
            >
              <input
                type="checkbox"
                aria-label={`Select ${m.display_name}`}
                checked={ticked.has(m.user_id)}
                onChange={(e) => toggle(m.user_id, e.target.checked)}
                style={{ accentColor: "var(--color-warm-authority)" }}
              />
              <span className="flex min-w-0 flex-col">
                <span className="inline-flex items-center gap-2">
                  <span style={{ color: "var(--color-text-primary)" }}>{m.display_name}</span>
                  {!m.active && <Pill variant="muted">Inactive</Pill>}
                </span>
                <span className="truncate text-xs" style={{ color: "var(--color-text-muted)" }}>
                  {m.email}
                </span>
              </span>
            </li>
          ))}
        </ul>
      )}
      {error && (
        <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
    </section>
  );
}
