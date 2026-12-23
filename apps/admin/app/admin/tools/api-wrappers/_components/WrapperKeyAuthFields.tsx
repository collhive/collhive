"use client";

import { Btn } from "@/app/admin/_components/Btn";
import { PasswordInput } from "@/app/admin/_components/PasswordInput";

export type WrapperKeyScope = "shared" | "per_user";

const labelCls = "block text-xs font-medium mb-1";
const selectCls =
  "w-full rounded-none border bg-transparent px-3 py-2 text-sm text-[var(--color-text-primary)] outline-none cursor-pointer";
const selectStyle = {
  borderColor: "var(--color-border-dark)",
  background: "var(--color-surface-elevated)",
};

/**
 * The API key settings of a wrapper using key authentication: whose key it is
 * (one shared key, or each employee's own) and, for a shared key, the write-only
 * key field MCP servers use (a masked value with a Change button once one is stored).
 * Labelled like the rest of the wrapper form.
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
      <div>
        <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
          Whose key
        </p>
        <select
          aria-label="Whose key"
          value={scope}
          onChange={(e) => onScopeChange(e.target.value as WrapperKeyScope)}
          className={selectCls}
          style={selectStyle}
        >
          <option value="shared">Shared — one key for everyone</option>
          <option value="per_user">Per employee — each enters their own</option>
        </select>
        <p className="mt-1 text-xs" style={{ color: "var(--color-text-muted)" }}>
          {scope === "per_user"
            ? "Each employee is asked for their own key the first time they use this wrapper."
            : "One key, stored encrypted, sent on every call."}
        </p>
      </div>

      {scope === "shared" && (
        <div>
          <p className={labelCls} style={{ color: "var(--color-text-muted)" }}>
            API key
          </p>
          {hasKey && !editingKey ? (
            <div className="flex items-center gap-2">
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
          ) : (
            <PasswordInput
              aria-label="API key"
              id="wrapper-api-key"
              value={keyValue}
              onChange={(e) => onKeyChange(e.target.value)}
              placeholder="Paste API key"
              autoComplete="off"
            />
          )}
        </div>
      )}
    </div>
  );
}
