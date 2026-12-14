/**
 * Sociable test for the admin section's not-found boundary content.
 *
 * This only proves the component itself renders correctly (copy + a working
 * link back to /admin) -- it does NOT prove Next.js actually routes an
 * unmatched /admin/* URL here. That routing guarantee is a separate concern,
 * covered by app/admin/[...catchAll]/page.test.tsx: an unmatched URL only
 * reaches this boundary because that catch-all route calls `notFound()` for
 * every otherwise-unmatched /admin/* path (true of a built
 * app -- see that test file's header). A segment-level not-found.tsx does NOT by itself catch an
 * unmatched URL.
 */

import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import AdminNotFound from "./not-found";

describe("AdminNotFound", () => {
  it("renders an explanation and a link back to /admin", () => {
    render(<AdminNotFound />);

    expect(screen.getByText(/page not found/i)).toBeInTheDocument();

    const backLink = screen.getByRole("link", { name: /back to overview/i });
    expect(backLink).toBeInTheDocument();
    expect(backLink).toHaveAttribute("href", "/admin");
  });
});
