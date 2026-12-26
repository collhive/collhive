"use client";

import { ChevronDown, ChevronRight } from "lucide-react";
import { Input } from "@/app/admin/_components/Input";
import {
  countLabel,
  type EnvironmentErrors,
  isGroupDraft,
  type ToolDraft,
  toolPath,
} from "@/lib/executionEnvironments";
import { anchorProps } from "./anchorProps";

/**
 * A declared tool's row in the tools editor: its name (always editable)
 * and a one-line summary, with the toggle that shows or hides the rest of
 * the tool. A tool holding an error is locked open — its toggle is
 * disabled, so the admin cannot collapse the section over the problem.
 */
export function ToolHeader({
  index,
  tool,
  expanded,
  locked,
  errors,
  anchorErrorId,
  onRename,
  onToggle,
}: {
  index: number;
  tool: ToolDraft;
  expanded: boolean;
  locked: boolean;
  errors: EnvironmentErrors;
  /** A list-level error this name input stands for (see `anchorProps`). */
  anchorErrorId?: string;
  onRename: (name: string) => void;
  onToggle: () => void;
}) {
  const open = expanded || locked;
  const first = tool.argv[0];
  const program = first && !isGroupDraft(first) ? first.value : "";
  const summary = [
    countLabel(tool.params.length, "parameter", "parameters"),
    program ? `runs ${program}` : "no program yet",
    `${tool.timeout || "?"}s timeout`,
    tool.readOnly ? "read-only" : tool.destructive ? "destructive" : null,
    tool.liveView ? "live view" : null,
  ]
    .filter(Boolean)
    .join(" · ");
  const name = tool.name || `tool ${index + 1}`;
  return (
    <div className="flex items-end gap-3">
      <div className="min-w-0 flex-1">
        <Input
          id={`environment-tool-${index}-name`}
          label="Tool name"
          value={tool.name}
          placeholder="run_script"
          spellCheck={false}
          autoComplete="off"
          error={errors[`${toolPath(index)}.name`]}
          {...anchorProps(
            `environment-tool-${index}-name`,
            errors[`${toolPath(index)}.name`],
            anchorErrorId
          )}
          onChange={(e) => onRename(e.target.value)}
        />
        <p
          className="mt-1 truncate text-xs"
          data-testid={`environment-tool-${index}-summary`}
          style={{ color: "var(--color-text-muted)" }}
        >
          {summary}
        </p>
      </div>
      <button
        type="button"
        aria-expanded={open}
        aria-controls={`environment-tool-${index}-body`}
        aria-label={`${open ? "Hide" : "Show"} the details of ${name}`}
        title={locked ? "Fix the problems in this tool before hiding it" : undefined}
        disabled={locked}
        onClick={onToggle}
        className="mb-5 flex h-8 shrink-0 items-center gap-1 rounded-none px-2 text-xs transition-colors disabled:opacity-40"
        style={{
          border: "1px solid var(--color-border-dark)",
          color: "var(--color-text-secondary)",
          background: "transparent",
        }}
      >
        {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
        {open ? "Hide details" : "Show details"}
      </button>
    </div>
  );
}
