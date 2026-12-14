"use client";

import type { ToolOut } from "@collhive/types";
import { useState } from "react";
import { apiErrorText } from "@/lib/apiErrorText";
import { useClient } from "@/lib/client";
import { Select } from "./Select";

type AskMode = "default" | "ask" | "dont_ask";

/**
 * One tool's own "Ask before running": Default follows the
 * workspace setting (System → Chat & Data), Ask always asks the employee to
 * approve in chat, Don't ask never does. Shared by every server kind's tool
 * list. Saves on change — the new mode shows at once, the select is disabled
 * while saving, and a refusal reverts it with the server's text inline.
 *
 * The status line is what a call does now: for Default, whether the workspace
 * setting makes this tool ask (`tool.asks`, from the same rule a turn uses).
 */
export function ToolAskControl({
  serverId,
  tool,
  onChange,
}: {
  serverId: string;
  tool: Pick<ToolOut, "name" | "ask_mode" | "asks">;
  /** Called with the saved mode and the status it implies. */
  onChange?: (mode: AskMode) => void;
}) {
  const client = useClient();
  const [mode, setMode] = useState<AskMode>((tool.ask_mode ?? "default") as AskMode);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // `tool.asks` describes the stored mode. When the list loaded on Default it
  // is what the workspace setting says for this tool; remember it, so moving to
  // Ask and back to Default still reads right. Loaded on Ask / Don't ask, the
  // workspace answer is unknown until the list reloads.
  const [workspaceAsks] = useState<boolean | null>(
    tool.ask_mode === "default" ? (tool.asks ?? null) : null
  );

  async function save(next: AskMode) {
    const previous = mode;
    setMode(next);
    setSaving(true);
    setError(null);
    try {
      await client.admin.setToolAskMode(serverId, tool.name, next);
      onChange?.(next);
    } catch (e) {
      setMode(previous);
      setError(apiErrorText(e, "Failed to save"));
    } finally {
      setSaving(false);
    }
  }

  const status =
    mode === "ask"
      ? "Always asks"
      : mode === "dont_ask"
        ? "Never asks"
        : workspaceAsks === null
          ? "Default: follows the workspace setting"
          : workspaceAsks
            ? "Default: asks"
            : "Default: doesn't ask";

  return (
    <div
      className="flex flex-wrap items-end gap-3"
      data-agent-id={`tool-ask-${serverId}-${tool.name}`}
    >
      <div className="w-44">
        <Select
          label="Ask before running"
          id={`tool-ask-${serverId}-${tool.name}`}
          value={mode}
          disabled={saving}
          onChange={(e) => void save(e.target.value as AskMode)}
        >
          <option value="default">Default</option>
          <option value="ask">Ask</option>
          <option value="dont_ask">Don't ask</option>
        </Select>
      </div>
      <span className="pb-2 text-xs" style={{ color: "var(--color-text-muted)" }}>
        {status}
      </span>
      {error && (
        <p role="alert" className="w-full text-xs" style={{ color: "var(--color-error)" }}>
          {error}
        </p>
      )}
    </div>
  );
}
