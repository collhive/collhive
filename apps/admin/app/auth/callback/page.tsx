"use client";

export const dynamic = "force-dynamic";

import { useRouter } from "next/navigation";
import { useEffect } from "react";
import { useOidcAuth } from "@/lib/oidc";

export default function AuthCallbackPage() {
  const auth = useOidcAuth();
  const router = useRouter();

  useEffect(() => {
    if (auth?.isAuthenticated) {
      router.push("/admin");
    } else if (!auth?.isLoading && auth?.error) {
      router.push("/admin/login");
    }
  }, [auth?.isAuthenticated, auth?.isLoading, auth?.error, router]);

  return (
    <div
      className="flex min-h-dvh items-center justify-center"
      style={{ background: "var(--color-ink)" }}
    >
      <p className="text-sm" style={{ color: "var(--color-text-muted)" }}>
        Completing sign in…
      </p>
    </div>
  );
}
