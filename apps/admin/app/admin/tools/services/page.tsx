"use client";

import { Suspense } from "react";
import { ServicesPageInner } from "./ServicesPageInner";

export default function ServicesPage() {
  return (
    <Suspense fallback={null}>
      <ServicesPageInner />
    </Suspense>
  );
}
