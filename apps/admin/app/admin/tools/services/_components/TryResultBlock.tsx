"use client";

/** One titled section of a Try it result (Input, Output, Logs, ...). */
export function TryResultBlock({
  title,
  testId,
  children,
}: {
  title: string;
  testId: string;
  children: React.ReactNode;
}) {
  return (
    <section aria-label={title} data-testid={testId} className="flex flex-col gap-1">
      <h3 className="text-xs font-semibold" style={{ color: "var(--color-text-secondary)" }}>
        {title}
      </h3>
      {children}
    </section>
  );
}
