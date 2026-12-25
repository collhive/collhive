"use client";

import { Input } from "@/app/admin/_components/Input";
import { Textarea } from "@/app/admin/_components/Textarea";
import {
  ENVIRONMENT_TOOL_TIMEOUT_MAX_SECONDS,
  ENVIRONMENT_TOOL_TIMEOUT_MIN_SECONDS,
  type EnvironmentErrors,
  PARAM_NAME_RE,
  type ParamDraft,
  renameParamInArgv,
  type ToolDraft,
  toolPath,
} from "@/lib/executionEnvironments";
import { ArgvTemplateEditor } from "./ArgvTemplateEditor";
import { CheckboxField } from "./CheckboxField";
import { ParameterBuilder } from "./ParameterBuilder";
import { SubHeading } from "./SubHeading";

/**
 * The body of one declared tool: description, the parameter builder, the
 * argv template, the timeout and the read-only / destructive flags (never
 * both). Renaming a parameter renames its `{placeholder}` in the command,
 * inside "only when" groups too, and every group's condition on it.
 */
export function ToolEditor({
  index,
  tool,
  errors,
  onChange,
}: {
  index: number;
  tool: ToolDraft;
  errors: EnvironmentErrors;
  onChange: (tool: ToolDraft) => void;
}) {
  const at = toolPath(index);
  const id = `environment-tool-${index}`;

  const toolLabel = tool.name || `tool ${index + 1}`;

  // A parameter's `{placeholder}` follows its name, from its last valid
  // name — so clearing the name and typing a new one still renames it.
  function setParams(params: ParamDraft[]) {
    let argv = tool.argv;
    const next = params.map((p) => {
      const prev = tool.params.find((q) => q.key === p.key);
      if (!prev || prev.name === p.name) return p;
      const from = prev.lastValidName;
      if (PARAM_NAME_RE.test(p.name)) {
        if (from && from !== p.name) argv = renameParamInArgv(argv, from, p.name);
        return { ...p, lastValidName: p.name };
      }
      return p;
    });
    onChange({ ...tool, params: next, argv });
  }

  return (
    <div
      id={`${id}-body`}
      className="mb-3 flex flex-col gap-4 p-4"
      style={{
        border: "1px solid var(--color-border-dark)",
        background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
      }}
    >
      <Textarea
        id={`${id}-description`}
        label="Description"
        rows={2}
        value={tool.description}
        helper="What the tool does, for the model choosing it."
        onChange={(e) => onChange({ ...tool, description: e.target.value })}
      />
      <div className="flex flex-col gap-2">
        <SubHeading>Parameters</SubHeading>
        <ParameterBuilder
          toolIndex={index}
          toolLabel={toolLabel}
          params={tool.params}
          errors={errors}
          onChange={setParams}
        />
      </div>
      <div className="flex flex-col gap-2">
        <SubHeading>Command</SubHeading>
        <ArgvTemplateEditor
          toolIndex={index}
          toolLabel={toolLabel}
          items={tool.argv}
          params={tool.params}
          errors={errors}
          onChange={(argv) => onChange({ ...tool, argv })}
        />
      </div>
      <div className="grid gap-4" style={{ gridTemplateColumns: "minmax(160px, 220px) 1fr" }}>
        <Input
          id={`${id}-timeout`}
          label="Timeout (seconds)"
          type="number"
          min={ENVIRONMENT_TOOL_TIMEOUT_MIN_SECONDS}
          max={ENVIRONMENT_TOOL_TIMEOUT_MAX_SECONDS}
          value={tool.timeout}
          error={errors[`${at}.timeout_seconds`]}
          onChange={(e) => onChange({ ...tool, timeout: e.target.value })}
        />
        <div className="flex flex-col gap-2 pt-6">
          <CheckboxField
            id={`${id}-read-only`}
            label="Read-only"
            checked={tool.readOnly}
            helper="Changes nothing outside the sandbox."
            error={errors[`${at}.read_only`]}
            onChange={(readOnly) => onChange({ ...tool, readOnly })}
          />
          <CheckboxField
            id={`${id}-destructive`}
            label="Destructive"
            checked={tool.destructive}
            helper="May delete or overwrite. Never both read-only and destructive."
            onChange={(destructive) => onChange({ ...tool, destructive })}
          />
          <CheckboxField
            id={`${id}-live-view`}
            label="Live view"
            checked={tool.liveView}
            helper="Shows the employee the pictures and status lines this tool sends while it runs. The model is not told. It shows what the sandbox writes, so anything running in the same environment can draw into it. Limits are under the environment's settings."
            onChange={(liveView) => onChange({ ...tool, liveView })}
          />
        </div>
      </div>
    </div>
  );
}
