/**
 * The image and test badges: every status renders as
 * text (never colour alone), and a status that needs a reason says it,
 * under the badge with `explain` and as its tooltip without.
 * No seams: a pure presentational component.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { ImageStatus, TestStatus } from "@/lib/environmentJobs";
import { EnvironmentStatusBadges } from "./EnvironmentStatusBadges";

const IMAGE: [ImageStatus, string, string | null][] = [
  ["none", "No image", "No image has been built for this definition yet."],
  ["building", "Image building", null],
  ["ready", "Image ready", null],
  ["failed", "Build failed", "The last build of this definition failed."],
  [
    "stale",
    "Image out of date",
    "The base image or packages changed since the last successful build.",
  ],
];

const TEST: [TestStatus, string, string | null][] = [
  ["untested", "Untested", "No test has finished yet."],
  ["passed", "Tests passed", null],
  ["failed", "Tests failed", "The last test found a problem."],
  ["stale", "Test out of date", "The definition changed since the last test."],
];

describe("EnvironmentStatusBadges", () => {
  it.each(IMAGE)("image %s reads %s, with its reason", (status, label, reason) => {
    render(<EnvironmentStatusBadges imageStatus={status} testStatus="passed" explain />);
    const badge = screen.getByTestId("environment-image-badge");
    expect(badge).toHaveTextContent(label);
    expect(badge).toHaveAttribute("data-status", status);
    if (reason) {
      expect(screen.getByText(reason)).toBeInTheDocument();
      expect(badge).toHaveAttribute("title", reason);
    } else {
      expect(badge).not.toHaveAttribute("title");
    }
  });

  it.each(TEST)("test %s reads %s, with its reason", (status, label, reason) => {
    render(<EnvironmentStatusBadges imageStatus="ready" testStatus={status} explain />);
    const badge = screen.getByTestId("environment-test-badge");
    expect(badge).toHaveTextContent(label);
    expect(badge).toHaveAttribute("data-status", status);
    if (reason) {
      expect(screen.getByText(reason)).toBeInTheDocument();
      expect(badge).toHaveAttribute("title", reason);
    } else {
      expect(badge).not.toHaveAttribute("title");
    }
  });

  it("keeps the reason in the tooltip only without explain (the list page)", () => {
    render(<EnvironmentStatusBadges imageStatus="stale" testStatus="stale" />);
    expect(screen.queryByText("The definition changed since the last test.")).toBeNull();
    expect(screen.getByTestId("environment-test-badge")).toHaveAttribute(
      "title",
      "The definition changed since the last test."
    );
  });

  it("shows a status it does not know as its raw value in a muted pill", () => {
    render(
      <EnvironmentStatusBadges
        imageStatus={"pruned" as ImageStatus}
        testStatus={"flaky" as TestStatus}
        explain
      />
    );
    expect(screen.getByTestId("environment-image-badge")).toHaveTextContent("pruned");
    expect(screen.getByTestId("environment-test-badge")).toHaveTextContent("flaky");
    expect(screen.getByTestId("environment-image-badge")).not.toHaveAttribute("title");
  });
});
