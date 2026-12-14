"use client";

import { Loader2 } from "lucide-react";
import { useOidcAuth } from "@/lib/oidc";

export function OidcLoginButton() {
  const auth = useOidcAuth();

  return (
    <button
      type="button"
      onClick={() => auth.signinRedirect()}
      disabled={auth.isLoading}
      className="flex w-full items-center justify-center gap-2 rounded-none px-4 py-2.5 text-sm font-semibold text-[var(--color-on-accent)] transition-opacity hover:opacity-90 disabled:opacity-50"
      style={{ background: "var(--color-warm-authority)" }}
    >
      {auth.isLoading && <Loader2 size={14} className="animate-spin" />}
      Sign in with SSO
    </button>
  );
}
