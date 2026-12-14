"use client";

import { Input } from "@/app/admin/_components/Input";
import { OrderedListEditor } from "@/app/admin/_components/OrderedListEditor";
import {
  type EnvironmentErrors,
  listErrorId,
  newPackage,
  type PackageDraft,
} from "@/lib/executionEnvironments";
import { anchorProps } from "./anchorProps";

/**
 * One of the environment's pip or npm package lists - the same
 * editable list as the apt `PackagesEditor`: one entry (a name with an
 * optional version) per row, its error (client check or a server
 * `pip_packages[j]` / `npm_packages[j]` refusal) under it.
 */
export function SpecListEditor({
  kind,
  entries,
  onChange,
  errors,
  max,
  placeholder,
  help,
  disabled,
}: {
  kind: "pip" | "npm";
  entries: PackageDraft[];
  onChange: (entries: PackageDraft[]) => void;
  errors: EnvironmentErrors;
  max: number;
  placeholder: string;
  help: string;
  disabled?: boolean;
}) {
  const field = `${kind}_packages`;
  return (
    <div className="flex flex-col gap-2" data-agent-id={`environment-${kind}-packages`}>
      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        {help} At most {max}.
      </p>
      {errors[field] && (
        <p
          id={listErrorId(field)}
          role="alert"
          className="text-xs"
          style={{ color: "var(--color-error)" }}
        >
          {errors[field]}
        </p>
      )}
      <OrderedListEditor
        aria-label={`${kind} packages`}
        items={entries}
        onChange={onChange}
        getKey={(p) => p.key}
        itemLabel={(p, j) => p.value || `${kind} package ${j + 1}`}
        createItem={() => newPackage()}
        addLabel={`Add ${kind} package`}
        emptyMessage={`No ${kind} packages yet.`}
        disabled={disabled}
        renderItem={(p, j) => (
          <Input
            id={`environment-${kind}-package-${j}`}
            label={`${kind} package ${j + 1}`}
            value={p.value}
            placeholder={placeholder}
            spellCheck={false}
            autoComplete="off"
            error={errors[`${field}[${j}]`]}
            {...anchorProps(
              `environment-${kind}-package-${j}`,
              errors[`${field}[${j}]`],
              j === 0 && errors[field] ? listErrorId(field) : undefined
            )}
            disabled={disabled}
            onChange={(e) =>
              onChange(entries.map((q) => (q.key === p.key ? { ...q, value: e.target.value } : q)))
            }
          />
        )}
      />
    </div>
  );
}
