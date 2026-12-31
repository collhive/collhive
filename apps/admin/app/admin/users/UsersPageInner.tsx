"use client";

import { ApiError } from "@collhive/api-client";
import { formatCostUsd, formatTokenCount } from "@collhive/chat-core";
import type {
  SecurityProfileListItem,
  SetupLinkResult,
  UsageBoxesOut,
  UserAdminResponse,
} from "@collhive/types";
import { Plus } from "lucide-react";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { useClient } from "@/lib/client";
import { Btn } from "../_components/Btn";
import type { DataTableColumn } from "../_components/DataTable";
import { DataTable } from "../_components/DataTable";
import { DetailLevelSelect } from "../_components/DetailLevelSelect";
import { FilterRow } from "../_components/FilterRow";
import { fieldControlStyle } from "../_components/fieldControlStyle";
import { InlineEditorBand } from "../_components/InlineEditorBand";
import { InlineRevealBand } from "../_components/InlineRevealBand";
import { PageHeader } from "../_components/PageHeader";
import { Pill } from "../_components/Pill";
import type { RowMenuItem } from "../_components/RowMenu";
import { rowMenuTriggerId } from "../_components/RowMenu";
import { SegmentedControl } from "../_components/SegmentedControl";
import { Select } from "../_components/Select";
import { USAGE_BOXES, UsageBoxesField } from "../_components/UsageBoxesField";
import { type DetailLevel, detailLevelLabel } from "../_lib/detailLevel";
import { DeactivateUserModal } from "./_components/DeactivateUserModal";
import { DeleteUserModal } from "./_components/DeleteUserModal";
import { EffectiveDetailLevel } from "./_components/EffectiveDetailLevel";
import { EffectiveLine } from "./_components/EffectiveLine";
import { ReactivateUserModal } from "./_components/ReactivateUserModal";
import { ResetCredentialModal } from "./_components/ResetCredentialModal";
import { StillThroughNote } from "./_components/StillThroughNote";
import { UserPersonasPanel } from "./_components/UserPersonasPanel";
import { UserProfileWarningPill } from "./_components/UserProfileWarningPill";
import { UserToolAskGrantsPanel } from "./_components/UserToolAskGrantsPanel";
import { ViaGroupPill } from "./_components/ViaGroupPill";
import { hasGroupSource } from "./_lib/accessSources";
import { USER_ROLE_OPTIONS, type UserRole, userRoleLabel } from "./_lib/userRoles";

const PAGE_SIZE = 50; // mirrors LIST_USERS_DEFAULT_LIMIT in backend/constants.py
const AUTH_SOURCE_OPTIONS = [
  { value: "all" as const, label: "All" },
  { value: "local" as const, label: "Local" },
  { value: "oidc" as const, label: "SSO" },
];
const ACTIVE_OPTIONS = [
  { value: "all" as const, label: "All" },
  { value: "true" as const, label: "Active" },
  { value: "false" as const, label: "Inactive" },
];

/**
 * sessionStorage key `/admin/users/new` (`UserNewPageInner.tsx`) writes to
 * on a successful create — `{userId, link, email}` — and this page reads
 * on mount. It is the ONLY carrier between the two routes:
 * the one-time setup link is sensitive, so it never rides in a URL, and
 * neither does the new user's id (the `?created=<id>` query
 * param it replaced lived on in history and in the next navigation, and
 * re-pinned a stale user). Read-once, but never lost: cleared from
 * storage only once the pinned-row fetch SUCCEEDS (the link is then on
 * screen) or the admin dismisses the "could not be loaded" error — a
 * failed fetch leaves it, so a reload retries with the one-time link
 * still there. Once cleared, a reload shows the plain list, mirroring the
 * backend's own "shown once" posture for the same link (see
 * `backend/services/admin_users.py`).
 */
const PENDING_REVEAL_KEY = "collhive_admin_users_pending_reveal";

interface PendingReveal {
  userId: string;
  link: string;
  email?: string;
}

/** Reads the handoff WITHOUT clearing it (see `clearPendingReveal`);
 * `null` when there is none or storage is denied/unavailable. A malformed
 * value can never pin anything, so it is cleared here. */
