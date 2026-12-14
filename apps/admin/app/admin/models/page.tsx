"use client";

import { Suspense } from "react";
import { ModelsPageInner } from "./ModelsPageInner";

export default function ModelsPage() {
  return (
    <Suspense fallback={null}>
      <ModelsPageInner />
    </Suspense>
  );
}
