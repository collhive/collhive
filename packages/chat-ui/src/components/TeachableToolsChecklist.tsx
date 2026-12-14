import type { TeachableServer } from "@collhive/types";
import { Fragment } from "react";
import { teachableToolKey } from "../teachableToolKey";
import TeachableToolRow from "./TeachableToolRow";

/**
 * The "Tools it may use" checklist body, without a dimmed
 * "not granted to you" row: `servers` here is already `GET
 * /api/skills/teachable-tools`'s response — ONLY the tools the home
 * persona attaches that the caller's profile allows, so there is nothing ungranted left to dim. Grouped by attached MCP
 * server, rendering each server's `display_name`.
 */
interface Props {
  servers: TeachableServer[];
  personaName: string;
  checked: Set<string>;
  onToggle: (key: string) => void;
}

export default function TeachableToolsChecklist({
  servers,
  personaName,
  checked,
  onToggle,
}: Props) {
  if (servers.length === 0) {
    return (
      <div
        style={{
          border: "1px solid var(--color-border-dark)",
          borderRadius: 0,
          padding: "14px",
          fontSize: 11,
          color: "var(--color-text-secondary)",
        }}
      >
        {personaName} attaches no tools you can use — this skill will answer without tools.
      </div>
    );
  }

  return (
    <div
      style={{
        border: "1px solid var(--color-border-dark)",
        borderRadius: 0,
        overflow: "hidden",
      }}
    >
      {servers.map((server, serverIndex) => (
        <Fragment key={server.mcp_server_id}>
          <div
            style={{
              padding: "6px 14px",
              borderBottom: "1px solid var(--color-border-dark)",
              fontSize: 10,
              fontFamily: "var(--font-mono)",
              letterSpacing: "0.05em",
              color: "var(--color-text-secondary)",
            }}
          >
            via {server.display_name}
          </div>
          {server.tools.map((tool, toolIndex) => {
            const key = teachableToolKey(tool.mcp_server_id, tool.mcp_tool);
            const isLastOverall =
              serverIndex === servers.length - 1 && toolIndex === server.tools.length - 1;
            return (
              <TeachableToolRow
                key={key}
                tool={tool}
                checked={checked.has(key)}
                onToggle={() => onToggle(key)}
                isLast={isLastOverall}
              />
            );
          })}
        </Fragment>
      ))}
    </div>
  );
}
