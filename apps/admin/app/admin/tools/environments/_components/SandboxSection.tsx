"use client";

import { Card } from "@/app/admin/_components/Card";

/** One titled block of the sandbox View page: a `Card` with an uppercase title and an optional muted note. */
export function SandboxSection({
  title,
  note,
  testId,
  children,
}: {
  title: string;
  note?: React.ReactNode;
  testId: string;
  children: React.ReactNode;
}) {
  return (
    <section data-testid={testId} aria-label={title}>
      <Card header={{ title }}>
        {note && (
          <p className="mb-3 text-xs" style={{ color: "var(--color-text-muted)" }}>
            {note}
          </p>
        )}
        {children}
      </Card>
    </section>
  );
}
