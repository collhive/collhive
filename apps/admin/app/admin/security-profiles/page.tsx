"use client";

import { Suspense } from "react";
import { SecurityProfilesPageInner } from "./SecurityProfilesPageInner";

export default function SecurityProfilesPage() {
  return (
    <Suspense fallback={null}>
      <SecurityProfilesPageInner />
    </Suspense>
  );
}
