"use client";

import type { HealthResponse } from "@collhive/types";
import { AlertTriangle, CheckCircle2, Loader2, XCircle } from "lucide-react";
import { useEffect, useState } from "react";
import { useClient } from "@/lib/client";

type PlatformStatus = "loading" | "operational" | "degraded" | "offline";

/** What the pill says for the first failing health check:
 * `chat_runner` is not a subsystem that is "unreachable" - it is no runner
 * alive, or a queue that is not moving). */
function degradedLabel(reason: string | null): string {
  if (reason === "chat_runner") {
    return "Degraded — chat_runner: no chat runner is alive, or chat turns are waiting too long";
  }
  return `Degraded — ${reason ?? "subsystem"} unreachable`;
}

export function PlatformStatusPill() {
  const client = useClient();
  const [status, setStatus] = useState<PlatformStatus>("loading");
  const [degradedReason, setDegradedReason] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;

    const check = async () => {
      try {
        const r: HealthResponse = await client.getHealth();
        if (cancelled) return;
        if (r.status === "ok") {
          setStatus("operational");
          setDegradedReason(null);
        } else {
          setStatus("degraded");
          const firstFailing = Object.entries(r.checks).find(([, v]) => v !== "ok");
          setDegradedReason(firstFailing ? firstFailing[0] : "unknown");
        }
      } catch {
        if (cancelled) return;
        setStatus("offline");
      }
    };

    check();
    const interval = setInterval(check, 30_000);
    return () => {
      cancelled = true;
      clearInterval(interval);
    };
  }, [client]);

  const config = {
    loading: {
      bg: "color-mix(in srgb, var(--color-text-primary) 4%, transparent)",
      border: "var(--color-border-dark)",
      Icon: Loader2,
      iconColor: "var(--color-text-muted)",
      label: "Checking platform status…",
      spin: true,
    },
    operational: {
      bg: "color-mix(in srgb, var(--color-success) 6%, transparent)",
      border: "color-mix(in srgb, var(--color-success) 20%, transparent)",
      Icon: CheckCircle2,
      iconColor: "var(--color-success)",
      label: "Platform is operational",
      spin: false,
    },
    degraded: {
      bg: "color-mix(in srgb, var(--color-attention) 8%, transparent)",
      border: "color-mix(in srgb, var(--color-attention) 25%, transparent)",
      Icon: AlertTriangle,
      iconColor: "var(--color-attention)",
      label: degradedLabel(degradedReason),
      spin: false,
    },
    offline: {
      bg: "color-mix(in srgb, var(--color-error) 8%, transparent)",
      border: "color-mix(in srgb, var(--color-error) 25%, transparent)",
      Icon: XCircle,
      iconColor: "var(--color-error)",
      label: "Backend unreachable",
      spin: false,
    },
  }[status];

  const { Icon, bg, border, iconColor, label, spin } = config;

  return (
    // Rounded-none, no `col-span-3`: the restyled
    // Overview renders this full-width on its own row, not inside the
    // old 3-column bento grid — sharp corners per every other admin
    // primitive.
    <div
      className="flex items-center gap-3 rounded-none border px-6 py-4"
      style={{ background: bg, borderColor: border }}
    >
      <Icon size={18} className={spin ? "animate-spin" : ""} style={{ color: iconColor }} />
      <span className="text-sm font-medium text-[var(--color-text-primary)]">{label}</span>
    </div>
  );
}
