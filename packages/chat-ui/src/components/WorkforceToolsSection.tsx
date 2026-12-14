import type { EmployeePersonaServer } from "@collhive/types";
import { useState } from "react";
import { getSetting, setSetting } from "../localUserSettings";
import WorkforceCollapsibleSection from "./WorkforceCollapsibleSection";

/**
 * A persona's TOOLS in the Workforce sidebar card: the MCP servers it attaches, each with the tools that
 * attachment reaches today — what the persona's own run works with on
 * every turn. A tool the caller's security profile denies, or their own
 * credential cannot see, is marked `restricted` (the persona is not
 * offered it for this caller). Omitted when the persona attaches nothing.
 *
 * The list is COLLAPSED by default behind a chevron button in
 * the section header (`aria-expanded` + `aria-controls`). The choice is
 * remembered per viewer and per persona in the local user settings
 * (`expandedPersonaTools`, localStorage via `@collhive/chat-core` — every
 * read/write is try/catch'd there; unreadable means collapsed). The list
 * element stays mounted and is toggled with `hidden`, so the button's
 * `aria-controls` always points at a real element (the shared
 * `WorkforceCollapsibleSection`).
 */
interface Props {
  personaId: string;
  servers: EmployeePersonaServer[];
}

export default function WorkforceToolsSection({ personaId, servers }: Props) {
  const [expanded, setExpanded] = useState<boolean>(
    () => getSetting("expandedPersonaTools")?.[personaId] === true
  );

  if (servers.length === 0) return null;

  function toggle() {
    const next = !expanded;
    setExpanded(next);
    const all = { ...(getSetting("expandedPersonaTools") ?? {}) };
    if (next) all[personaId] = true;
    else delete all[personaId];
    setSetting("expandedPersonaTools", all);
  }

  return (
    <WorkforceCollapsibleSection
      label="Tools"
      expanded={expanded}
      onToggle={toggle}
      testId="workforce-tools"
    >
      {servers.map((server) => (
        <div
          key={server.mcp_server_id}
          style={{ padding: "2px 4px", fontSize: 11, lineHeight: 1.5 }}
        >
          <span style={{ color: "var(--color-text-secondary)" }}>{server.display_name}</span>
          <span style={{ color: "var(--color-text-secondary)" }}>
            {" · "}
            {(server.tools ?? []).map((tool, i) => (
              <span
                key={tool.name}
                title={tool.restricted ? "Not available to you" : (tool.description ?? undefined)}
                style={{
                  textDecoration: tool.restricted ? "line-through" : undefined,
                  fontFamily: "var(--font-mono)",
                }}
              >
                {i > 0 ? ", " : ""}
                {tool.name}
                {tool.restricted ? " (restricted)" : ""}
              </span>
            ))}
          </span>
        </div>
      ))}
    </WorkforceCollapsibleSection>
  );
}
