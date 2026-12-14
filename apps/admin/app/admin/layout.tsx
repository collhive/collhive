import type { ReactNode } from "react";
import { AdminShell } from "./_components/AdminShell";

// Deliberately a plain Server Component — no "use client" here. The interactive chrome (sidebar
// nav, auth guard, Admin MCP Assistant panel — everything that needs a hook) lives in
// AdminShell. Splitting it out of this file is necessary for an unmatched
// /admin/* URL to return a real 404 instead of 200 — but it is NOT, on its
// own, sufficient; a second bug inside AdminShell itself also had to be
// fixed (its own header comment explains why and records
// both). See that file for the full diagnosis.
export default function AdminLayout({ children }: { children: ReactNode }) {
  return <AdminShell>{children}</AdminShell>;
}
