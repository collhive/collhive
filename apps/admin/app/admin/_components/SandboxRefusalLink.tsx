"use client";

import Link from "next/link";
import { sandboxRunnerSettingsHref } from "@/lib/sandboxRefusal";

/**
 * The link under a sandbox-size refusal: opens System → Sandbox runners with the runner that
 * refused already open for editing. Shown in the four places the refusal appears (Import and Use
 * this definition, an environment's Size card, a service's Settings tab).
 */
export function SandboxRefusalLink({ runnerId }: { runnerId: string }) {
  return (
    <Link
      href={sandboxRunnerSettingsHref(runnerId)}
      data-testid="sandbox-refusal-link"
      className="font-semibold underline"
      style={{ color: "var(--color-accent-text)" }}
    >
      Open this runner's settings
    </Link>
  );
}
