"use client";

import type { WrapperResponse } from "@collhive/types";
import { useState } from "react";
import { OperationTestPanel } from "./OperationTestPanel";

const inputCls =
  "w-full rounded-none border bg-transparent px-3 py-2 text-sm text-[var(--color-text-primary)] outline-none";
const inputStyle = {
  borderColor: "var(--color-border-dark)",
  background: "var(--color-surface-elevated)",
};

/**
 * The MCP Servers table's row-level "Test operation" `InlinePanel` content
 * — a wrapper has MANY operations, unlike the per-
 * operation "Test" button inside `OperationEditor.tsx` (which already
 * knows which one), so this adds an operation picker above the shared
 * `OperationTestPanel` body. Defaults to the first ENABLED operation.
 */
export function WrapperOperationTestPanel({ wrapper }: { wrapper: WrapperResponse }) {
  const enabledOps = wrapper.operations.filter((op) => op.enabled);
  const [selectedName, setSelectedName] = useState(enabledOps[0]?.name ?? "");
  const selected = enabledOps.find((op) => op.name === selectedName) ?? enabledOps[0];

  if (!selected) {
    return (
      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        This wrapper has no enabled operations to test.
      </p>
    );
  }

  return (
    <div className="flex flex-col gap-4">
      {enabledOps.length > 1 && (
        <div>
          <label
            className="mb-1.5 block text-xs font-semibold uppercase tracking-wider"
            style={{ color: "var(--color-text-muted)" }}
            htmlFor="wrapper-test-operation-select"
          >
            Operation
          </label>
          <select
            id="wrapper-test-operation-select"
            className={`${inputCls} cursor-pointer`}
            style={inputStyle}
            value={selected.name}
            onChange={(e) => setSelectedName(e.target.value)}
          >
            {enabledOps.map((op) => (
              <option key={op.name} value={op.name}>
                {op.name}
              </option>
            ))}
          </select>
        </div>
      )}
      <OperationTestPanel key={selected.name} wrapperId={wrapper.id} operation={selected} />
    </div>
  );
}
