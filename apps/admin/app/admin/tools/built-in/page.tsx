"use client";

import { Suspense } from "react";
import { BuiltinToolsPageInner } from "./BuiltinToolsPageInner";

export default function BuiltinToolsPage() {
  return (
    <Suspense fallback={null}>
      <BuiltinToolsPageInner />
    </Suspense>
  );
}
