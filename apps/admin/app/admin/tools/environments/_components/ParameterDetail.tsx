"use client";

import { Field } from "@/app/admin/_components/Field";
import { Input } from "@/app/admin/_components/Input";
import { Textarea } from "@/app/admin/_components/Textarea";
import { type EnvironmentErrors, type ParamDraft, paramPath } from "@/lib/executionEnvironments";
import { CheckboxField } from "./CheckboxField";

/**
 * A parameter's optional details, under its row: the description the model
 * reads, the allowed values (one per line), and the type's own constraint —
 * a pattern for a string, a minimum/maximum for an integer or number — and,
 * for a string, whether a value may start with '-' (refused otherwise, so
 * the model cannot pass an option where a value belongs). A stored enum
 * that one-per-line text would alter shows read-only.
 */
export function ParameterDetail({
  toolIndex,
  index,
  param,
  errors,
  onChange,
}: {
  toolIndex: number;
  index: number;
  param: ParamDraft;
  errors: EnvironmentErrors;
  onChange: (param: ParamDraft) => void;
}) {
  const at = paramPath(toolIndex, index);
  const id = `environment-tool-${toolIndex}-param-${index}`;
  const numeric = param.type === "integer" || param.type === "number";
  // A stored enum the one-per-line editor cannot hold losslessly is shown
  // read-only and saved back untouched — while the type is unchanged (a
  // changed type cannot keep values of the old type).
  const lockedEnum = param.enumLocked && param.stored !== null && param.stored.type === param.type;
  return (
    <div
      className="mb-2 flex flex-col gap-3 py-3 pl-3"
      style={{ borderLeft: "2px solid var(--color-border-dark)" }}
    >
      <Input
        id={`${id}-description`}
        label="Description"
        value={param.description}
        placeholder="What the model should pass"
        onChange={(e) => onChange({ ...param, description: e.target.value })}
      />
      {lockedEnum ? (
        <Field label="Allowed values" id={`${id}-enum`} labelFor={null}>
          <code
            data-testid={`${id}-enum-locked`}
            className="font-mono text-xs break-all"
            style={{ color: "var(--color-text-secondary)" }}
          >
            {JSON.stringify(param.stored?.prop.enum)}
          </code>
          <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            Kept exactly as stored: these values cannot be edited here without changing them (a
            boolean list, a blank value, spaces at either end or a line break).
          </p>
        </Field>
      ) : (
        param.type !== "boolean" && (
          <Textarea
            id={`${id}-enum`}
            label="Allowed values (optional)"
            rows={2}
            value={param.enumText}
            helper="One per line. Leave empty to accept any value."
            error={errors[`${at}.enum`]}
            onChange={(e) => onChange({ ...param, enumText: e.target.value })}
          />
        )
      )}
      {param.type === "string" && (
        <Input
          id={`${id}-pattern`}
          label="Pattern (optional)"
          value={param.pattern}
          placeholder="^[a-z0-9_]+$"
          spellCheck={false}
          className="font-mono"
          helper="A regular expression every value must match."
          onChange={(e) => onChange({ ...param, pattern: e.target.value })}
        />
      )}
      {param.type === "string" && (
        <CheckboxField
          id={`${id}-allow-leading-dash`}
          label="Allow values starting with -"
          checked={param.allowLeadingDash}
          helper="Off: a value like '-rf' is refused, so it can never pass as an option."
          onChange={(allowLeadingDash) => onChange({ ...param, allowLeadingDash })}
        />
      )}
      {numeric && (
        <div className="grid grid-cols-2 gap-3">
          <Input
            id={`${id}-minimum`}
            label="Minimum (optional)"
            inputMode="decimal"
            value={param.minimum}
            error={errors[`${at}.minimum`]}
            onChange={(e) => onChange({ ...param, minimum: e.target.value })}
          />
          <Input
            id={`${id}-maximum`}
            label="Maximum (optional)"
            inputMode="decimal"
            value={param.maximum}
            error={errors[`${at}.maximum`]}
            onChange={(e) => onChange({ ...param, maximum: e.target.value })}
          />
        </div>
      )}
    </div>
  );
}
