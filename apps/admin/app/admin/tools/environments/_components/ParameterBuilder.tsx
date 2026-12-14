"use client";

import { OrderedListEditor } from "@/app/admin/_components/OrderedListEditor";
import {
  type EnvironmentErrors,
  listErrorId,
  newParam,
  type ParamDraft,
  toolPath,
} from "@/lib/executionEnvironments";
import { ParameterDetail } from "./ParameterDetail";
import { ParameterRow } from "./ParameterRow";

/**
 * A tool's parameter builder: one row per parameter —
 * name, type (string, integer, number, boolean), required — with its
 * description and optional allowed values / pattern / minimum / maximum
 * underneath. The tool's JSON schema is generated from these rows
 * (`buildInputSchema`); the admin never edits the JSON.
 */
export function ParameterBuilder({
  toolIndex,
  toolLabel,
  params,
  errors,
  onChange,
}: {
  toolIndex: number;
  /** The tool's name (or "tool N"), for the list's and rows' labels. */
  toolLabel: string;
  params: ParamDraft[];
  errors: EnvironmentErrors;
  onChange: (params: ParamDraft[]) => void;
}) {
  const replace = (next: ParamDraft) =>
    onChange(params.map((p) => (p.key === next.key ? next : p)));
  const schemaPath = `${toolPath(toolIndex)}.input_schema`;
  const schemaError = errors[schemaPath];
  return (
    <div className="flex flex-col gap-2" data-agent-id={`environment-tool-${toolIndex}-params`}>
      {schemaError && (
        <p
          id={listErrorId(schemaPath)}
          role="alert"
          className="text-xs"
          style={{ color: "var(--color-error)" }}
        >
          {schemaError}
        </p>
      )}
      <OrderedListEditor
        aria-label={`Parameters of ${toolLabel}`}
        items={params}
        onChange={onChange}
        getKey={(p) => p.key}
        itemLabel={(p, j) => `${p.name || `parameter ${j + 1}`} of ${toolLabel}`}
        // No Move up / Move down: `input_schema` is stored as JSONB, which
        // re-sorts object keys, so a parameter order would not survive a
        // reload.
        reorderable={false}
        createItem={newParam}
        addLabel="Add parameter"
        emptyMessage="No parameters: the command always runs as written."
        renderItem={(p, j) => (
          <ParameterRow
            toolIndex={toolIndex}
            index={j}
            param={p}
            errors={errors}
            // The tool's schema error, if any, is announced above and
            // reached through the first parameter's name.
            anchorErrorId={j === 0 && schemaError ? listErrorId(schemaPath) : undefined}
            onChange={replace}
          />
        )}
        renderDetail={(p, j) => (
          <ParameterDetail
            toolIndex={toolIndex}
            index={j}
            param={p}
            errors={errors}
            onChange={replace}
          />
        )}
      />
    </div>
  );
}
