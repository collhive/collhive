"use client";

import type { TurnOut } from "@collhive/types";
import type { DataTableColumn } from "@/app/admin/_components/DataTable";
import { DataTable } from "@/app/admin/_components/DataTable";
import {
  currentStepLabel,
  NO_TURNS_MESSAGE,
  notLiveLabel,
  turnStateLabel,
} from "@/lib/platformActivity";

const muted = { color: "var(--color-text-muted)" } as const;

const COLUMNS: DataTableColumn<TurnOut>[] = [
  {
    key: "user",
    header: "User",
    render: (t) => (
      <div className="flex flex-col py-1">
        <span>{t.user_display_name}</span>
        <span className="text-xs" style={muted}>
          {t.user_email}
        </span>
      </div>
    ),
  },
  {
    key: "personas",
    header: "Personas",
    render: (t) => (t.persona_names.length ? t.persona_names.join(", ") : "—"),
  },
  {
    key: "conversation",
    header: "Conversation",
    className: "font-mono text-xs",
    render: (t) => t.conversation_short,
  },
  {
    key: "state",
    header: "State",
    render: (t) => {
      const notLive = notLiveLabel(t);
      return (
        <div className="flex flex-col py-1">
          <span>{turnStateLabel(t)}</span>
          {notLive && (
            <span className="text-xs" style={muted}>
              {notLive}
            </span>
          )}
        </div>
      );
    },
  },
  {
    key: "step",
    header: "Current step",
    render: (t) => <span className="whitespace-nowrap">{currentStepLabel(t.current_step)}</span>,
  },
  {
    key: "held",
    header: "Connections held",
    className: "font-mono",
    render: (t) => (t.connections_held === null ? "—" : String(t.connections_held)),
  },
  {
    key: "runner",
    header: "Runner",
    className: "font-mono text-xs",
    render: (t) => t.runner_label ?? "—",
  },
];

/** One row per chat turn that is running, queued or paused. View only. */
export function TurnsTable({ turns, truncated }: { turns: TurnOut[]; truncated: boolean }) {
  return (
    <section className="flex flex-col gap-2" data-testid="activity-turns">
      <h2 className="text-sm font-semibold" style={{ color: "var(--color-text-primary)" }}>
        Chat turns
      </h2>
      <DataTable
        aria-label="Chat turns"
        columns={COLUMNS}
        rows={turns}
        getRowId={(t) => `${t.conversation_id}-${t.started_at}`}
        page={1}
        pageSize={Math.max(turns.length, 1)}
        totalCount={turns.length}
        onPageChange={() => {}}
        hideFooter
        emptyMessage={NO_TURNS_MESSAGE}
      />
      {truncated && (
        <p className="text-xs" data-testid="turns-truncated" style={muted}>
          Showing the first {turns.length}
        </p>
      )}
    </section>
  );
}
