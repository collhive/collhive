"use client";

import { Suspense } from "react";
import { PersonasPageInner } from "./PersonasPageInner";

export default function PersonasPage() {
  return (
    <Suspense fallback={null}>
      <PersonasPageInner />
    </Suspense>
  );
}
