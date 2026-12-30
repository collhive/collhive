"use client";

import { useEffect, useState } from "react";
import { useAuth } from "./auth";
import { useClient } from "./client";

/**
 * "Who's signed in" summary for the sidebar's account block (AdminShell.tsx; this
 * used to fabricate a generic "Admin" role and skip the name entirely
 * because no `/me`-style read existed on the client — that premise was
 * wrong. `GET /api/me` (backend/api/me.py) already returns the caller's
 * real `display_name` and `role.name` for EVERY session shape (dev
 * bypass, OIDC, local) — the dev-bypass sentinel authenticates as a real,
 * DB-backed "Dev Admin" user (`backend/auth/dev.py`), not a synthetic
 * one, so no special-casing is needed here. Never fabricate a value this
 * hook cannot get from the API — the loading/fallback state below is
 * honest about not knowing yet, not a stand-in identity.
 */
export interface CurrentAdmin {
  /** The signed-in admin's real display name (falls back to email if the
   * profile hasn't loaded a name, and to "Signed in" before /api/me has
   * resolved at all — never a fabricated placeholder like "Admin"). */
  label: string;
  /** The signed-in admin's role label ("Admin"/"User", from
   * `MeResponse.role`), or "" before /api/me resolves —
   * render nothing, not a placeholder, while this is empty. */
  role: string;
  /** One or two letter avatar initials derived from `label`. */
  initials: string;
  /** `MeResponse.can_debug` — the caller's per-user debug grant, which the Admin Assistant's Debug toggle renders from. False
   * until /api/me resolves; the server enforces the same flag regardless. */
  canDebug: boolean;
  /** `MeResponse.can_improve_prompt` — whether the Prompt improvement model list is set, which
   * the Assistant's composer draws its Improve my prompt button from. False until /api/me
   * resolves. */
  canImprovePrompt: boolean;
}

const LOADING: CurrentAdmin = {
  label: "Signed in",
  role: "",
  initials: "··",
  canDebug: false,
  canImprovePrompt: false,
};

function initialsFor(label: string): string {
  const cleaned = label.trim();
  if (!cleaned) return "??";
  const atIdx = cleaned.indexOf("@");
  const base = atIdx > 0 ? cleaned.slice(0, atIdx) : cleaned;
  const parts = base.split(/[.\s_-]+/).filter(Boolean);
  if (parts.length >= 2) {
    return (parts[0][0] + parts[1][0]).toUpperCase();
  }
  return base.slice(0, 2).toUpperCase();
}

export function useCurrentAdmin(): CurrentAdmin {
  const { token } = useAuth();
  const client = useClient();
  const [me, setMe] = useState<CurrentAdmin | null>(null);

  useEffect(() => {
    if (!token) {
      setMe(null);
      return;
    }
    let cancelled = false;
    client
      .getMe()
      .then((profile) => {
        if (cancelled) return;
        const label = profile.display_name || profile.email;
        const role = profile.role === "admin" ? "Admin" : "User";
        setMe({
          label,
          role,
          initials: initialsFor(label),
          canDebug: profile.can_debug === true,
          canImprovePrompt: profile.can_improve_prompt === true,
        });
      })
      .catch(() => {
        // Network/auth hiccup — fall back to the honest "loading" shape
        // rather than a fabricated identity. A real failure here means
        // the whole page is about to redirect to /admin/login anyway
        // (AdminShell's own guard), so this is transient, not permanent.
        if (!cancelled) setMe(null);
      });
    return () => {
      cancelled = true;
    };
  }, [client, token]);

  return me ?? LOADING;
}
