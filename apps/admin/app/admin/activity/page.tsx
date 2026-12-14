"use client";

import { Suspense } from "react";
import { ActivityPageInner } from "./ActivityPageInner";

export default function ActivityPage() {
  return (
    <Suspense fallback={null}>
      <ActivityPageInner />
    </Suspense>
  );
}
