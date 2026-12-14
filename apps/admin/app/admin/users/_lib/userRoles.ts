import type { UserAdminResponse } from "@collhive/types";

/** A user's fixed role: `admin` opens the admin
 * portal as well as chat, `user` opens chat only. The role grants no
 * skills or personas — those come from persona connections and the
 * security profile. */
export type UserRole = UserAdminResponse["role"];

export const USER_ROLE_OPTIONS: ReadonlyArray<{ value: UserRole; label: string }> = [
  { value: "user", label: "User" },
  { value: "admin", label: "Admin" },
];

export function userRoleLabel(role: UserRole): string {
  return USER_ROLE_OPTIONS.find((o) => o.value === role)?.label ?? role;
}
