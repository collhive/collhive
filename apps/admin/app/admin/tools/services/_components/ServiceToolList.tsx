"use client";

import type { ServiceToolResponse } from "@collhive/types";
import { Pill } from "@/app/admin/_components/Pill";
import { secretInputNames } from "@/lib/executionEnvironments";

/** The tools a version declares: name, read-only / destructive pills, description. */
export function ServiceToolList({ tools }: { tools: readonly ServiceToolResponse[] }) {
  return (
    <ul
      aria-label="Tools"
      className="flex flex-col"
      style={{ border: "1px solid var(--color-border-dark)" }}
    >
      {tools.map((tool, i) => (
        <li
          key={tool.name}
          data-testid={`service-tool-${tool.name}`}
          className="flex flex-col gap-1 px-3 py-2"
          style={{ borderTop: i === 0 ? "none" : "1px solid var(--color-border-dark)" }}
        >
          <span className="flex flex-wrap items-center gap-2">
            <span className="font-mono text-xs" style={{ color: "var(--color-text-primary)" }}>
              {tool.name}
            </span>
            {tool.read_only && <Pill variant="success">Read-only</Pill>}
            {tool.destructive && <Pill variant="error">Destructive</Pill>}
            {secretInputNames(tool.input_schema).map((input) => (
              <Pill key={input} variant="warn">
                Takes a secret: {input}
              </Pill>
            ))}
          </span>
          {tool.description && (
            <span className="text-xs" style={{ color: "var(--color-text-secondary)" }}>
              {tool.description}
            </span>
          )}
        </li>
      ))}
    </ul>
  );
}
