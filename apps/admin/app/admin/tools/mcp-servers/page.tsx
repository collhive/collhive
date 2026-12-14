"use client";

import { Suspense } from "react";
import { McpServersPageInner } from "./McpServersPageInner";

export default function McpServersPage() {
  return (
    <Suspense fallback={null}>
      <McpServersPageInner />
    </Suspense>
  );
}
