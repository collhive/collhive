"use client";

import { Suspense } from "react";
import { SandboxesPageInner } from "./SandboxesPageInner";

export default function SandboxesPage() {
  return (
    <Suspense fallback={null}>
      <SandboxesPageInner />
    </Suspense>
  );
}
