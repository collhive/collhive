"use client";

import type { BuiltinToolsResponse, ToolOut } from "@collhive/types";
import { useCallback, useEffect, useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { PageHeader } from "@/app/admin/_components/PageHeader";
import { Pill } from "@/app/admin/_components/Pill";
import { useAgentNavigateReload } from "@/hooks/useAgentNavigateReload";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { AlwaysOnToolCard } from "./_components/AlwaysOnToolCard";
import { BuiltinToolCard } from "./_components/BuiltinToolCard";
import type { SchemaLookup } from "./_components/schemaLookup";

/**
 * The admin Built-in tab (decision 2026-10-20): the tools that
 * ship with the product and run inside it. They are the tools of ONE
 * server, enabled by default and attached to no persona — an admin attaches
 * it to a persona like any server (Personas page). Here: enable or disable
 * the server, see which tools personas use, and edit a tool's settings
 * (`download_file`'s size limit). The server and its tools cannot be created,
 * edited or deleted. Below them, the always-on tools (`read_more`):
 * listed, no settings, offered automatically.
 */
export function BuiltinToolsPageInner() {
  const client = useClient();
  const [data, setData] = useState<BuiltinToolsResponse | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [toggling, setToggling] = useState(false);
  // The synthesised manifest "View tools" used to read for this server
  //the JSON schema each card's "Input schema" shows.
  const [manifest, setManifest] = useState<ToolOut[] | null>(null);
  const [manifestError, setManifestError] = useState(false);
  const serverId = data?.server_id;

  useEffect(() => {
    if (!serverId) return;
    let live = true;
    setManifestError(false);
    client.admin
      .listMcpServerTools(serverId)
      .then((tools) => {
        if (!live) return;
        if (Array.isArray(tools)) setManifest(tools);
        else setManifestError(true);
      })
      .catch(() => live && setManifestError(true));
    return () => {
      live = false;
    };
  }, [client, serverId]);

  const schemas: SchemaLookup = { manifest, error: manifestError };

  const load = useCallback(async () => {
    try {
      setData(await client.admin.getBuiltinTools());
      setLoadError(null);
    } catch (e) {
      setLoadError(apiErrorText(e, "Failed to load the built-in tools"));
    }
  }, [client]);

  useEffect(() => {
    void load();
  }, [load]);

  useAgentNavigateReload(load);

  async function toggle() {
    if (!data) return;
    setToggling(true);
    try {
      if (data.enabled) await client.admin.disableMcpServer(data.server_id);
      else await client.admin.enableMcpServer(data.server_id);
      await load();
    } catch (e) {
      setLoadError(apiErrorText(e, "Failed to change the server"));
    } finally {
      setToggling(false);
    }
  }

  async function saveSettings(tool: string, settings: Record<string, unknown>) {
    setData(await client.admin.updateBuiltinToolSettings(tool, settings));
  }

  return (
    <div className="flex flex-1 flex-col gap-4 overflow-y-auto p-4 sm:p-8">
      <PageHeader
        title="Built-in tools"
        description="Tools that ship with the product and run inside it, with no server to connect. Attach to a persona to make it available."
        actions={
          data && (
            <div className="flex items-center gap-3">
              <Pill variant={data.enabled ? "success" : "error"}>
                {data.enabled ? "Enabled" : "Disabled"}
              </Pill>
              <Btn
                variant="secondary"
                data-agent-id="btn-toggle-builtin-server"
                disabled={toggling}
                onClick={() => void toggle()}
              >
                {data.enabled ? "Disable" : "Enable"}
              </Btn>
            </div>
          )
        }
      />

      {loadError && (
        <p className="text-sm" role="alert" style={{ color: "var(--color-error)" }}>
          {loadError}
        </p>
      )}

      {data && !data.enabled && (
        <p className="text-xs" style={{ color: "var(--color-text-secondary)" }}>
          The built-in tools are disabled: no persona is offered them until they are enabled again.
        </p>
      )}

      {data && (
        <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          An answer can carry at most 64 MB of files in total.
        </p>
      )}

      {data?.tools.map((tool) => (
        <BuiltinToolCard
          key={tool.name}
          tool={tool}
          schemas={schemas}
          serverId={data.server_id}
          onSave={saveSettings}
        />
      ))}

      {data && (data.always_on_tools ?? []).length > 0 && (
        <>
          <h2
            className="pt-2 text-[11px] font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-secondary)" }}
          >
            Always on
          </h2>
          {(data.always_on_tools ?? []).map((tool) => (
            <AlwaysOnToolCard key={tool.name} tool={tool} />
          ))}
        </>
      )}
    </div>
  );
}
