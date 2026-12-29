"use client";

import { Input } from "@/app/admin/_components/Input";
import { Pill } from "@/app/admin/_components/Pill";
import { Select } from "@/app/admin/_components/Select";
import {
  type EnvironmentErrors,
  PARAM_TYPES,
  type ParamDraft,
  type ParamType,
  paramPath,
  SECRET_KEYWORD,
} from "@/lib/executionEnvironments";
import { anchorProps } from "./anchorProps";
import { CheckboxField } from "./CheckboxField";

/** One parameter's main row in the builder: name, type, required. */
export function ParameterRow({
  toolIndex,
  index,
  param,
  errors,
  anchorErrorId,
  onChange,
}: {
  toolIndex: number;
  index: number;
  param: ParamDraft;
  errors: EnvironmentErrors;
  /** A list-level error this name input stands for (the tool's schema
   * error lands on its first parameter): it is marked invalid and
   * described by that message. */
  anchorErrorId?: string;
  onChange: (param: ParamDraft) => void;
}) {
  const at = paramPath(toolIndex, index);
  const id = `environment-tool-${toolIndex}-param-${index}`;
  const nameError = errors[`${at}.name`] ?? errors[at];
  return (
    <div className="flex flex-wrap items-end gap-3">
      <div className="min-w-[160px] flex-1">
        <Input
          id={`${id}-name`}
          label="Parameter"
          value={param.name}
          placeholder="path"
          spellCheck={false}
          autoComplete="off"
          // A server refusal naming this parameter (`tools[i].input_schema.
          // properties.<name>`) lands here, under its name.
          error={nameError}
          {...anchorProps(`${id}-name`, nameError, anchorErrorId)}
          onChange={(e) => onChange({ ...param, name: e.target.value })}
        />
      </div>
      <div className="w-36">
        <Select
          id={`${id}-type`}
          label="Type"
          value={param.type}
          onChange={(e) => onChange({ ...param, type: e.target.value as ParamType })}
        >
          {PARAM_TYPES.map((t) => (
            <option key={t} value={t}>
              {t}
            </option>
          ))}
        </Select>
      </div>
      {param.extra[SECRET_KEYWORD] === true && (
        <div className="pb-2" data-testid={`${id}-secret`}>
          <Pill variant="warn">Takes a secret</Pill>
        </div>
      )}
      <div className="pb-2">
        <CheckboxField
          id={`${id}-required`}
          label="Required"
          checked={param.required}
          onChange={(required) => onChange({ ...param, required })}
        />
      </div>
    </div>
  );
}
