/**
 * Tests for GalleryPage — the SERVER-side gate: calls `next/navigation`'s `notFound()` and
 * renders nothing when the backend reports `dev_auth_enabled: false` or
 * the request fails; renders `GalleryClient` (which owns the actual
 * primitives) when it reports `true`. This is what makes the route's
 * HTTP status real — see this file's own header comment for why the
 * PRE-fix client-only version could not. Mirrors
 * `apps/admin/app/admin/[...catchAll]/page.test.tsx`'s own
 * `vi.mock("next/navigation")` pattern, called directly as a plain async
 * function (a Server Component IS one) rather than through `render()`.
 */
import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const notFoundMock = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({
  notFound: notFoundMock,
}));

vi.mock("./GalleryClient", () => ({
  GalleryClient: () => <div data-testid="gallery-client-stub">gallery client</div>,
}));

import GalleryPage from "./page";

function mockTenantConfig(devAuthEnabled: boolean) {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ dev_auth_enabled: devAuthEnabled }),
    })
  );
}

describe("GalleryPage (app/admin/gallery/page.tsx) — server-side gate", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    notFoundMock.mockClear();
  });

  it("renders GalleryClient when the backend reports dev_auth_enabled: true", async () => {
    mockTenantConfig(true);
    render(await GalleryPage());
    expect(screen.getByTestId("gallery-client-stub")).toBeInTheDocument();
    expect(notFoundMock).not.toHaveBeenCalled();
  });

  it("calls notFound() and renders nothing when dev_auth_enabled is false", async () => {
    mockTenantConfig(false);
    const { container } = render(await GalleryPage());
    expect(notFoundMock).toHaveBeenCalledTimes(1);
    expect(container).toBeEmptyDOMElement();
  });

  it("calls notFound() when the backend request fails", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("network down")));
    const { container } = render(await GalleryPage());
    expect(notFoundMock).toHaveBeenCalledTimes(1);
    expect(container).toBeEmptyDOMElement();
  });

  it("calls notFound() when the backend responds non-OK", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: false }));
    const { container } = render(await GalleryPage());
    expect(notFoundMock).toHaveBeenCalledTimes(1);
    expect(container).toBeEmptyDOMElement();
  });

  it("reads BACKEND_URL (falling back to http://localhost:8000, matching next.config.ts's own rewrites())", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ dev_auth_enabled: true }),
    });
    vi.stubGlobal("fetch", fetchMock);
    const original = process.env.BACKEND_URL;
    process.env.BACKEND_URL = "http://backend.internal:9000";
    try {
      await GalleryPage();
    } finally {
      process.env.BACKEND_URL = original;
    }
    expect(fetchMock).toHaveBeenCalledWith(
      "http://backend.internal:9000/api/tenant/config",
      expect.objectContaining({ cache: "no-store" })
    );
  });
});
