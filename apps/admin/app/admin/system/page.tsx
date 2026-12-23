"use client";

import { Suspense } from "react";
import { SystemPageInner } from "./SystemPageInner";

/** System. `useSearchParams` (the tab in the address) needs a Suspense boundary above it. */
export default function SystemPage() {
  return (
    <Suspense fallback={null}>
      <SystemPageInner />
    </Suspense>
  );
}
