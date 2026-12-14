/**
 * Tests for GalleryClient — the primitives gallery's CLIENT-side gate
 * (the SERVER-side gate,
 * which is what actually produces a real HTTP 404 status, is tested
 * separately in `page.test.tsx`). Renders the primitives gallery when
 * `GET /api/tenant/config` reports `dev_auth_enabled: true`, and calls
 * `next/navigation`'s `notFound()` (never rendering the gallery) when it
 * reports `false` or the request fails. Mirrors
 * `apps/admin/app/admin/[...catchAll]/page.test.tsx`'s own
 * `vi.mock("next/navigation")` pattern.
 */
import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const notFoundMock = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({
  notFound: notFoundMock,
}));

import { GalleryClient } from "./GalleryClient";

function mockTenantConfig(devAuthEnabled: boolean) {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ dev_auth_enabled: devAuthEnabled }),
    })
  );
}

describe("GalleryClient (app/admin/gallery/GalleryClient.tsx)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    notFoundMock.mockClear();
  });

  it("renders the primitives gallery when dev_auth_enabled is true", async () => {
    mockTenantConfig(true);
    render(<GalleryClient />);
    expect(await screen.findByText("Primitives Gallery")).toBeInTheDocument();
    expect(notFoundMock).not.toHaveBeenCalled();
  });

  it("calls notFound() and never renders the gallery when dev_auth_enabled is false", async () => {
    mockTenantConfig(false);
    render(<GalleryClient />);
    await waitFor(() => expect(notFoundMock).toHaveBeenCalledTimes(1));
    expect(screen.queryByText("Primitives Gallery")).not.toBeInTheDocument();
  });

  it("calls notFound() when the tenant-config request fails", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("network down")));
    render(<GalleryClient />);
    await waitFor(() => expect(notFoundMock).toHaveBeenCalledTimes(1));
    expect(screen.queryByText("Primitives Gallery")).not.toBeInTheDocument();
  });

  it("renders neither the gallery nor calls notFound while the check is in flight", () => {
    // A fetch that never resolves during this test — the "loading" state.
    vi.stubGlobal("fetch", vi.fn().mockReturnValue(new Promise(() => {})));
    render(<GalleryClient />);
    expect(screen.queryByText("Primitives Gallery")).not.toBeInTheDocument();
    expect(notFoundMock).not.toHaveBeenCalled();
  });
});
