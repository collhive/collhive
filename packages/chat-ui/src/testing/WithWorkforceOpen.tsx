import type { ReactNode } from "react";
import { useWorkforceOpenKeys, type WorkforceOpenKeys } from "../hooks/useWorkforceOpenKeys";

/** Stands in for `ChatScreen`, which owns the open Workforce cards: the state
 * survives a re-render of the tree below it. */
export default function WithWorkforceOpen({
  children,
}: {
  children: (open: WorkforceOpenKeys) => ReactNode;
}) {
  return <>{children(useWorkforceOpenKeys())}</>;
}
