"use client";

import type { WrapperOperation } from "@collhive/types";
import { ChevronDown, ChevronRight } from "lucide-react";
import { useEffect, useRef, useState } from "react";

const METHOD_COLORS: Record<string, string> = {
  GET: "var(--color-ok)",
  POST: "var(--color-warm-authority)",
  PUT: "var(--color-info)",
  PATCH: "var(--color-method-patch)",
  DELETE: "var(--color-error)",
};

export function OperationsList({
  operations,
  onToggle,
  transport,
  highlightOp,
}: {
  operations: WrapperOperation[];
  onToggle?: (name: string, enabled: boolean) => void;
  transport?: "http" | "cli_subprocess";
  highlightOp?: string;
}) {
  const [expanded, setExpanded] = useState<string | null>(null);
  const [highlightedOp, setHighlightedOp] = useState<string | null>(null);
  const rowRefs = useRef<Record<string, HTMLDivElement | null>>({});

  useEffect(() => {
    if (!highlightOp) return;
    const op = operations.find((o) => o.name === highlightOp);
    if (!op) return;

    setExpanded(highlightOp);
    setHighlightedOp(highlightOp);

    const el = rowRefs.current[highlightOp];
    if (el) {
      el.scrollIntoView({ block: "center", behavior: "smooth" });
    }
    const timer = setTimeout(() => setHighlightedOp(null), 2000);
    return () => clearTimeout(timer);
  }, [highlightOp, operations]);

  return (
    <div className="flex flex-col gap-1">
      {operations.map((op) => {
        const isExpanded = expanded === op.name;
        const methodColor =
          (op.method ? METHOD_COLORS[op.method] : undefined) ?? "var(--color-text-muted)";

        const isHighlighted = highlightedOp === op.name;
        return (
          <div
            key={op.name}
            ref={(el) => {
              rowRefs.current[op.name] = el;
            }}
            className="rounded-none border"
            style={{
              borderColor: isHighlighted
                ? "var(--color-warm-authority)"
                : "var(--color-border-dark)",
              background: op.enabled
                ? "transparent"
                : "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
              opacity: op.enabled ? 1 : 0.5,
              boxShadow: isHighlighted
                ? "0 0 0 2px color-mix(in srgb, var(--color-warm-authority) 35%, transparent)"
                : undefined,
              transition: "border-color 0.4s ease, box-shadow 0.4s ease",
            }}
          >
            <div className="flex items-center gap-2 px-3 py-2">
              {onToggle && (
                <input
                  type="checkbox"
                  checked={op.enabled}
                  onChange={(e) => onToggle(op.name, e.target.checked)}
                  className="shrink-0"
                />
              )}
              {transport === "cli_subprocess" ? (
                <code
                  className="shrink-0 rounded-none px-1.5 py-0.5 text-xs font-bold"
                  style={{
                    background: "color-mix(in srgb, var(--color-debug) 13%, transparent)",
                    color: "var(--color-method-patch)",
                    maxWidth: "8rem",
                  }}
                >
                  {op.subcommand ?? "cli"}
                </code>
              ) : (
                <span
                  className="shrink-0 rounded-none px-1.5 py-0.5 text-xs font-bold"
                  style={{
                    background: `${methodColor}22`,
                    color: methodColor,
                    minWidth: "3.5rem",
                    textAlign: "center",
                  }}
                >
                  {op.method}
                </span>
              )}
              <code
                className="flex-1 truncate text-xs"
                style={{ color: "var(--color-text-secondary)" }}
              >
                {transport === "cli_subprocess" ? op.args_template || "—" : op.path}
              </code>
              <span className="truncate text-xs" style={{ color: "var(--color-text-muted)" }}>
                {op.name}
              </span>
              <button
                type="button"
                onClick={() => setExpanded(isExpanded ? null : op.name)}
                style={{ color: "var(--color-text-muted)" }}
                aria-label={isExpanded ? "Collapse" : "Expand"}
              >
                {isExpanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
              </button>
            </div>

            {isExpanded && (
              <div
                className="border-t px-3 pb-3 pt-2"
                style={{ borderColor: "var(--color-border-dark)" }}
              >
                <p className="mb-2 text-xs" style={{ color: "var(--color-text-muted)" }}>
                  {op.description}
                </p>
                {op.parameters.length > 0 && (
                  <table className="w-full text-xs">
                    <thead>
                      <tr style={{ color: "var(--color-text-muted)" }}>
                        <th className="pb-1 text-left font-medium">Name</th>
                        <th className="pb-1 text-left font-medium">In</th>
                        <th className="pb-1 text-left font-medium">Type</th>
                        <th className="pb-1 text-left font-medium">Required</th>
                      </tr>
                    </thead>
                    <tbody>
                      {op.parameters.map((p) => (
                        <tr key={p.name} style={{ color: "var(--color-text-secondary)" }}>
                          <td className="py-0.5 pr-3 font-mono">{p.name}</td>
                          <td className="py-0.5 pr-3">{p.param_in}</td>
                          <td className="py-0.5 pr-3">{p.type}</td>
                          <td className="py-0.5">{p.required ? "yes" : "no"}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
                {op.parameters.length === 0 && (
                  <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
                    No parameters
                  </p>
                )}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}
