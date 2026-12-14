import { useCallback, useRef, useState } from "react";

/**
 * Which Workforce cards are open: persona ids and the non-persona
 * group keys share one set. Owned by `ChatScreen` — not by `WorkforceSection` —
 * because the collapsed sidebar unmounts the section (the screens that open in
 * the chat panel no longer do), and a round trip must not reset
 * what the employee had open.
 *
 * `applyTarget` adds the auto-open target, but only when it differs from the
 * last one applied (kept here too, so a remount does not re-add a card the
 * employee closed); it never closes anything.
 */
export interface WorkforceOpenKeys {
  openKeys: ReadonlySet<string>;
  setOpen: (key: string, open: boolean) => void;
  applyTarget: (target: string | null) => void;
}

export function useWorkforceOpenKeys(): WorkforceOpenKeys {
  const [openKeys, setOpenKeys] = useState<ReadonlySet<string>>(() => new Set());
  const lastTarget = useRef<string | null>(null);
  const setOpen = useCallback((key: string, open: boolean) => {
    setOpenKeys((prev) => {
      if (prev.has(key) === open) return prev;
      const next = new Set(prev);
      if (open) next.add(key);
      else next.delete(key);
      return next;
    });
  }, []);
  const applyTarget = useCallback((target: string | null) => {
    if (target === lastTarget.current) return;
    lastTarget.current = target;
    if (target === null) return;
    setOpenKeys((prev) => (prev.has(target) ? prev : new Set(prev).add(target)));
  }, []);
  return { openKeys, setOpen, applyTarget };
}
