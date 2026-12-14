"use client";

import type { McpServerResponse } from "@collhive/types";
import { Plus } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useClient } from "@/lib/client";
import { Btn } from "../../_components/Btn";
import { Combobox } from "../../_components/Combobox";
import { Field } from "../../_components/Field";
import { Pill } from "../../_components/Pill";
import { Select } from "../../_components/Select";
import type { Effect, ToolEntryDraft } from "../_lib/profileDraft";
import { EntryRow } from "./EntryRow";

function key(e: { mcp_server_id: string; mcp_tool: string }): string {
  return `${e.mcp_server_id}::${e.mcp_tool}`;
}

/**
 * The MCP-tool list of a security profile: pick a server, then
 * one of the tools in its CURRENT manifest — or type a name that is not
 * listed yet (the free-text escape) — and Allow or Deny it. An Allow entry
 * whitelists that server's tools (only listed tools on it pass) and is
 * strict: a tool that is new or renamed stays denied until it is added. An
 * entry whose tool is not in the manifest is marked; a Deny entry like that
 * has no effect until the tool reappears.
 */
export function ToolEntriesEditor({
  entries,
  servers,
  onChange,
}: {
  entries: ToolEntryDraft[];
  servers: McpServerResponse[];
  onChange: (entries: ToolEntryDraft[]) => void;
}) {
  const client = useClient();
  const [serverId, setServerId] = useState("");
  const [tool, setTool] = useState("");
  // Bumped on every add so the tool picker remounts empty (it keeps its own
  // typed query internally).
  const [added, setAdded] = useState(0);
  // The picker commits its text on blur, on a timeout — which fires AFTER
  // the Add click that caused the blur. A commit from a picker instance
  // older than the last add is stale and must not refill the field.
  const addedRef = useRef(0);
  const [manifests, setManifests] = useState<Record<string, string[]>>({});

  const wanted = [...new Set([...entries.map((e) => e.mcp_server_id), serverId].filter(Boolean))];
  const missing = wanted.filter((id) => manifests[id] === undefined);
  const missingKey = missing.join(",");

  // biome-ignore lint/correctness/useExhaustiveDependencies: keyed on the joined id list, not the array identity
  useEffect(() => {
    if (missing.length === 0) return;
    let cancelled = false;
    Promise.all(
      missing.map((id) =>
        client.admin
          .listMcpServerTools(id)
          .then((tools) => [id, tools.map((t) => t.name)] as const)
          .catch(() => [id, [] as string[]] as const)
      )
    ).then((pairs) => {
      if (cancelled) return;
      setManifests((prev) => ({ ...prev, ...Object.fromEntries(pairs) }));
    });
    return () => {
      cancelled = true;
    };
  }, [client, missingKey]);

  const serverName = (id: string) => servers.find((s) => s.id === id)?.display_name ?? id;
  const listed = new Set(entries.map(key));
  const options = (manifests[serverId] ?? [])
    .filter((name) => !listed.has(key({ mcp_server_id: serverId, mcp_tool: name })))
    .map((name) => ({ value: name, label: name }));
  const canAdd =
    Boolean(serverId) &&
    tool.trim() !== "" &&
    !listed.has(key({ mcp_server_id: serverId, mcp_tool: tool.trim() }));

  function add() {
    if (!canAdd) return;
    onChange([...entries, { mcp_server_id: serverId, mcp_tool: tool.trim(), effect: "deny" }]);
    setTool("");
    addedRef.current += 1;
    setAdded(addedRef.current);
  }

  function setEffect(k: string, effect: Effect) {
    onChange(entries.map((e) => (key(e) === k ? { ...e, effect } : e)));
  }

  return (
    <div className="flex flex-col gap-2" data-agent-id="profile-tools-editor">
      <div className="grid grid-cols-[1fr_1fr_auto] items-end gap-2">
        <Select
          label="MCP tools — server"
          id="profile-tool-server-select"
          value={serverId}
          onChange={(e) => {
            setServerId(e.target.value);
            setTool("");
          }}
        >
          <option value="" style={{ background: "var(--color-surface-elevated)" }}>
            Choose a server…
          </option>
          {servers
            .filter((s) => s.enabled)
            .map((s) => (
              <option
                key={s.id}
                value={s.id}
                style={{ background: "var(--color-surface-elevated)" }}
              >
                {s.display_name}
              </option>
            ))}
        </Select>
        <Field label="Tool" id="profile-tool-name">
          <Combobox
            key={`${serverId}-${added}`}
            id="profile-tool-name"
            dataAgentId="profile-tool-name"
            value={tool}
            onChange={(v) => {
              if (addedRef.current === added) setTool(v);
            }}
            options={options}
            allowCustom
            disabled={!serverId}
            placeholder={serverId ? "Pick a tool or type its name…" : "Choose a server first"}
          />
        </Field>
        <Btn
          size="sm"
          variant="secondary"
          data-agent-id="profile-tool-add"
          onClick={add}
          disabled={!canAdd}
          icon={<Plus size={13} />}
        >
          Add tool
        </Btn>
      </div>
      {entries.length > 0 && (
        <ul aria-label="Tool entries" className="flex flex-col">
          {entries.map((e) => {
            const known = manifests[e.mcp_server_id];
            const notInManifest = known !== undefined && !known.includes(e.mcp_tool);
            return (
              <EntryRow
                key={key(e)}
                agentId={`profile-tool-${e.mcp_server_id}-${e.mcp_tool}`}
                label={`${serverName(e.mcp_server_id)} · ${e.mcp_tool}`}
                marker={notInManifest ? <Pill variant="warn">Not in manifest</Pill> : undefined}
                effect={e.effect}
                onEffectChange={(effect) => setEffect(key(e), effect)}
                onRemove={() => onChange(entries.filter((x) => key(x) !== key(e)))}
              />
            );
          })}
        </ul>
      )}
    </div>
  );
}
