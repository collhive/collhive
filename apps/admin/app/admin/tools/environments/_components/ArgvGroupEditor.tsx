"use client";

import { Btn } from "@/app/admin/_components/Btn";
import { OrderedListEditor } from "@/app/admin/_components/OrderedListEditor";
import { Select } from "@/app/admin/_components/Select";
import {
  type EnvironmentErrors,
  type GroupDraft,
  listErrorId,
  newToken,
  PARAM_NAME_RE,
  type ParamDraft,
  type TokenDraft,
} from "@/lib/executionEnvironments";
import { anchorProps } from "./anchorProps";

/**
 * One "only when" group of a tool's command: the
 * parameter it depends on — an optional parameter ("is given") or a
 * boolean one ("is true"; a required boolean is offered too) — and the one
 * or more arguments it adds when that holds. "Make plain arguments" turns
 * the group back into ordinary arguments, in place. A required non-boolean
 * parameter is not offered (the group would always be included); a stored
 * group already on one keeps it selected, with the error under it.
 */
export function ArgvGroupEditor({
  id,
  at,
  label,
  group,
  params,
  errors,
  anchorErrorId,
  renderToken,
  onChange,
  onUngroup,
}: {
  /** The group's DOM id prefix (`environment-tool-<i>-argv-<k>`). */
  id: string;
  /** The group's error path (`tools[i].argv_template[k]`). */
  at: string;
  /** The group's spoken name ("argument group 2 of render"). */
  label: string;
  group: GroupDraft;
  params: ParamDraft[];
  errors: EnvironmentErrors;
  /** A list-level error this group's first control stands for (the
   * command's own error, when the group sits first). */
  anchorErrorId?: string;
  /** Renders one of the group's tokens (the editor's shared token input). */
  renderToken: (token: TokenDraft, index: number) => React.ReactNode;
  onChange: (group: GroupDraft) => void;
  onUngroup: () => void;
}) {
  const named = params.filter((p) => PARAM_NAME_RE.test(p.name));
  const eligible = named.filter((p) => p.type === "boolean" || !p.required);
  const current = named.find((p) => p.name === group.when);
  const options = current && !eligible.includes(current) ? [...eligible, current] : eligible;
  const anchorIds = [errors[at] ? listErrorId(at) : null, anchorErrorId ?? null]
    .filter(Boolean)
    .join(" ");
  const conditionOf = (p: ParamDraft) =>
    `${p.name} ${p.type === "boolean" ? "is true" : "is given"}`;
  return (
    <fieldset
      className="m-0 flex min-w-0 flex-col gap-2 p-3"
      style={{ border: "1px dashed var(--color-border-dark)" }}
      data-agent-id={id}
      aria-label={label}
    >
      {errors[at] && (
        <p
          id={listErrorId(at)}
          className="text-xs"
          role="alert"
          style={{ color: "var(--color-error)" }}
        >
          {errors[at]}
        </p>
      )}
      <div className="flex flex-wrap items-end gap-3">
        <div className="min-w-[200px] flex-1">
          <Select
            id={`${id}-when`}
            label="Only when"
            value={current ? group.when : ""}
            error={errors[`${at}.when`]}
            // The group's own error (a refused shape, a group standing as
            // the program) and a list-level one have no input of their
            // own: this select stands for them, so a refused save's focus
            // step lands here.
            {...anchorProps(`${id}-when`, errors[`${at}.when`], anchorIds || undefined)}
            helper="Optional parameters: included when given. True/false ones: when true."
            onChange={(e) => onChange({ ...group, when: e.target.value })}
          >
            <option value="">Choose a parameter…</option>
            {options.map((p) => (
              <option key={p.key} value={p.name}>
                {conditionOf(p)}
              </option>
            ))}
          </Select>
        </div>
        <Btn
          variant="secondary"
          size="sm"
          data-agent-id={`${id}-ungroup`}
          aria-label={`Make plain arguments of ${label}`}
          onClick={onUngroup}
        >
          Make plain arguments
        </Btn>
      </div>
      <OrderedListEditor
        aria-label={`Arguments of ${label}`}
        items={group.tokens}
        onChange={(tokens) => onChange({ ...group, tokens })}
        getKey={(t) => t.key}
        itemLabel={(t, m) => `${t.value || `argument ${m + 1}`} of ${label}`}
        createItem={() => newToken()}
        addLabel="Add argument to group"
        minItems={1}
        renderItem={renderToken}
      />
    </fieldset>
  );
}
