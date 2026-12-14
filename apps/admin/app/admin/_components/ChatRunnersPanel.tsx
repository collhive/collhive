"use client";

import type { ChatRunnersOverview } from "@collhive/types";
import { Activity } from "lucide-react";
import { useEffect, useState } from "react";
import { useClient } from "@/lib/client";
import { Card } from "./Card";
import { Pill } from "./Pill";

/** How often the panel re-reads the runners (a runner beats every 5 s). */
const REFRESH_MS = 10_000;

/** "just now" / "12 s ago" / "3 min ago" for the age of a beat or a wait. */
export function ageLabel(seconds: number): string {
  if (seconds < 3) return "just now";
  if (seconds < 90) return `${Math.round(seconds)} s ago`;
  return `${Math.round(seconds / 60)} min ago`;
}

function waitLabel(seconds: number): string {
  if (seconds < 90) return `${Math.round(seconds)} s`;
  return `${Math.round(seconds / 60)} min`;
}

/**
 * The dashboard's "Chat runners" panel: every chat runner
 * with its slots in use out of its cap and its last beat, the chat turns waiting
 * for one and how long the oldest has waited. With no runner alive it says so -
 * prompts wait until one starts (they are never refused and never run
 * by the web tier). Counts and ages only: never a prompt, never a user's text.
 */
export function ChatRunnersPanel() {
  const client = useClient();
  const [overview, setOverview] = useState<ChatRunnersOverview | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const next = await client.admin.getChatRunners();
        if (cancelled) return;
        setOverview(next);
        setFailed(false);
      } catch {
        if (!cancelled) setFailed(true);
      }
    };
    void load();
    const interval = setInterval(load, REFRESH_MS);
    return () => {
      cancelled = true;
      clearInterval(interval);
    };
  }, [client]);

  const alive = overview?.runners.filter((r) => r.alive) ?? [];

  return (
    <div data-testid="chat-runners-panel">
      <Card
        header={{
          title: (
            <span className="inline-flex items-center gap-2">
              <Activity size={14} style={{ color: "var(--color-accent-text)" }} />
              Chat runners
            </span>
          ),
          action: overview ? (
            <span className="font-mono" data-testid="chat-runners-summary">
              {overview.slots_in_use}/{overview.capacity} slots · {overview.queued_turns} queued
            </span>
          ) : undefined,
        }}
      >
        {failed && !overview ? (
          <p className="text-sm" style={{ color: "var(--color-text-muted)" }}>
            Could not read the chat runners.
          </p>
        ) : !overview ? (
          <p className="text-sm" style={{ color: "var(--color-text-muted)" }}>
            Loading…
          </p>
        ) : (
          <div className="flex flex-col gap-3">
            {alive.length === 0 && (
              <p
                role="alert"
                data-testid="chat-runners-none"
                className="text-sm font-medium"
                style={{ color: "var(--color-error-on-elevated)" }}
              >
                No chat runner is running — prompts are waiting
              </p>
            )}
            {overview.runners.length > 0 && (
              <table className="w-full text-[12.5px]">
                <thead>
                  <tr
                    className="text-left text-[11px] uppercase"
                    style={{ color: "var(--color-text-muted)", letterSpacing: "0.04em" }}
                  >
                    <th className="py-1 font-semibold">Runner</th>
                    <th className="py-1 font-semibold">Slots</th>
                    <th className="py-1 font-semibold">Last beat</th>
                    <th className="py-1" />
                  </tr>
                </thead>
                <tbody>
                  {overview.runners.map((r) => (
                    <tr
                      key={r.id}
                      className="border-t"
                      style={{ borderColor: "var(--color-border-dark)" }}
                      data-testid="chat-runner-row"
                    >
                      <td className="py-2 font-mono" style={{ color: "var(--color-text-primary)" }}>
                        {r.label}
                      </td>
                      <td className="py-2 font-mono" style={{ color: "var(--color-text-primary)" }}>
                        {r.slots_in_use} / {r.cap}
                      </td>
                      <td className="py-2" style={{ color: "var(--color-text-muted)" }}>
                        {ageLabel(r.seconds_since_beat)}
                      </td>
                      <td className="py-2 text-right">
                        <Pill variant={r.alive ? "success" : "muted"}>
                          {r.alive ? "alive" : "stopped beating"}
                        </Pill>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            <div
              className="flex flex-wrap items-center gap-x-6 gap-y-1 text-[12.5px]"
              style={{ color: "var(--color-text-secondary)" }}
              data-testid="chat-runners-queue"
            >
              <span>
                <span className="font-mono">{overview.running_turns}</span> running
              </span>
              <span>
                <span className="font-mono">{overview.queued_turns}</span> queued
              </span>
              {overview.oldest_wait_seconds !== null && (
                <span data-testid="chat-runners-oldest">
                  oldest has waited{" "}
                  <span className="font-mono">{waitLabel(overview.oldest_wait_seconds)}</span>
                  {overview.stalled && <Pill variant="warn">stalled</Pill>}
                </span>
              )}
            </div>
          </div>
        )}
      </Card>
    </div>
  );
}
