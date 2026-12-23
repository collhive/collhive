"use client";

import { Btn } from "@/app/admin/_components/Btn";
import { Field } from "@/app/admin/_components/Field";
import { PasswordInput } from "@/app/admin/_components/PasswordInput";
import { Select } from "@/app/admin/_components/Select";

export type WrapperKeyScope = "shared" | "per_user";

/**
 * The API key settings of a wrapper using key authentication: whose key it is
 * (one shared key, or each employee's own) and, for a shared key, the write-only
 * key field MCP servers use (a masked value with a Change button once one is stored).
 *
 * Where the key goes is not chosen here: it is the wrapper's own token template
 * (the header below for HTTP, the environment variable for a command).
 */
export function WrapperKeyAuthFields({
  scope,
  onScopeChange,
  hasKey,
  editingKey,
  onEditKey,
  keyValue,
  onKeyChange,
}: {
  scope: WrapperKeyScope;
  onScopeChange: (scope: WrapperKeyScope) => void;
  /** A shared key is already stored (write-only: it is never sent back). */
  hasKey: boolean;
  editingKey: boolean;
  onEditKey: () => void;
  keyValue: string;
  onKeyChange: (value: string) => void;
}) {
  return (
    <div className="flex flex-col gap-3">
      <Select
        label="Whose key"
        id="wrapper-key-scope"
        value={scope}
        onChange={(e) => onScopeChange(e.target.value as WrapperKeyScope)}
        helper={
          scope === "per_user"
            ? "Each employee is asked for their own key the first time they use this wrapper."
            : "One key, stored encrypted, sent on every call."
        }
      >
        <option value="shared">Shared — one key for everyone</option>
        <option value="per_user">Per employee — each enters their own</option>
      </Select>

      {scope === "shared" &&
        (hasKey && !editingKey ? (
          <Field label="API key" id="wrapper-api-key" labelFor={null}>
            {/* biome-ignore lint/a11y/useSemanticElements: a labelled group of a masked value and its Change button, not a fieldset of form controls */}
            <div
              role="group"
              aria-labelledby="wrapper-api-key-label"
              className="flex items-center gap-2"
            >
              <span
                className="flex-1 font-mono text-sm"
                style={{ color: "var(--color-text-muted)" }}
              >
                ••••••••••••
              </span>
              <Btn variant="secondary" size="sm" onClick={onEditKey}>
                Change
              </Btn>
            </div>
          </Field>
        ) : (
          <PasswordInput
            label="API key"
            id="wrapper-api-key"
            value={keyValue}
            onChange={(e) => onKeyChange(e.target.value)}
            placeholder="Paste API key"
            autoComplete="off"
          />
        ))}
    </div>
  );
}
