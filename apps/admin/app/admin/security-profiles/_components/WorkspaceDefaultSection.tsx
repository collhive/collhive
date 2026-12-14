"use client";

import type { SystemConfigResponse } from "@collhive/types";
import { useEffect, useState } from "react";
import { useClient } from "@/lib/client";
import { GlobalChatPolicyCard } from "./GlobalChatPolicyCard";

/**
 * The workspace default chat policy at the top of the Security profiles
 * page (decided 2026-09-23): the `system_config` chat policy
 * every user follows unless their security profile overrides it. The same
 * data the Access page's Global Chat Policy tab edits (since removed).
 */
export function WorkspaceDefaultSection() {
  const client = useClient();
  const [config, setConfig] = useState<SystemConfigResponse | null>(null);

  useEffect(() => {
    client.admin
      .getSystemConfig()
      .then(setConfig)
      .catch(() => {});
  }, [client]);

  if (config === null) return null;
  return (
    <div data-agent-id="workspace-default-chat-policy">
      <GlobalChatPolicyCard config={config} onConfigUpdated={setConfig} title="Workspace default" />
    </div>
  );
}
