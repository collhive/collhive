"use client";

import type { ServiceResponse } from "@collhive/types";
import { ReadToolsAsMe } from "./ReadToolsAsMe";
import { ServiceToolRow } from "./ServiceToolRow";

/**
 * The Tools tab of a service that runs an existing MCP server: the tools
 * the server listed when the newest version was read, each with a switch and a classification.
 * Both are live settings (not versioned) saved at once; the tools themselves belong to a
 * version, and a changed list needs a new version published. "Read tools as me" is here for a
 * server that would not list its tools without a real credential.
 */
export function ServiceToolsTab({
  service,
  onChanged,
}: {
  service: ServiceResponse;
  onChanged: () => void;
}) {
  const revision = service.draft_revision ?? service.latest_revision;
  return (
    <div className="flex flex-col gap-4">
      <p className="text-xs" style={{ color: "var(--color-text-muted)" }}>
        These settings apply from the next call and are not part of a version. The tools themselves
        belong to a version: a server that changes its tools needs a new version, published, before
        employees see them.
      </p>
      <ReadToolsAsMe service={service} onChanged={onChanged} />
      {service.tools.length === 0 ? (
        <p
          className="text-sm"
          data-testid="service-tools-empty"
          style={{ color: "var(--color-text-secondary)" }}
        >
          {revision?.status === "failed"
            ? "The newest version could not list its tools (see the Code tab). If the server needs a credential to start, use Read tools as me."
            : "No tools yet: they are read from the server when a version is built."}
        </p>
      ) : (
        <ul
          aria-label="Tools"
          className="flex flex-col"
          style={{ border: "1px solid var(--color-border-dark)", borderBottom: "none" }}
        >
          {service.tools.map((tool) => (
            <ServiceToolRow
              key={tool.name}
              serviceId={service.id}
              tool={tool}
              onChanged={onChanged}
            />
          ))}
        </ul>
      )}
    </div>
  );
}
