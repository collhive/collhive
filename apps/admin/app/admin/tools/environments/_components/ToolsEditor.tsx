"use client";

import { useEffect, useState } from "react";
import { OrderedListEditor } from "@/app/admin/_components/OrderedListEditor";
import {
  ENVIRONMENT_MAX_TOOLS,
  type EnvironmentErrors,
  listErrorId,
  newTool,
  RESERVED_TOOL_NAMES,
  type ToolDraft,
  toolHasError,
  toolPath,
} from "@/lib/executionEnvironments";
import { ToolEditor } from "./ToolEditor";
import { ToolHeader } from "./ToolHeader";

/**
 * The environment's declared tools, on the shared `OrderedListEditor`
 * (their order is the manifest's). Each row is a `ToolHeader` (name and
 * summary); its details (`ToolEditor`) open under it. A new tool opens
 * expanded; a stored one starts collapsed. A tool holding an error is held
 * open (`toolHasError`), so an error is never hidden in a collapsed tool.
 */
export function ToolsEditor({
  tools,
  errors,
  onChange,
}: {
  tools: ToolDraft[];
  errors: EnvironmentErrors;
  onChange: (tools: ToolDraft[]) => void;
}) {
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(() => new Set());

  // A tool that held an error stays open once fixed, rather than snapping
  // shut under the admin's cursor.
  useEffect(() => {
    const withErrors = tools.filter((_, i) => toolHasError(errors, i)).map((t) => t.key);
    if (withErrors.length === 0) return;
    setExpanded((prev) =>
      withErrors.every((k) => prev.has(k)) ? prev : new Set([...prev, ...withErrors])
    );
  }, [errors, tools]);

  function toggle(key: string) {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }

  // The list-level error a tool's name input stands for: the tool count
  // on the first tool; the tool's schema error when it has no parameter
  // row to carry it.
  function anchorFor(t: ToolDraft, i: number): string | undefined {
    if (i === 0 && errors.tools) return listErrorId("tools");
    const schemaPath = `${toolPath(i)}.input_schema`;
    if (errors[schemaPath] && t.params.length === 0) return listErrorId(schemaPath);
    return undefined;
  }

  const replace = (tool: ToolDraft) => onChange(tools.map((t) => (t.key === tool.key ? tool : t)));

  return (
    <div className="flex flex-col gap-2" data-agent-id="environment-tools">
      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        Each tool runs one command in the sandbox, with the model's arguments filled into its
        placeholders. Every environment also has the built-in tools {RESERVED_TOOL_NAMES.join(", ")}{" "}
        (exec only when the exec tool is on); those names are taken. At most {ENVIRONMENT_MAX_TOOLS}
        .
      </p>
      {errors.tools && (
        <p
          id={listErrorId("tools")}
          role="alert"
          className="text-xs"
          style={{ color: "var(--color-error)" }}
        >
          {errors.tools}
        </p>
      )}
      <OrderedListEditor
        aria-label="Tools"
        items={tools}
        onChange={onChange}
        getKey={(t) => t.key}
        itemLabel={(t, i) => t.name || `tool ${i + 1}`}
        createItem={() => {
          const tool = newTool();
          setExpanded((prev) => new Set(prev).add(tool.key));
          return tool;
        }}
        addLabel="Add tool"
        emptyMessage="No tools yet. The model can still use the built-in tools."
        renderItem={(t, i) => (
          <ToolHeader
            index={i}
            tool={t}
            expanded={expanded.has(t.key)}
            locked={toolHasError(errors, i)}
            errors={errors}
            anchorErrorId={anchorFor(t, i)}
            onRename={(name) => replace({ ...t, name })}
            onToggle={() => toggle(t.key)}
          />
        )}
        renderDetail={(t, i) =>
          expanded.has(t.key) || toolHasError(errors, i) ? (
            <ToolEditor index={i} tool={t} errors={errors} onChange={replace} />
          ) : (
            // Collapsed: an empty, hidden container, so the toggle's
            // `aria-controls` always names an element.
            <div id={`environment-tool-${i}-body`} hidden />
          )
        }
      />
    </div>
  );
}
