"use client";

import { Loader2 } from "lucide-react";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { Toggle } from "@/app/admin/system/_components/Toggle";

/**
 * The "Choose tools" checklist under one server row of the "Servers &
 * tools" panel: one checkbox per tool in the
 * server's CURRENT manifest. "Save N tools" stores exactly the ticked
 * names (a list — strict against manifest drift); the "Follow the server"
 * switch stores the follow-the-manifest attachment instead
 * (`tool_names: null`), which is not the same as ticking every box: a tool
 * the server adds later is attached only by the former. Flipping the switch
 * never saves; Save does. ON shows every box ticked and disabled, OFF makes
 * them editable again with the ticks they had. Saving a list with nothing
 * ticked is disabled — detach the server instead.
 */
export function ServerToolChecklist({
  serverId,
  manifestToolNames,
  explicitOnly = false,
  isEnvironment = false,
  initiallyFollowing = false,
  initialSelected,
  saving,
  onSave,
  onCancel,
}: {
  serverId: string;
  manifestToolNames: string[];
  /** The built-in server: attaching saves the tools that exist
   * now, never "follow the manifest" — so no "Follow the server" switch. */
  explicitOnly?: boolean;
  /** An execution environment's manifest includes its session and file tools. */
  isEnvironment?: boolean;
  /** The row is attached with `tool_names: null` (following the manifest). */
  initiallyFollowing?: boolean;
  initialSelected: string[];
  saving: boolean;
  /** `null` = follow the server's manifest; a list = exactly those tools. */
  onSave: (toolNames: string[] | null) => void;
  onCancel: () => void;
}) {
  const [selected, setSelected] = useState<Set<string>>(() => new Set(initialSelected));

  function toggle(name: string) {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(name)) next.delete(name);
      else next.add(name);
      return next;
    });
  }

  const [following, setFollowing] = useState(initiallyFollowing && !explicitOnly);
  const chosen = following ? manifestToolNames : manifestToolNames.filter((n) => selected.has(n));
  const freezes = initiallyFollowing && !following && !explicitOnly;

  return (
    <div
      data-agent-id={`server-tool-checklist-${serverId}`}
      className="mt-2 px-4 pb-3"
      style={{ borderTop: "1px dashed var(--color-border-dark)" }}
    >
      {!explicitOnly && (
        <div className="pt-2">
          <Toggle
            id={`switch-follow-server-${serverId}`}
            checked={following}
            onChange={setFollowing}
            label="Follow the server"
            describedBy={`server-follow-note-${serverId}`}
          />
          <p
            id={`server-follow-note-${serverId}`}
            className="pt-1 text-xs"
            data-testid={`server-follow-note-${serverId}`}
            style={{ color: "var(--color-text-muted)" }}
          >
            Every tool it publishes, including ones it adds later.
            {isEnvironment && (
              <span data-testid={`server-follow-environment-${serverId}`} className="block">
                Includes the session and file tools every environment has.
              </span>
            )}
          </p>
        </div>
      )}
      {manifestToolNames.length === 0 ? (
        <p className="pt-2 text-xs" style={{ color: "var(--color-text-muted)" }}>
          This server's manifest lists no tools yet.
        </p>
      ) : (
        <ul className="grid grid-cols-1 gap-1 pt-2 sm:grid-cols-2">
          {manifestToolNames.map((name) => (
            <li key={name}>
              <label
                className={`flex items-center gap-2 text-xs ${following ? "opacity-50" : "cursor-pointer"}`}
              >
                <input
                  type="checkbox"
                  data-agent-id={`server-tool-${serverId}-${name}`}
                  checked={following || selected.has(name)}
                  disabled={following}
                  onChange={() => toggle(name)}
                />
                <span className="font-mono" style={{ color: "var(--color-text-secondary)" }}>
                  {name}
                </span>
              </label>
            </li>
          ))}
        </ul>
      )}
      {explicitOnly && (
        <p
          className="pt-2 text-xs"
          data-testid={`server-explicit-note-${serverId}`}
          style={{ color: "var(--color-text-muted)" }}
        >
          Attaching selects the tools that exist now. A built-in tool added later appears unticked
          until you tick it.
        </p>
      )}
      {freezes && (
        <p
          className="pt-2 text-xs"
          data-testid={`server-freeze-note-${serverId}`}
          style={{ color: "var(--color-text-muted)" }}
        >
          Saving fixes this list: tools the server adds later will not be included.
        </p>
      )}
      <div className="mt-3 flex items-center gap-2">
        <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          {chosen.length} of {manifestToolNames.length} chosen
        </span>
        <span className="flex-1" />
        <Btn variant="ghost" size="sm" onClick={onCancel} disabled={saving}>
          Cancel
        </Btn>
        <Btn
          variant="primary"
          size="sm"
          data-agent-id={`btn-save-tools-${serverId}`}
          onClick={() => onSave(following ? null : chosen)}
          disabled={saving || (!following && chosen.length === 0)}
        >
          {saving && <Loader2 size={12} className="animate-spin" />}{" "}
          {following ? "Save" : `Save ${chosen.length} tool${chosen.length === 1 ? "" : "s"}`}
        </Btn>
      </div>
    </div>
  );
}
