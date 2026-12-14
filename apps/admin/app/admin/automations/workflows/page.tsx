"use client";

import { Suspense } from "react";
import { WorkflowsPageInner } from "./WorkflowsPageInner";

// The Automations tab — the admin blueprint library.
// Replaces the earlier "not built yet" empty state
// (`test_agent_navigate_reload_completeness.py`'s no-op reload — see the
// old comment in git history — is now the real thing: `WorkflowsPageInner`
// wires `useAgentNavigateReload` to its own list refetch).
export default function AutomationsLibraryTabPage() {
  return (
    <Suspense fallback={null}>
      <WorkflowsPageInner />
    </Suspense>
  );
}
