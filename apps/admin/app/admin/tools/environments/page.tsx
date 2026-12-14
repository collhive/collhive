"use client";

import { Suspense } from "react";
import { EnvironmentsPageInner } from "./EnvironmentsPageInner";

export default function EnvironmentsPage() {
  return (
    <Suspense fallback={null}>
      <EnvironmentsPageInner />
    </Suspense>
  );
}
