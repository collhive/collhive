/**
 * Sociable test for the /admin catch-all route.
 *
 * This is the piece that actually makes app/admin/not-found.tsx reachable:
 * a segment-level not-found.tsx only renders when `notFound()` is thrown
 * from WITHIN that segment's render tree — an unmatched URL with no
 * matching page anywhere does not, by itself, enter the /admin tree at all
 * (without the catch-all, curling an unmatched /admin/* URL against a
 * built app returned Next's built-in root 404, with none of
 * app/admin/layout.tsx's markers in the SSR HTML). This catch-all IS a
 * real match for any otherwise-unmatched /admin/* URL, so calling
 * `notFound()` here is what routes the request into the /admin segment
 * tree and hands it to app/admin/not-found.tsx.
 *
 * This test would fail if a future edit made this component render content
 * directly instead of calling notFound() (Next would then serve that
 * content for every unmatched /admin/* URL instead of the not-found
 * boundary), or if the file were removed (import error).
 */

import { render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

const notFoundMock = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({
  notFound: notFoundMock,
}));

import AdminCatchAll from "./page";

describe("AdminCatchAll (app/admin/[...catchAll]/page.tsx)", () => {
  it("calls next/navigation's notFound() so Next routes to app/admin/not-found.tsx", () => {
    render(<AdminCatchAll />);
    expect(notFoundMock).toHaveBeenCalledTimes(1);
  });
});
