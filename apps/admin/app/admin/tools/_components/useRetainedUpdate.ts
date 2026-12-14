import type { UpdateAvailable } from "@collhive/types";
import { useEffect, useState } from "react";

/**
 * The update on offer, kept after the record stops reporting it. Applying an update makes the
 * record's `update_available` null, but the note that applied it still has to show what happened
 * (the draft it created, the settings not applied yet) until the admin leaves the page.
 */
export function useRetainedUpdate(current: UpdateAvailable | null | undefined) {
  const [kept, setKept] = useState<UpdateAvailable | null>(null);
  useEffect(() => {
    if (current) setKept(current);
  }, [current]);
  return current ?? kept;
}
