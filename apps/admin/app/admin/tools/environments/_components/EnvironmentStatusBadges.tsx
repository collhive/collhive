"use client";

import { Pill } from "@/app/admin/_components/Pill";
import { type ImageStatus, imageBadge, type TestStatus, testBadge } from "@/lib/environmentJobs";

/**
 * An environment's image badge and test badge, each
 * carrying its status as text, never colour alone. With `explain`, a
 * status that needs a reason (no image, a failed build, anything out of
 * date) says it in a line underneath; without it (the list page) the
 * reason is the badge's tooltip.
 */
export function EnvironmentStatusBadges({
  imageStatus,
  testStatus,
  explain = false,
}: {
  imageStatus: ImageStatus;
  testStatus: TestStatus;
  explain?: boolean;
}) {
  // An unknown value (a newer server) shows raw in a muted pill.
  const image = imageBadge(imageStatus);
  const test = testBadge(testStatus);
  const explanations = explain
    ? [image.explanation, test.explanation].filter((e): e is string => Boolean(e))
    : [];
  return (
    <span className="inline-flex flex-col gap-1">
      <span className="inline-flex flex-wrap items-center gap-1">
        <span
          data-testid="environment-image-badge"
          data-status={imageStatus}
          title={image.explanation}
        >
          <Pill variant={image.variant}>{image.label}</Pill>
        </span>
        <span
          data-testid="environment-test-badge"
          data-status={testStatus}
          title={test.explanation}
        >
          <Pill variant={test.variant}>{test.label}</Pill>
        </span>
      </span>
      {explanations.map((text) => (
        <span key={text} className="text-xs" style={{ color: "var(--color-text-muted)" }}>
          {text}
        </span>
      ))}
    </span>
  );
}
