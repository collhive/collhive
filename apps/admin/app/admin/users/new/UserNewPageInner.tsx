"use client";

import { ApiError } from "@collhive/api-client";
import { Check, KeyRound, UserPlus } from "lucide-react";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { useClient } from "@/lib/client";
import { Card } from "../../_components/Card";
import { Input } from "../../_components/Input";
import { PageHeader } from "../../_components/PageHeader";
import { Select } from "../../_components/Select";
import { StickySaveBar } from "../../_components/StickySaveBar";
import { USER_ROLE_OPTIONS, type UserRole } from "../_lib/userRoles";

const PENDING_REVEAL_KEY = "collhive_admin_users_pending_reveal";

/**
 * `/admin/users/new` (migrated off the `CreateUserModal`
 * form dialog): a full route page, two columns (the form on the left, a
 * plain "what happens next" card on the right naming the very
 * `InlineRevealBand` this flow lands back on), a bottom save bar — `StickySaveBar` in `mode="create"` (previously hand-rolled: that primitive's `dirty`-gated
 * contract didn't fit a create page until this change added the mode).
 * Nothing is written until Create is pressed.
 *
 * On success, the new user's id and one-time setup link are handed to
 * `/admin/users` via `sessionStorage` (never a URL — see
 * `PENDING_REVEAL_KEY`'s own doc in `UsersPageInner.tsx`) and the page
 * redirects to a plain `/admin/users`, which pins the new user's row and
 * shows the link as an `InlineRevealBand` in its place.
 */
export function UserNewPageInner() {
  const client = useClient();
  const router = useRouter();
  const [email, setEmail] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [role, setRole] = useState<UserRole>("user");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  function cancel() {
    router.push("/admin/users");
  }

  async function submit() {
    if (!email.trim() || !displayName.trim()) {
      setError("Email and display name are both required.");
      return;
    }
    setSaving(true);
    setError(null);
    try {
      const result = await client.admin.createUser({
        email: email.trim(),
        display_name: displayName.trim(),
        role,
      });
      try {
        sessionStorage.setItem(
          PENDING_REVEAL_KEY,
          JSON.stringify({
            userId: result.user.id,
            link: result.setup_link,
            email: result.user.email,
          })
        );
      } catch {
        // Storage denied/unavailable — the admin still sees the link once
        // via `reset_user_credential` if this happens to be lost; not
        // worth blocking the create on.
      }
      // A plain /admin/users: the handoff above is the only
      // carrier — /admin/users reads it on mount, fetches this exact user
      // and pins their row (list_users sorts by name, so they may be off
      // page 1). The id never rides in the URL: a query param outlived
      // its purpose there, in history and in the next navigation.
      router.push("/admin/users");
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        setError(e.message || "A user with this email already exists.");
      } else {
        setError(e instanceof Error ? e.message : "Failed to create user");
      }
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="flex flex-1 flex-col overflow-hidden">
      <div className="flex-1 overflow-y-auto p-4 sm:p-8">
        <PageHeader
          title="New user"
          description="Create a local account and share its one-time setup link so they can set a password."
        />

        <div className="grid max-w-[1180px] grid-cols-2 gap-8">
          <div className="flex flex-col gap-4">
            <Input
              label="Email"
              id="form-user-new-email"
              type="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="name@company.com"
              autoFocus
            />
            <Input
              label="Display name"
              id="form-user-new-display-name"
              value={displayName}
              onChange={(e) => setDisplayName(e.target.value)}
              placeholder="Full name"
            />
            <Select
              label="Role"
              id="form-user-new-role"
              value={role}
              onChange={(e) => setRole(e.target.value as UserRole)}
              helper="Admin opens Studio as well as chat. Personas and skills come from the user's persona connections, not the role."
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
            {error && (
              <p
                data-agent-id="form-user-new-error"
                className="text-xs"
                style={{ color: "var(--color-error)" }}
              >
                {error}
              </p>
            )}
          </div>

          <Card header={{ title: "After you create this account" }}>
            <div className="flex flex-col">
              {[
                {
                  icon: <UserPlus size={14} />,
                  title: "Account created",
                  sub: "Active immediately, with the role you picked",
                },
                {
                  icon: <KeyRound size={14} />,
                  title: "One-time setup link generated",
                  sub: "Shown once, inline on the Users row — copy it before leaving",
                },
                {
                  icon: <Check size={14} />,
                  title: "They set a password",
                  sub: "Then sign in normally, no auto-login",
                },
              ].map((row, i) => (
                <div
                  key={row.title}
                  className="flex items-start gap-3 py-2.5"
                  style={{
                    borderBottom: i < 2 ? "1px solid var(--color-border-dark)" : "none",
                    color: "var(--color-text-secondary)",
                  }}
                >
                  <span className="mt-0.5 shrink-0">{row.icon}</span>
                  <span className="text-[13px]" style={{ color: "var(--color-text-primary)" }}>
                    {row.title}
                    <div className="mt-0.5 text-xs" style={{ color: "var(--color-text-muted)" }}>
                      {row.sub}
                    </div>
                  </span>
                </div>
              ))}
            </div>
          </Card>
        </div>
      </div>

      <StickySaveBar
        mode="create"
        note="Nothing is created until you press Create."
        saveLabel="Create user"
        savingLabel="Creating…"
        saveIcon={<Check size={13} />}
        saving={saving}
        onCancel={cancel}
        onSave={submit}
      />
    </div>
  );
}
