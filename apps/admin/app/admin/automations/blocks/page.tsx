"use client";

import { Suspense } from "react";
import { AutomationsPageInner } from "./AutomationsPageInner";

export default function AutomationsPage() {
  return (
    <Suspense fallback={null}>
      <AutomationsPageInner />
    </Suspense>
  );
}
