"use client";

import { Suspense } from "react";
import { SkillsPageInner } from "./SkillsPageInner";

export default function SkillsPage() {
  return (
    <Suspense fallback={null}>
      <SkillsPageInner />
    </Suspense>
  );
}
