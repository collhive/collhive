"use client";

import type { AlwaysOnToolResponse } from "@collhive/types";
import { Pill } from "@/app/admin/_components/Pill";
import { ToolInputSchema } from "@/app/admin/_components/ToolInputSchema";

/**
 * An always-on tool on the Built-in tab (`read_more`). Listed for
 * information only: it has no settings, is not attached to a persona or named
 * in a security profile, and is offered to the model automatically — here,
 * only in an answer where a tool result was cut. Its Input schema comes with
 * the listing (the tool is built per turn, so it is not in the manifest).
 */
export function AlwaysOnToolCard({ tool }: { tool: AlwaysOnToolResponse }) {
  return (
    <section
      aria-label={tool.name}
      data-agent-id={`builtin-always-on-${tool.name}`}
      className="space-y-3 rounded-none border p-5"
      style={{
        background: "color-mix(in srgb, var(--color-text-primary) 2%, transparent)",
        borderColor: "var(--color-border-dark)",
      }}
    >
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="font-mono text-sm font-semibold text-[var(--color-text-primary)]">
          {tool.name}
        </h2>
        <Pill variant="muted">Always on</Pill>
        <span
          className="text-xs"
          data-testid={`builtin-always-on-availability-${tool.name}`}
          style={{ color: "var(--color-text-secondary)" }}
        >
          {tool.availability}
        </span>
      </div>
      <p className="text-[13px] leading-normal" style={{ color: "var(--color-text-secondary)" }}>
        {tool.description}
      </p>
      <ToolInputSchema idKey={`builtin-${tool.name}`} schema={tool.input_schema} />
    </section>
  );
}
