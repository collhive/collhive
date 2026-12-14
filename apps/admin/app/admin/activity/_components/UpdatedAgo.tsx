"use client";

import { useEffect, useState } from "react";
import { updatedAgo } from "@/lib/platformActivity";

/** "Updated N s ago": owns the 1 s tick so nothing else re-renders with it. */
export function UpdatedAgo({ receivedAt }: { receivedAt: number | null }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, []);
  return (
    <p
      className="text-xs"
      data-testid="activity-updated"
      style={{ color: "var(--color-text-muted)" }}
    >
      {updatedAgo(receivedAt === null ? 0 : Math.max(0, (now - receivedAt) / 1000))}
    </p>
  );
}
