"use client";

import { Suspense } from "react";
import { ServiceNewPageInner } from "./ServiceNewPageInner";

export default function ServiceNewPage() {
  return (
    <Suspense fallback={null}>
      <ServiceNewPageInner />
    </Suspense>
  );
}
