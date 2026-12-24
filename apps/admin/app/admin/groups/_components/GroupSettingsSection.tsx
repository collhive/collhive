"use client";

import type { AdminGroupResponse, SecurityProfileListItem } from "@collhive/types";
import { useEffect, useState } from "react";
import { useClient } from "@/lib/client";
import { DetailLevelSelect } from "../../_components/DetailLevelSelect";
import { Select } from "../../_components/Select";
import { UsageBoxesField } from "../../_components/UsageBoxesField";
import { CheckboxField } from "../../tools/environments/_components/CheckboxField";
import { apiErrorText } from "../_lib/apiErrorText";
import { GroupSectionHeading } from "./GroupSectionHeading";

/**
 * A group's settings: security profile, DEBUG, Show usage, the answer detail level and
 * "Members are admins". Each change saves at once; a refused one (the 409 from
 * the last-admin guard) shows its message under the setting and changes
 * nothing. The helper text says how each combines with a user's own setting.
 */
export function GroupSettingsSection({
  group,
  onSaved,
}: {
  group: AdminGroupResponse;
  onSaved: (group: AdminGroupResponse) => void;
}) {
  const client = useClient();
  const [profiles, setProfiles] = useState<SecurityProfileListItem[]>([]);
  const [profilesError, setProfilesError] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    client.admin
      .listSecurityProfiles()
      .then(setProfiles)
      .catch(() => setProfilesError(true));
  }, [client]);

  async function save(call: () => Promise<AdminGroupResponse>, fallback: string) {
    setBusy(true);
    setError(null);
    try {
      onSaved(await call());
    } catch (e) {
      setError(apiErrorText(e, fallback));
    } finally {
      setBusy(false);
    }
  }

  const id = group.id;
  return (
    <section aria-label="Settings" className="flex flex-col gap-3">
      <GroupSectionHeading>Settings</GroupSectionHeading>
      <div className="flex max-w-xl flex-col gap-4">
        <Select
          label="Security profile"
          id={`group-profile-${id}`}
          value={group.security_profile_id ?? ""}
          disabled={busy || profilesError}
          error={profilesError ? "Couldn't load the security profiles." : undefined}
          onChange={(e) =>
            save(
              () => client.admin.setGroupSecurityProfile(id, e.target.value || null),
              "Failed to set the security profile"
            )
          }
          helper="Narrows what the members reach. A user's own profile always wins; with several groups, the topmost group's profile applies (set the order on the list)."
        >
          <option value="">No profile</option>
          {/* While the profiles can't be loaded, still show the group's own profile, never "No profile". */}
          {profilesError && group.security_profile_id && (
            <option value={group.security_profile_id}>
              {group.security_profile_name ?? "Security profile"}
            </option>
          )}
          {profiles.map((p) => (
            <option key={p.id} value={p.id} style={{ background: "var(--color-surface-elevated)" }}>
              {p.name}
            </option>
          ))}
        </Select>
        <CheckboxField
          id={`group-debug-${id}`}
          label="Show debug"
          checked={group.debug_enabled}
          disabled={busy}
          onChange={(on) =>
            save(() => client.admin.setGroupDebug(id, on), "Failed to change Show debug")
          }
          helper="Members get DEBUG, on top of any they were granted directly. Turning it off here never removes a direct grant."
        />
        <UsageBoxesField
          idFor={(box) => `group-usage-${box}-${id}`}
          value={group.usage}
          disabled={busy}
          onChange={(next) =>
            save(
              () => client.admin.setGroupUsageVisibility(id, next),
              "Failed to change Show usage"
            )
          }
          helper="What members see of their own answers: the models used, the token count and the estimated cost. A user gets each box that is on in their own setting or in any of their groups."
        />
        <DetailLevelSelect
          id={`group-detail-level-${id}`}
          value={group.detail_level ?? null}
          disabled={busy}
          onChange={(next) =>
            save(
              () => client.admin.setGroupDetailLevel(id, { detail_level: next }),
              "Failed to change the answer detail level"
            )
          }
          helper="How technical members' answers read. A user's own level always wins; with several groups, the topmost group that sets one applies (set the order on the list)."
        />
        <CheckboxField
          id={`group-admin-${id}`}
          label="Members are admins"
          checked={group.members_are_admins}
          disabled={busy}
          onChange={(on) =>
            save(() => client.admin.setGroupAdminFlag(id, on), "Failed to change admin access")
          }
          helper="Active members can use Studio through this group. Their own role is unchanged, and the bootstrap admin is never demoted. Unmarking is refused if it would leave no admin able to sign in."
        />
        {error && (
          <p role="alert" className="text-xs" style={{ color: "var(--color-error)" }}>
            {error}
          </p>
        )}
      </div>
    </section>
  );
}
