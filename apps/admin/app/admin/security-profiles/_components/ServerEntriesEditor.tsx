"use client";

import type { McpServerResponse } from "@collhive/types";
import { Plus } from "lucide-react";
import { useState } from "react";
import { Btn } from "../../_components/Btn";
import { Select } from "../../_components/Select";
import type { Effect, ServerEntryDraft } from "../_lib/profileDraft";
import { AllowOnlyListedToggle } from "./AllowOnlyListedToggle";
import { EntryRow } from "./EntryRow";

/**
 * The MCP-server list of a security profile: add any enabled
 * server not listed yet, then Allow or Deny it. Any Allow entry makes the
 * list a whitelist — servers not on it are denied.
 */
export function ServerEntriesEditor({
  entries,
  servers,
  onChange,
  restrict,
  onRestrictChange,
}: {
  entries: ServerEntryDraft[];
  servers: McpServerResponse[];
  onChange: (entries: ServerEntryDraft[]) => void;
  /** Whitelist mode for this list. */
  restrict: boolean;
  onRestrictChange: (on: boolean) => void;
}) {
  const [selected, setSelected] = useState("");
  const listed = new Set(entries.map((e) => e.mcp_server_id));
  const addable = servers.filter((s) => s.enabled && !listed.has(s.id));
  const nameOf = (id: string) => servers.find((s) => s.id === id)?.display_name ?? id;

  function add() {
    if (!selected) return;
    // In whitelist mode a new entry is most likely an Allow; otherwise Deny.
    onChange([...entries, { mcp_server_id: selected, effect: restrict ? "allow" : "deny" }]);
    setSelected("");
  }

  function setEffect(id: string, effect: Effect) {
    onChange(entries.map((e) => (e.mcp_server_id === id ? { ...e, effect } : e)));
    // The first Allow entry turns whitelist mode on.
    if (effect === "allow" && !restrict) onRestrictChange(true);
  }

  return (
    <div className="flex flex-col gap-2" data-agent-id="profile-servers-editor">
      <AllowOnlyListedToggle
        id="profile-restrict-servers"
        kindLabel="servers"
        checked={restrict}
        allowCount={entries.filter((e) => e.effect === "allow").length}
        onChange={(on, clearAllows) => {
          if (clearAllows) onChange(entries.filter((e) => e.effect !== "allow"));
          onRestrictChange(on);
        }}
      />
      <div className="flex items-end gap-2">
        <div className="flex-1">
          <Select
            label="MCP servers"
            id="profile-server-select"
            value={selected}
            onChange={(e) => setSelected(e.target.value)}
            helper="Deny a server to block every tool on it; allow servers to make this a whitelist."
          >
            <option value="" style={{ background: "var(--color-surface-elevated)" }}>
              {addable.length === 0 ? "No more servers to add" : "Choose a server…"}
            </option>
            {addable.map((s) => (
              <option
                key={s.id}
                value={s.id}
                style={{ background: "var(--color-surface-elevated)" }}
              >
                {s.display_name}
              </option>
            ))}
          </Select>
        </div>
        <Btn
          size="sm"
          variant="secondary"
          data-agent-id="profile-server-add"
          onClick={add}
          disabled={!selected}
          icon={<Plus size={13} />}
        >
          Add server
        </Btn>
      </div>
      {entries.length > 0 && (
        <ul aria-label="Server entries" className="flex flex-col">
          {entries.map((e) => (
            <EntryRow
              key={e.mcp_server_id}
              agentId={`profile-server-${e.mcp_server_id}`}
              label={nameOf(e.mcp_server_id)}
              effect={e.effect}
              onEffectChange={(effect) => setEffect(e.mcp_server_id, effect)}
              onRemove={() => onChange(entries.filter((x) => x.mcp_server_id !== e.mcp_server_id))}
            />
          ))}
        </ul>
      )}
    </div>
  );
}
