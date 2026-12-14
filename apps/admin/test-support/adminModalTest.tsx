/**
 * Shared test scaffolding for admin modal tests that drive a real
 * `useClient()` over a mocked `fetch` — factored out of what were
 * six near-identical copies (`AuthProvider` wrapper + JSON `Response`
 * builder) across the `ConfirmModal`-migrated modal test files, each
 * originally copy-pasted from `AddEditModelModal.test.tsx`'s pattern.
 */
import type { ReactNode } from "react";
import { AuthProvider } from "@/lib/auth";

export function AdminAuthWrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

export function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}
