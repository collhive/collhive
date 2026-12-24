import type { DashboardItem, DashboardModel } from "@collhive/chat-core";
import type { EmployeePersona } from "@collhive/types";
import { ArrowLeft } from "lucide-react";
import { useEffect } from "react";
import DashboardSection from "./DashboardSection";

interface Props {
  model: DashboardModel;
  /** The first read has not landed yet. */
  loading: boolean;
  personas: EmployeePersona[];
  onClose: () => void;
  onOpen: (item: DashboardItem) => void;
  onStop: (conversationId: string) => void;
  onAnswerConfirm: (
    conversationId: string,
    requestId: string,
    approved: boolean,
    dontAskAgain: boolean
  ) => void;
  canAct: boolean;
}

/**
 * The Dashboard: everything happening across the employee's personas in the
 * main panel - what needs them, what is running, what finished, what is coming
 * up and what happened lately. Opens only from its sidebar entry.
 */
export default function DashboardScreen({
  model,
  loading,
  personas,
  onClose,
  onOpen,
  onStop,
  onAnswerConfirm,
  canAct,
}: Props) {
  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") onClose();
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  const common = { personas, onOpen, onStop, onAnswerConfirm, canAct };
  const recent = [...model.recentConversations, ...model.recentRuns];

  return (
    <div
      data-testid="dashboard-screen"
      style={{
        display: "flex",
        flexDirection: "column",
        flex: 1,
        minHeight: 0,
        minWidth: 0,
        width: "100%",
        background: "var(--color-ink)",
      }}
    >
      <div
        style={{
          height: 48,
          flexShrink: 0,
          display: "flex",
          alignItems: "center",
          gap: 12,
          padding: "0 16px",
          background: "var(--color-chrome)",
          borderBottom: "1px solid var(--color-border-dark)",
        }}
      >
        <button
          type="button"
          onClick={onClose}
          style={{
            background: "none",
            border: "none",
            padding: 0,
            fontFamily: "var(--font-mono)",
            fontSize: 11,
            color: "var(--color-text-secondary)",
            cursor: "pointer",
          }}
        >
          <ArrowLeft
            size={12}
            aria-hidden="true"
            style={{ verticalAlign: "-2px", marginRight: 4 }}
          />
          Back to chat
        </button>
        <h1
          style={{ margin: 0, fontSize: 14, fontWeight: 500, color: "var(--color-text-primary)" }}
        >
          Dashboard
        </h1>
      </div>
      <div style={{ flex: 1, overflowY: "auto", overflowX: "hidden", padding: "20px 16px" }}>
        {loading ? (
          <div style={{ fontSize: 12, color: "var(--color-text-secondary)" }}>Loading…</div>
        ) : (
          <div
            style={{
              maxWidth: 760,
              margin: "0 auto",
              display: "flex",
              flexDirection: "column",
              gap: 24,
              minWidth: 0,
            }}
          >
            <DashboardSection
              id="needs-you"
              cut={model.countsCut}
              title="Needs you"
              items={model.needsYou.items}
              emptyText="Nothing needs you"
              {...common}
            />
            <DashboardSection
              id="running"
              cut={model.countsCut}
              title="Running now"
              items={model.running.items}
              emptyText="Nothing is running"
              {...common}
            />
            <DashboardSection
              id="ready"
              cut={model.countsCut}
              title="Results ready"
              items={model.ready.items}
              emptyText="No new results"
              {...common}
            />
            <DashboardSection
              id="coming-up"
              title="Coming up"
              items={model.comingUp.items}
              emptyText="Nothing scheduled in the next 7 days"
              {...common}
            />
            <DashboardSection
              id="recently"
              title="Recently"
              items={recent}
              emptyText="Nothing yet"
              showAllByDefault
              {...common}
            />
          </div>
        )}
      </div>
    </div>
  );
}