function readPendingReveal(): PendingReveal | null {
  try {
    const raw = sessionStorage.getItem(PENDING_REVEAL_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<PendingReveal>;
    if (typeof parsed.userId === "string" && typeof parsed.link === "string") {
      return { userId: parsed.userId, link: parsed.link, email: parsed.email };
    }
  } catch {
    // Storage denied/unavailable, or not JSON — fall through.
  }
  clearPendingReveal();
  return null;
}

function clearPendingReveal() {
  try {
    sessionStorage.removeItem(PENDING_REVEAL_KEY);
  } catch {
    // Storage denied/unavailable — nothing to clear.
  }
}

/**
 * The reason shown on Delete/Deactivate/"Change role" when a row is the
 * only admin able to sign in right now — matches
 * `is_last_admin` (`UserListItem`, computed once per `list_users` call by
 * the SAME predicate the service-layer guard uses at mutation time, see
 * `backend/schemas/users.py::UserListItem`). This is a UI hint that lets
 * the operator learn the guard's refusal up front, at the row menu,
 * rather than discovering it as a 409 at confirm time — the guard itself
 * remains the sole authority and is re-checked on every mutating call
 * regardless of what this flag said on the read that preceded it.
 *
 * A row's "Change role" is disabled for the last admin too — the only
 * other value, `user`, is exactly what the guard refuses. Add another
 * admin first, then role changes for this one are unrestricted again.
 */
const LAST_ADMIN_REASON =
  "The only admin able to sign in cannot be removed — add another admin first";

/**
 * The other two rows the SAME three menu items (Delete/Deactivate/
 * Change role) are always refused for, unconditionally, by
 * `_refuse_if_protected` and `change_role`'s own bootstrap/self checks
 * (backend/services/admin_users.py) — the row menu disables them for the
 * identical reason it does for `is_last_admin`: "always going to 409 anyway" is cheap to know client-side
 * (`is_bootstrap_admin` is already on every row; `myId` is one extra
 * /api/me read) and telling the operator up front is strictly better
 * than a confirm-time surprise. "Change role" is disabled for both: the
 * backend refuses a bootstrap admin's move to `user` and a self-demotion,
 * and `user` is the only other value an admin row could move to.
 */
const BOOTSTRAP_ADMIN_REASON =
  "The bootstrap admin's account can't be deactivated, deleted, or moved off the admin role.";
const SELF_ACCOUNT_REASON = "You can't deactivate, delete, or change your own role.";

/**
 * A row as this page renders it: every `UserAdminResponse` field, plus
 * the LIST-only `is_last_admin` flag (`UserListItem`) when the row came
 * from `listUsers()`. `is_last_admin` is optional here (not required, as
 * it is on `UserListItem` itself) because the pinned-row fetch after
 * create (`GET /api/admin/users/{id}` -> plain `UserAdminResponse`) has
 * no equivalent field. The pinned row never offers its kebab (it always
 * carries its reveal band), so nothing reads the flag there;
 * a row missing it is treated as not-last-admin.
 */
type RowUser = UserAdminResponse & {
  is_last_admin?: boolean;
  profile_warnings?: number;
  month_tokens?: number;
  month_cost_usd?: string;
  month_cost_partial?: boolean;
};

const NO_USAGE_BOXES: UsageBoxesOut = { model: false, tokens: false, cost: false };

function sameUsage(a: UsageBoxesOut, b: UsageBoxesOut): boolean {
  return a.model === b.model && a.tokens === b.tokens && a.cost === b.cost;
}

type UserSortKey = "month_tokens" | "month_cost";

/** The "no direct profile" choice, saying what then applies when a group gives a profile. */
function clearProfileLabel(u: RowUser): string {
  const group = u.effective_access?.group_security_profile;
  if (!group) return "No profile (not narrowed)";
  // Nothing direct to clear: the "In force" line says what applies.
  if (!u.security_profile_id) return "No profile";
  return `Clear — the ${group.name ?? "security"} profile from the ${group.source.group_name ?? "unnamed"} group will apply`;
}

function formatDate(value: string | null): string {
  if (!value) return "Never";
  return new Date(value).toLocaleString();
}

/**
 * The admin Users page (migrated onto the shared primitives) —
 * `PageHeader`/`FilterRow`/`DataTable`/`RowMenu`/`Pill`.
 * Create is a
 * route page (`/admin/users/new`, `CreateUserModal` deleted); change role
 * is an `InlineEditorBand` under the row (`ChangeRoleModal` deleted);
 * reset credential keeps its yes/no `ConfirmModal` confirm, then reveals
 * the one-time setup link as an `InlineRevealBand` replacing the row in
 * place until dismissed with Done (`SetupLinkModal` deleted); deactivate/
 * reactivate/delete stay plain `ConfirmModal` confirms — nothing typed to
 * lose, so a backdrop/Escape dismiss is fine, matching the design's own
 * "confirmations stay modal" rule.
 *
 * **The one-time link must never be lost to pagination**: `list_users` sorts by `display_name, email` — NOT
 * creation order — so a freshly created user can land anywhere in the
 * paginated result, off the very page this table happens to be showing.
 * So this page does not look for the new user in its own list: on mount
 * it reads the `PENDING_REVEAL_KEY` handoff `/admin/users/new` wrote
 * (clearing it once the fetch succeeds), fetches THAT EXACT user via
 * `GET /api/admin/users/{id}`, and pins their row above the filter bar,
 * in its own single-row table, with the setup link's `InlineRevealBand`
 * in place of the row — regardless of the main table's current
 * filters/page. The handoff is the only carrier: the
 * redirect is a plain `/admin/users`, and a `?created=` left in the URL
 * by an older build is ignored. If the fetch fails, a dismissible
 * "This user could not be loaded." takes the pin's place and the handoff
 * stays in storage, so a reload retries; Dismiss clears it.
 *
 * **A pin always has its band**: the reveal band is one
 * slot, so a reset credential's band on another row takes it — and drops
 * the pin with it, the user becoming an ordinary row wherever the list's
 * sort puts them. The pin is therefore never a plain row with a kebab of
 * its own, and nothing has to keep it in step with the list.
 *
 * **Done clears both the band and the pin**: the pin exists
 * to carry the link, not as a bookmark, so once the link is dismissed
 * the user is just a row wherever the list's sort puts it. Focus then
 * returns to the "New user" button (the focus-return rule —
 * the row's own kebab, its usual target, left the DOM with the pin);
 * when "New user" is disabled (local sign-in off), to that user's row
 * kebab in the main table if it is on the page shown, else to the
 * "Search users" box.
 *
 * **A late pin fetch never replaces a band already on screen**: if a
 * reset credential's band took the reveal slot while the pin fetch was in
 * flight, the fetch's result is dropped and the handoff kept for the next
 * visit.
 */
export function UsersPageInner() {
  const client = useClient();
  const router = useRouter();
  const [users, setUsers] = useState<RowUser[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(true);
  const [localSignInDisabled, setLocalSignInDisabled] = useState(false);
  // The signed-in admin's OWN id — lets
  // the row menu proactively disable Delete/Deactivate/Change role for
  // the caller's own row, the same way it already does for is_last_admin,
  // instead of letting the admin discover the identical 409
  // (`_refuse_if_protected`, backend/services/admin_users.py) only at
  // confirm time.
  const [myId, setMyId] = useState<string | null>(null);

  const [search, setSearch] = useState("");
  const [authSourceFilter, setAuthSourceFilter] = useState<"all" | "local" | "oidc">("all");
  const [roleFilter, setRoleFilter] = useState<UserRole | "">("");
  // Tracked only for the role-filter select's own focus ring — the
  // `fieldControlStyle` triad (this used to be a hand-rolled style with
  // none of it), same as `FilterRow`'s own search box tracks its own focus
  // by hand for the identical reason (not one of `fieldControlStyle`'s
  // `Field`-wrapped consumers).
  const [roleFilterFocused, setRoleFilterFocused] = useState(false);
  const [activeFilter, setActiveFilter] = useState<"all" | "true" | "false">("all");

  const [resetTarget, setResetTarget] = useState<UserAdminResponse | null>(null);
  const [deactivateTarget, setDeactivateTarget] = useState<UserAdminResponse | null>(null);
  const [reactivateTarget, setReactivateTarget] = useState<UserAdminResponse | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<UserAdminResponse | null>(null);

  // Change-role InlineEditorBand — one row expanded at a time.
  const [changeRoleRowId, setChangeRoleRowId] = useState<string | null>(null);
  const [draftRole, setDraftRole] = useState<UserRole>("user");
  const [changingRole, setChangingRole] = useState(false);
  const [changeRoleError, setChangeRoleError] = useState<string | null>(null);

  // Personas InlinePanel — one row at a time, and never at the
  // same time as that row's change-role band (opening one closes the other).
  const [personasRowId, setPersonasRowId] = useState<string | null>(null);
  // "Tools this user isn't asked about" InlinePanel — same exclusivity.
  const [grantsRowId, setGrantsRowId] = useState<string | null>(null);

  // Security-profile InlineEditorBand — one row at a time,
  // mutually exclusive with the change-role band and the Personas panel.
  const [profiles, setProfiles] = useState<SecurityProfileListItem[]>([]);
  const [profileRowId, setProfileRowId] = useState<string | null>(null);
  const [draftProfileId, setDraftProfileId] = useState("");
  const [savingProfile, setSavingProfile] = useState(false);
  const [profileError, setProfileError] = useState<string | null>(null);

  // Advanced-settings InlineEditorBand — one row at a time,
  // mutually exclusive with the other bands and the Personas panel. Holds
  // the "Show debug" grant for now; the home for future per-user settings.
  const [advancedRowId, setAdvancedRowId] = useState<string | null>(null);
  const [draftDebug, setDraftDebug] = useState(false);
  // What the user is shown of their answers' tokens and cost.
  const [draftUsage, setDraftUsage] = useState<UsageBoxesOut>(NO_USAGE_BOXES);
  // How technical this user's answers read (null = not set).
  const [draftDetailLevel, setDraftDetailLevel] = useState<DetailLevel>(null);
  const [savingAdvanced, setSavingAdvanced] = useState(false);
  const [advancedError, setAdvancedError] = useState<string | null>(null);

  // Setup-link InlineRevealBand — replaces the row in place until Done.
  const [revealRowId, setRevealRowId] = useState<string | null>(null);
  // The latest `revealRowId`, for the pin fetch's late `.then` (its effect
  // closure only ever saw the mount render's value). Written on render AND
  // synchronously wherever the slot is taken or released — a pin fetch can
  // resolve after `setRevealRowId` but before React commits that render,
  // when a render-only write would still read the old value.
  const revealRowIdRef = useRef<string | null>(null);
  revealRowIdRef.current = revealRowId;
  const [revealLink, setRevealLink] = useState("");
  const [revealMeta, setRevealMeta] = useState<string | undefined>(undefined);

  // The pinned row for a just-created user — fetched independently of the main table's own filters/page.
  const [pinnedUser, setPinnedUser] = useState<UserAdminResponse | null>(null);
  const [pinnedError, setPinnedError] = useState<string | null>(null);
  // The handoff this mount read, until its fetch lands — so StrictMode's
  // second mount firing (which cancels the first firing's fetch) finishes
  // the same job with the same value. A ref, never a "ran once" boolean:
  // see docs/claude-roles/CLAUDE-CODER.md's StrictMode rule.
  const pendingRevealRef = useRef<PendingReveal | null>(null);

  // The server-side sort by this month's tokens or cost (null: by name).
  const [sortKey, setSortKey] = useState<UserSortKey | null>(null);
  const [sortDirection, setSortDirection] = useState<"asc" | "desc">("desc");

  const load = useCallback(async () => {
    const result = await client.admin.listUsers({
      search: search.trim() || undefined,
      auth_source: authSourceFilter === "all" ? undefined : authSourceFilter,
      role: roleFilter || undefined,
      active: activeFilter === "all" ? undefined : activeFilter === "true",
      limit: PAGE_SIZE,
      offset: (page - 1) * PAGE_SIZE,
      ...(sortKey ? { sort: sortKey, order: sortDirection } : {}),
    });
    setUsers(result.items);
    setTotal(result.total);
  }, [client, search, authSourceFilter, roleFilter, activeFilter, page, sortKey, sortDirection]);

  /** A header click: the first click sorts high to low, the next flips it. */
  function onSortChange(key: string) {
    const next = key as UserSortKey;
    if (sortKey === next) {
      setSortDirection((d) => (d === "desc" ? "asc" : "desc"));
    } else {
      setSortKey(next);
      setSortDirection("desc");
    }
    setPage(1);
  }

  // A filter change should reset back to the first page — otherwise a
  // narrower filter can leave `page` past the new (smaller) total,
  // silently showing an empty page. Deliberately triggered by identity
  // change alone (none of the four are read inside the effect body).
  // biome-ignore lint/correctness/useExhaustiveDependencies: deliberate reset-on-filter-change, values aren't read inside
  useEffect(() => {
    setPage(1);
  }, [search, authSourceFilter, roleFilter, activeFilter]);

  useEffect(() => {
    setLoading(true);
    const timer = setTimeout(() => {
      load()
        .catch(() => {})
        .finally(() => setLoading(false));
    }, 200);
    return () => clearTimeout(timer);
  }, [load]);

  useEffect(() => {
    client.admin
      .listSecurityProfiles()
      .then(setProfiles)
      .catch(() => {});
  }, [client]);

  // Create/reset-credential mint a local account/
  // credential that could never sign in when this workspace has turned
  // local sign-in off — read the same tenant config the login pages
  // already load (no auth required) and disable both actions with a
  // notice instead of letting the admin discover this via a 409 later.
  useEffect(() => {
    client
      .getTenantConfig()
      .then((cfg) => setLocalSignInDisabled(cfg.auth_sources === "oidc"))
      .catch(() => {});
  }, [client]);

  useEffect(() => {
    client
      .getMe()
      .then((me) => setMyId(me.id))
      .catch(() => {});
  }, [client]);

  // Pin the just-created user's row with its setup link — see this file's own module doc
  // above. Storage is cleared only on success (or by dismissing the error
  // band), so a failed fetch never loses the one-time link; once cleared,
  // a reload, a later visit, or the next create can never re-pin it.
  useEffect(() => {
    if (!pendingRevealRef.current) pendingRevealRef.current = readPendingReveal();
    const pending = pendingRevealRef.current;
    if (!pending) return;
    let cancelled = false;
    client.admin
      .getUser(pending.userId)
      .then((u) => {
        if (cancelled) return;
        pendingRevealRef.current = null;
        // Another row's band (a reset credential) took the one reveal slot
        // while this fetch was in flight — its one-time link is on screen
        // and must not be replaced. Don't pin, and keep the handoff for the
        // next visit, exactly like a failed fetch.
        if (revealRowIdRef.current !== null) return;
        clearPendingReveal();
        revealRowIdRef.current = pending.userId;
        setPinnedUser(u);
        setPinnedError(null);
        setRevealRowId(pending.userId);
        setRevealLink(pending.link);
        setRevealMeta(pending.email);
      })
      .catch(() => {
        if (cancelled) return;
        pendingRevealRef.current = null;
        setPinnedError("This user could not be loaded.");
      });
    return () => {
      cancelled = true;
    };
  }, [client]);

  useAgentNavigateReload(load);

  /** Restores focus to the row's own kebab trigger — every inline surface's
   * close/Save/Done path returns focus there, matching what a dialog would have done. (The pinned row never
   * shows its kebab — it always carries its band, so Done
   * there focuses "New user" instead; see `closeReveal`.) */
  function focusRowKebab(userId: string) {
    document.getElementById(rowMenuTriggerId(userId))?.focus();
  }

  /** Done on a reveal band. For the pinned just-created row
   * it clears the pin too and returns focus to "New user"; for a reset
   * credential's band on an ordinary row, focus returns to that row's
   * kebab. Deferred, not synchronous: `InlineRevealBand` REPLACES the row
   * (DataTable's `renderRowContent`), so the row's own kebab trigger
   * doesn't exist in the DOM again until AFTER React commits this state
   * change and re-renders the plain row — looking it up synchronously
   * would find nothing (caught by this
   * file's own test going red on it). */
  function closeReveal() {
    const prev = revealRowId;
    const wasPinned = prev !== null && pinnedUser?.id === prev;
    revealRowIdRef.current = null;
    setRevealRowId(null);
    setRevealLink("");
    setRevealMeta(undefined);
    if (wasPinned) setPinnedUser(null);
    if (!prev) return;
    setTimeout(() => {
      const newUser = document.querySelector<HTMLButtonElement>('[data-agent-id="btn-new-user"]');
      if (wasPinned && newUser && !newUser.disabled) {
        newUser.focus();
        return;
      }
      const kebab = document.getElementById(rowMenuTriggerId(prev));
      if (kebab) {
        kebab.focus();
        return;
      }
      // "New user" disabled AND the unpinned user off the page shown: the
      // search box, never <body>.
      document.querySelector<HTMLInputElement>('input[aria-label="Search users"]')?.focus();
    }, 0);
  }

  function onResetDone(result: SetupLinkResult) {
    if (!resetTarget) return;
    // The reveal band is one slot and the pin exists only to carry the new
    // user's band — this band takes the slot, so the pin goes.
    // The ref first, synchronously: a pin fetch resolving before this
    // render commits must already see the slot taken.
    revealRowIdRef.current = resetTarget.id;
    setPinnedUser(null);
    setRevealRowId(resetTarget.id);
    setRevealLink(result.setup_link);
    setRevealMeta(resetTarget.email);
    setResetTarget(null);
  }

  function openGrants(user: UserAdminResponse) {
    setChangeRoleRowId(null);
    setProfileRowId(null);
    setAdvancedRowId(null);
    setPersonasRowId(null);
    setGrantsRowId(user.id);
  }

  function closeGrants() {
    const prev = grantsRowId;
    setGrantsRowId(null);
    if (prev) focusRowKebab(prev);
  }

  function openPersonas(user: UserAdminResponse) {
    setGrantsRowId(null);
    setChangeRoleRowId(null);
    setProfileRowId(null);
    setAdvancedRowId(null);
    setPersonasRowId(user.id);
  }

  function openProfile(user: UserAdminResponse) {
    setChangeRoleRowId(null);
    setPersonasRowId(null);
    setGrantsRowId(null);
    setAdvancedRowId(null);
    setProfileRowId(user.id);
    setDraftProfileId(user.security_profile_id ?? "");
    setProfileError(null);
  }

  function cancelProfile() {
    const prev = profileRowId;
    setProfileRowId(null);
    if (prev) focusRowKebab(prev);
  }

  async function saveProfile(user: UserAdminResponse) {
    setSavingProfile(true);
    setProfileError(null);
    try {
      await client.admin.setUserSecurityProfile(user.id, draftProfileId || null);
      // Re-list: the row's profile name AND its warning count change.
      await load();
      setProfileRowId(null);
      focusRowKebab(user.id);
    } catch (e) {
      setProfileError(e instanceof Error ? e.message : "Failed to set the security profile");
    } finally {
      setSavingProfile(false);
    }
  }

  function openAdvanced(user: UserAdminResponse) {
    setGrantsRowId(null);
    setChangeRoleRowId(null);
    setPersonasRowId(null);
    setProfileRowId(null);
    setAdvancedRowId(user.id);
    setDraftDebug(user.debug_enabled);
    setDraftUsage(user.usage ?? NO_USAGE_BOXES);
    setDraftDetailLevel(user.detail_level ?? null);
    setAdvancedError(null);
  }

  function cancelAdvanced() {
    const prev = advancedRowId;
    setAdvancedRowId(null);
    if (prev) focusRowKebab(prev);
  }

  /** Save on the Advanced settings band. An unchanged value
   * just closes — nothing to send, nothing to audit. Any user may be
   * granted debug, the admin's own account included. */
  async function saveAdvanced(user: UserAdminResponse) {
    const debugChanged = draftDebug !== user.debug_enabled;
    const usageChanged = !sameUsage(draftUsage, user.usage ?? NO_USAGE_BOXES);
    const detailLevelChanged = draftDetailLevel !== (user.detail_level ?? null);
    if (!debugChanged && !usageChanged && !detailLevelChanged) {
      cancelAdvanced();
      return;
    }
    setSavingAdvanced(true);
    setAdvancedError(null);
    try {
      if (debugChanged) {
        await client.admin.setUserDebug(user.id, { debug_enabled: draftDebug });
      }
      if (usageChanged) {
        await client.admin.setUserUsageVisibility(user.id, draftUsage);
      }
      if (detailLevelChanged) {
        await client.admin.setUserDetailLevel(user.id, { detail_level: draftDetailLevel });
      }
      await load();
      setAdvancedRowId(null);
      focusRowKebab(user.id);
    } catch (e) {
      if (e instanceof ApiError && e.detail) {
        setAdvancedError(e.detail);
      } else {
        setAdvancedError(e instanceof Error ? e.message : "Failed to save the settings");
      }
    } finally {
      setSavingAdvanced(false);
    }
  }

  function closePersonas() {
    const prev = personasRowId;
    setPersonasRowId(null);
    if (prev) focusRowKebab(prev);
  }

  function openChangeRole(user: UserAdminResponse) {
    setGrantsRowId(null);
    setPersonasRowId(null);
    setProfileRowId(null);
    setAdvancedRowId(null);
    setChangeRoleRowId(user.id);
    setDraftRole(user.role);
    setChangeRoleError(null);
  }

  function cancelChangeRole() {
    setChangeRoleRowId((prev) => {
      if (prev) focusRowKebab(prev);
      return null;
    });
  }

  async function saveChangeRole(user: UserAdminResponse) {
    setChangingRole(true);
    setChangeRoleError(null);
    try {
      await client.admin.changeUserRole(user.id, { role: draftRole });
      // Re-list rather than patch the row with the mutation's own
      // response: that response is
      // a plain UserAdminResponse with no is_last_admin at all, and a
      // role change can flip WHO the platform's only admin able to sign
      // in is — for THIS row and potentially others — so only a fresh
      // list_users() call can recompute it correctly.
      await load();
      setChangeRoleRowId(null);
      focusRowKebab(user.id);
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        setChangeRoleError(e.detail || "Cannot change this user's role.");
      } else {
        setChangeRoleError(e instanceof Error ? e.message : "Failed to change role");
      }
    } finally {
      setChangingRole(false);
    }
  }

  const columns: DataTableColumn<RowUser>[] = [
    {
      key: "user",
      header: "User",
      render: (u) => (
        <div className="flex flex-col py-1">
          <span style={{ color: "var(--color-text-primary)" }}>{u.display_name}</span>
          <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            {u.email}
          </span>
        </div>
      ),
    },
    {
      key: "role",
      header: "Role",
      render: (u) => (
        <span className="inline-flex items-center gap-2">
          {userRoleLabel(u.role)}
          {u.is_bootstrap_admin && <Pill variant="accent-outline">Bootstrap</Pill>}
          {/* Who holds the debug grant, at a glance. */}
          {u.debug_enabled && (
            <span data-agent-id={`user-debug-pill-${u.id}`}>
              <Pill variant="muted">Debug</Pill>
            </span>
          )}
          {/* A part only a group grants. */}
          {u.role !== "admin" &&
            u.effective_access?.is_admin &&
            hasGroupSource(u.effective_access.admin_sources) && (
              <ViaGroupPill
                text="Admin via group"
                sources={u.effective_access.admin_sources}
                agentId={`user-admin-via-group-${u.id}`}
              />
            )}
          {!u.debug_enabled &&
            u.effective_access?.debug &&
            hasGroupSource(u.effective_access.debug_sources) && (
              <ViaGroupPill
                text="Debug via group"
                sources={u.effective_access.debug_sources}
                agentId={`user-debug-via-group-${u.id}`}
              />
            )}
        </span>
      ),
    },
    {
      key: "source",
      header: "Source",
      render: (u) => <Pill variant="muted">{u.auth_source === "local" ? "Local" : "SSO"}</Pill>,
    },
    {
      key: "status",
      header: "Status",
      render: (u) => (
        <Pill variant={u.active ? "success" : "error"}>{u.active ? "Active" : "Inactive"}</Pill>
      ),
    },
    {
      // The user's security profile, and a
      // warning pill when their personas offer something it denies or it
      // carries a deny entry that no longer resolves.
      key: "security_profile",
      header: "Security profile",
      render: (u) => (
        <span className="inline-flex items-center gap-2" data-agent-id={`user-profile-${u.id}`}>
          {u.security_profile_name ? (
            <span>{u.security_profile_name}</span>
          ) : u.effective_access?.security_profile?.source.kind === "group" ? (
            <>
              <span>{u.effective_access.security_profile.name}</span>
              <ViaGroupPill
                text="via group"
                sources={[u.effective_access.security_profile.source]}
                agentId={`user-profile-via-group-${u.id}`}
              />
            </>
          ) : (
            <span style={{ color: "var(--color-text-muted)" }}>None</span>
          )}
          {(u.profile_warnings ?? 0) > 0 && (
            <UserProfileWarningPill userId={u.id} count={u.profile_warnings ?? 0} />
          )}
        </span>
      ),
    },
    {
      // This calendar month's (UTC) tokens and estimated cost,
      // sorted by the server over the whole list.
      key: "month_tokens",
      header: "Tokens this month",
      sortable: true,
      className: "font-mono text-xs text-[var(--color-text-secondary)]",
      render: (u) => formatTokenCount(u.month_tokens ?? 0),
    },
    {
      key: "month_cost",
      header: "Cost this month",
      sortable: true,
      className: "font-mono text-xs text-[var(--color-text-secondary)]",
      render: (u) =>
        `≈ ${formatCostUsd(u.month_cost_usd ?? "0")}${u.month_cost_partial ? " (partial)" : ""}`,
    },
    {
      key: "last_login",
      // 12px secondary — DataTable's own default cell style used to hardcode
      // 13px/primary as an inline style, which always wins over a class,
      // so this column's className could never actually take effect
      // until that default moved to a class of its own (see DataTable.tsx).
      className: "font-mono text-xs text-[var(--color-text-secondary)]",
      header: "Last login",
      render: (u) => formatDate(u.last_login_at),
    },
  ];

  function rowMenuItemsFor(u: RowUser): RowMenuItem[] {
    // Three DISTINCT reasons the
    // backend always refuses Delete/Deactivate/"Change role" for this
    // row — the only admin able to sign in (same predicate the guard
    // evaluates at mutation time — see UserListItem's own docstring),
    // the bootstrap admin, or the caller's own account — each disables
    // the SAME three items the SAME way, so the operator learns why up
    // front instead of at a confirm-time 409. Precedence when more than
    // one applies (e.g. the bootstrap admin is also the only admin able
    // to sign in): bootstrap > self > last-admin — picked for
    // specificity, not because any is more "true" than another. Reset
    // credential is deliberately UNAFFECTED by all three: it is this
    // account's own recovery path (see ARCHITECTURE.md's "Identity —
    // Local Accounts" section), not a way to remove it.
    const isLastAdmin = u.is_last_admin === true;
    const isSelf = myId !== null && u.id === myId;
    const protectedReason = u.is_bootstrap_admin
      ? BOOTSTRAP_ADMIN_REASON
      : isSelf
        ? SELF_ACCOUNT_REASON
        : isLastAdmin
          ? LAST_ADMIN_REASON
          : undefined;
    const protectedDisabled = protectedReason !== undefined;
    return [
      {
        label: "Change role",
        dataAgentId: `user-change-role-${u.id}`,
        disabled: protectedDisabled,
        disabledReason: protectedReason,
        onSelect: () => openChangeRole(u),
      },
      {
        label: "Reset credential",
        dataAgentId: `user-reset-credential-${u.id}`,
        disabled: u.auth_source !== "local" || localSignInDisabled,
        disabledReason:
          u.auth_source !== "local"
            ? "SSO accounts have no local credential to reset."
            : localSignInDisabled
              ? "Local sign-in is disabled for this workspace."
              : undefined,
        onSelect: () => setResetTarget(u),
      },
      // After Reset credential: the existing keyboard paths
      // (Change role -> ArrowDown -> Reset credential) stay one step.
      {
        label: "Personas",
        dataAgentId: `user-personas-${u.id}`,
        onSelect: () => openPersonas(u),
      },
      {
        label: "Tools not asked about",
        dataAgentId: `user-ask-grants-${u.id}`,
        onSelect: () => openGrants(u),
      },
      {
        label: "Security profile",
        dataAgentId: `user-security-profile-${u.id}`,
        onSelect: () => openProfile(u),
      },
      // Per-user advanced settings (the debug grant). Allowed on
      // any row, the caller's own included — not protected like Change role.
      {
        label: "Advanced settings",
        dataAgentId: `user-advanced-settings-${u.id}`,
        onSelect: () => openAdvanced(u),
      },
      u.active
        ? {
            label: "Deactivate",
            dataAgentId: `user-deactivate-${u.id}`,
            disabled: protectedDisabled,
            disabledReason: protectedReason,
            onSelect: () => setDeactivateTarget(u),
          }
        : {
            label: "Reactivate",
            dataAgentId: `user-reactivate-${u.id}`,
            onSelect: () => setReactivateTarget(u),
          },
      {
        label: "Delete",
        dataAgentId: `user-delete-${u.id}`,
        danger: true,
        separatorBefore: true,
        disabled: protectedDisabled,
        disabledReason: protectedReason,
        onSelect: () => setDeleteTarget(u),
      },
    ];
  }

  function renderReveal(u: RowUser) {
    return revealRowId === u.id ? (
      <InlineRevealBand
        label="Setup link"
        value={revealLink}
        meta={revealMeta}
        onDone={closeReveal}
      />
    ) : null;
  }

  function renderEditor(u: RowUser) {
    if (grantsRowId === u.id) {
      return (
        <UserToolAskGrantsPanel userId={u.id} userName={u.display_name} onClose={closeGrants} />
      );
    }
    if (personasRowId === u.id) {
      return (
        <UserPersonasPanel
          userId={u.id}
          userName={u.display_name}
          onClose={closePersonas}
          effectivePersonas={u.effective_access?.personas}
          onChanged={() => void load()}
        />
      );
    }
    if (advancedRowId === u.id) {
      return (
        <InlineEditorBand
          onCancel={cancelAdvanced}
          onSave={() => saveAdvanced(u)}
          saving={savingAdvanced}
        >
          <div className="flex flex-col gap-1.5">
            <label
              className="inline-flex items-center gap-2 text-sm"
              htmlFor={`show-debug-${u.id}`}
            >
              <input
                id={`show-debug-${u.id}`}
                data-agent-id={`user-show-debug-${u.id}`}
                type="checkbox"
                checked={draftDebug}
                onChange={(e) => setDraftDebug(e.target.checked)}
                style={{ accentColor: "var(--color-warm-authority)" }}
              />
              <span style={{ color: "var(--color-text-primary)" }}>Show debug</span>
            </label>
            <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
              Lets this user see the raw model requests and responses for their own turns, including
              persona and skill instructions and tool definitions, and the trace even when Detailed
              View is locked off.
            </p>
            {u.effective_access && (
              <>
                <EffectiveLine
                  label="DEBUG is on"
                  sources={u.effective_access.debug_sources}
                  agentId={`user-debug-effective-${u.id}`}
                />
                {u.debug_enabled && !draftDebug && (
                  <StillThroughNote what="Still on" sources={u.effective_access.debug_sources} />
                )}
              </>
            )}
            <UsageBoxesField
              idFor={(box) => `user-show-usage-${box}-${u.id}`}
              value={draftUsage}
              onChange={setDraftUsage}
              helper="What this user sees of their own answers: the models used, the token count and the estimated cost. A user with Show debug always sees all three."
              perBox={(box) =>
                u.effective_access && (
                  <>
                    <EffectiveLine
                      label={`Show usage: ${USAGE_BOXES.find((b) => b.box === box)?.label} is on`}
                      sources={u.effective_access.usage_sources[box]}
                      agentId={`user-usage-effective-${box}-${u.id}`}
                    />
                    {/* What turning a direct box off leaves: the groups alone may still give it. */}
                    {(u.usage ?? NO_USAGE_BOXES)[box] &&
                      !draftUsage[box] &&
                      u.effective_access.group_usage[box] && (
                        <StillThroughNote
                          what="Still on"
                          sources={u.effective_access.group_usage_sources[box]}
                        />
                      )}
                  </>
                )
              }
            />
            <DetailLevelSelect
              id={`user-detail-level-${u.id}`}
              value={draftDetailLevel}
              onChange={setDraftDetailLevel}
              helper="How technical this user's answers read. Plain avoids raw data and codes, Technical keeps exact names and output. Failed tool calls are always reported. The user's own level wins over their groups'."
            />
            {u.effective_access && (
              <>
                <EffectiveDetailLevel
                  effective={u.effective_access}
                  agentId={`user-detail-level-effective-${u.id}`}
                />
                {u.detail_level && !draftDetailLevel && u.effective_access.group_detail_level && (
                  <StillThroughNote
                    what={`${detailLevelLabel(u.effective_access.group_detail_level.level)} would apply`}
                    sources={[u.effective_access.group_detail_level.source]}
                  />
                )}
              </>
            )}
            {advancedError && (
              <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
                {advancedError}
              </p>
            )}
          </div>
        </InlineEditorBand>
      );
    }
    if (profileRowId === u.id) {
      return (
        <InlineEditorBand
          onCancel={cancelProfile}
          onSave={() => saveProfile(u)}
          saveDisabled={draftProfileId === (u.security_profile_id ?? "")}
          saving={savingProfile}
        >
          <Select
            label="Security profile"
            id={`security-profile-${u.id}`}
            value={draftProfileId}
            onChange={(e) => setDraftProfileId(e.target.value)}
            error={profileError ?? undefined}
            helper="Narrows this user's chat, tool calls and automations — admins included."
          >
            <option value="" style={{ background: "var(--color-surface-elevated)" }}>
              {clearProfileLabel(u)}
            </option>
            {profiles.map((p) => (
              <option
                key={p.id}
                value={p.id}
                style={{ background: "var(--color-surface-elevated)" }}
              >
                {p.name}
              </option>
            ))}
          </Select>
          {u.effective_access?.security_profile?.source.kind === "group" && (
            <EffectiveLine
              label={`In force: ${u.effective_access.security_profile.name}`}
              sources={[u.effective_access.security_profile.source]}
              agentId={`user-profile-effective-${u.id}`}
            />
          )}
        </InlineEditorBand>
      );
    }
    return changeRoleRowId === u.id ? (
      <InlineEditorBand
        onCancel={cancelChangeRole}
        onSave={() => saveChangeRole(u)}
        saveDisabled={draftRole === u.role}
        saving={changingRole}
      >
        <Select
          label="Change role"
          id={`change-role-${u.id}`}
          value={draftRole}
          onChange={(e) => setDraftRole(e.target.value as UserRole)}
          error={changeRoleError ?? undefined}
        >
          {USER_ROLE_OPTIONS.map((option) => (
            <option
              key={option.value}
              value={option.value}
              style={{ background: "var(--color-surface-elevated)" }}
            >
              {option.label}
            </option>
          ))}
        </Select>
        {u.effective_access && (
          <>
            <EffectiveLine
              label="Admin"
              sources={u.effective_access.admin_sources}
              agentId={`user-admin-effective-${u.id}`}
            />
            {u.role === "admin" && draftRole === "user" && (
              <StillThroughNote what="Still an admin" sources={u.effective_access.admin_sources} />
            )}
          </>
        )}
      </InlineEditorBand>
    ) : null;
  }

  // Keeps the main table's own "{start}–{end} of {total}" footer
  // consistent with what it ACTUALLY shows: the pinned user, when they're also one of
  // this page's own rows, is removed from `rows` below (pinned above
  // instead) — `totalCount` drops by exactly one too, so the footer
  // never claims a row that isn't really in this table.
  const pinnedInMainList = pinnedUser ? users.some((u) => u.id === pinnedUser.id) : false;
  const mainTableRows = pinnedInMainList ? users.filter((u) => u.id !== pinnedUser?.id) : users;
  const mainTableTotalCount = pinnedInMainList ? Math.max(0, total - 1) : total;

  return (
    <div className="flex flex-1 flex-col gap-4 overflow-y-auto p-4 sm:p-8">
      <PageHeader
        title="Users"
        description="Local accounts and SSO-provisioned access across the workspace."
        actions={
          <Btn
            data-agent-id="btn-new-user"
            icon={<Plus size={13} />}
            disabled={localSignInDisabled}
            title={localSignInDisabled ? "Local sign-in is disabled for this workspace" : undefined}
            onClick={() => router.push("/admin/users/new")}
          >
            New user
          </Btn>
        }
      />

      {localSignInDisabled && (
        <p
          data-agent-id="users-local-sign-in-disabled-notice"
          className="px-4 py-2.5 text-xs"
          style={{
            background: "color-mix(in srgb, var(--color-warm-authority) 10%, transparent)",
            color: "var(--color-accent-text)",
          }}
        >
          Local sign-in is disabled for this workspace (auth_sources is set to SSO-only), so
          creating a user or resetting a credential is disabled here — a new account or link
          couldn't be used to sign in. Set auth_sources to "both" or "local" first.
        </p>
      )}

      {pinnedError && (
        <div
          data-agent-id="users-pinned-created-error"
          className="flex items-center justify-between gap-3"
        >
          <p className="text-xs" style={{ color: "var(--color-error)" }}>
            {pinnedError}
          </p>
          <Btn
            variant="ghost"
            size="sm"
            onClick={() => {
              clearPendingReveal();
              setPinnedError(null);
            }}
          >
            Dismiss
          </Btn>
        </div>
      )}

      {pinnedUser && (
        <div data-agent-id="users-pinned-created-row">
          <DataTable
            aria-label="Newly created user"
            columns={columns}
            rows={[pinnedUser]}
            getRowId={(u) => u.id}
            page={1}
            pageSize={1}
            totalCount={1}
            onPageChange={() => {}}
            hideFooter
            // No column headers here — this table sits directly above the main
            // one below, which already renders the identical header
            // row for the SAME columns; a second copy read as noise.
            hideHeader
            rowMenuLabel={(u) => `Actions for ${u.display_name}`}
            rowMenu={rowMenuItemsFor}
            renderRowContent={renderReveal}
            renderBelowRow={renderEditor}
          />
        </div>
      )}

      <FilterRow
        search={{
          value: search,
          onChange: setSearch,
          placeholder: "Search by email or name…",
          "aria-label": "Search users",
        }}
        count={`${total} user${total === 1 ? "" : "s"}`}
      >
        <SegmentedControl
          aria-label="Filter by auth source"
          options={AUTH_SOURCE_OPTIONS}
          value={authSourceFilter}
          onChange={setAuthSourceFilter}
        />
        <SegmentedControl
          aria-label="Filter by status"
          options={ACTIVE_OPTIONS}
          value={activeFilter}
          onChange={setActiveFilter}
        />
        <select
          aria-label="Filter by role"
          value={roleFilter}
          onChange={(e) => setRoleFilter(e.target.value as UserRole | "")}
          onFocus={() => setRoleFilterFocused(true)}
          onBlur={() => setRoleFilterFocused(false)}
          data-agent-id="users-filter-role"
          className="text-xs"
          style={{ ...fieldControlStyle({ focused: roleFilterFocused }), width: "auto" }}
        >
          <option value="" style={{ background: "var(--color-surface-elevated)" }}>
            All roles
          </option>
          {USER_ROLE_OPTIONS.map((option) => (
            <option
              key={option.value}
              value={option.value}
              style={{ background: "var(--color-surface-elevated)" }}
            >
              {option.label}
            </option>
          ))}
        </select>
      </FilterRow>

      <DataTable
        aria-label="Users"
        columns={columns}
        sortKey={sortKey}
        sortDirection={sortDirection}
        onSortChange={onSortChange}
        rows={mainTableRows}
        getRowId={(u) => u.id}
        page={page}
        pageSize={PAGE_SIZE}
        totalCount={mainTableTotalCount}
        onPageChange={setPage}
        loading={loading}
        emptyMessage="No users found."
        rowMenuLabel={(u) => `Actions for ${u.display_name}`}
        rowMenu={rowMenuItemsFor}
        renderRowContent={renderReveal}
        renderBelowRow={renderEditor}
      />

      {resetTarget && (
        <ResetCredentialModal
          user={resetTarget}
          onClose={() => setResetTarget(null)}
          onReset={onResetDone}
        />
      )}

      {deactivateTarget && (
        <DeactivateUserModal
          user={deactivateTarget}
          onClose={() => setDeactivateTarget(null)}
          // Re-list rather than patch the row from the mutation's own
          // response — deactivating
          // one of exactly two admins able to sign in flips the OTHER
          // one's is_last_admin to true, and only a fresh list_users()
          // call sees that; the response here is a plain
          // UserAdminResponse with no is_last_admin at all regardless.
          onDeactivated={() => {
            load().catch(() => {});
            setDeactivateTarget(null);
          }}
        />
      )}

      {reactivateTarget && (
        <ReactivateUserModal
          user={reactivateTarget}
          onClose={() => setReactivateTarget(null)}
          onReactivated={() => {
            load().catch(() => {});
            setReactivateTarget(null);
          }}
        />
      )}

      {deleteTarget && (
        <DeleteUserModal
          user={deleteTarget}
          onClose={() => setDeleteTarget(null)}
          onDeleted={() => {
            load().catch(() => {});
            setDeleteTarget(null);
          }}
        />
      )}
    </div>
  );
}
