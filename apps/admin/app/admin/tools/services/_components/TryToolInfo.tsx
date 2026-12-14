"use client";

import type { ServiceToolResponse } from "@collhive/types";
import { Pill } from "@/app/admin/_components/Pill";
import { parametersOf } from "@/lib/services";

/** The chosen tool's description and the parameters of its input schema, beside the arguments. */
export function TryToolInfo({ tool }: { tool: ServiceToolResponse }) {
  const params = parametersOf(tool.input_schema);
  return (
    <div
      data-testid="try-tool-info"
      className="flex flex-col gap-2 p-3 text-xs"
      style={{ border: "1px solid var(--color-border-dark)" }}
    >
      <span className="flex flex-wrap items-center gap-2">
        <span className="font-mono" style={{ color: "var(--color-text-primary)" }}>
          {tool.name}
        </span>
        {tool.read_only && <Pill variant="success">Read-only</Pill>}
        {tool.destructive && <Pill variant="error">Destructive</Pill>}
      </span>
      {tool.description && (
        <span style={{ color: "var(--color-text-secondary)" }}>{tool.description}</span>
      )}
      {params.length === 0 ? (
        <span style={{ color: "var(--color-text-muted)" }}>This tool takes no arguments.</span>
      ) : (
        <ul aria-label="Parameters" className="flex flex-col gap-1">
          {params.map((p) => (
            <li key={p.name}>
              <span className="font-mono" style={{ color: "var(--color-text-primary)" }}>
                {p.name}
              </span>{" "}
              <span style={{ color: "var(--color-text-muted)" }}>
                {p.type}, {p.required ? "required" : "optional"}
              </span>
              {p.description && (
                <span style={{ color: "var(--color-text-secondary)" }}> - {p.description}</span>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
