"use client";

import { Suspense } from "react";
import { GroupsPageInner } from "./GroupsPageInner";

export default function GroupsPage() {
  return (
    <Suspense fallback={null}>
      <GroupsPageInner />
    </Suspense>
  );
}
