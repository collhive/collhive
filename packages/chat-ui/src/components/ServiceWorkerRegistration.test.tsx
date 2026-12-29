/**
 * The registration component: it registers the worker only in a production build and only
 * on https or localhost, and a new release's worker never reloads a page someone is looking
 * at. Only the browser's `navigator.serviceWorker` is faked.
 */
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ServiceWorkerRegistration from "./ServiceWorkerRegistration";

class FakeContainer extends EventTarget {
  controller: object | null = null;
  register = vi.fn(async (_url: string, _options?: unknown) => ({}));
}

let container: FakeContainer;
const reload = vi.fn();

function stubLocation(protocol: string, hostname: string) {
  vi.stubGlobal("location", { protocol, hostname, reload });
}

beforeEach(() => {
  container = new FakeContainer();
  Object.defineProperty(navigator, "serviceWorker", { value: container, configurable: true });
  reload.mockReset();
  vi.stubEnv("NODE_ENV", "production");
  stubLocation("https:", "chat.example.com");
});

afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  Reflect.deleteProperty(navigator, "serviceWorker");
});

describe("registration", () => {
  it("registers /sw.js with the build id, scoped to /", () => {
    render(<ServiceWorkerRegistration buildId="b1" />);
    expect(container.register).toHaveBeenCalledWith("/sw.js?v=b1", { scope: "/" });
  });

  it("does nothing in a development build", () => {
    vi.stubEnv("NODE_ENV", "development");
    render(<ServiceWorkerRegistration buildId="b1" />);
    expect(container.register).not.toHaveBeenCalled();
  });

  it("does nothing on http other than localhost", () => {
    stubLocation("http:", "chat.example.com");
    render(<ServiceWorkerRegistration buildId="b1" />);
    expect(container.register).not.toHaveBeenCalled();
  });

  it("registers on http://localhost", () => {
    stubLocation("http:", "localhost");
    render(<ServiceWorkerRegistration buildId="b1" />);
    expect(container.register).toHaveBeenCalledTimes(1);
  });

  it("does nothing in a browser without service workers", () => {
    Reflect.deleteProperty(navigator, "serviceWorker");
    expect(() => render(<ServiceWorkerRegistration buildId="b1" />)).not.toThrow();
  });

  it("survives a failed registration", async () => {
    container.register.mockRejectedValueOnce(new Error("blocked"));
    render(<ServiceWorkerRegistration buildId="b1" />);
    await act(async () => {});
    expect(screen.queryByRole("status")).toBeNull();
  });
});

describe("a new release takes over", () => {
  function setVisibility(state: "visible" | "hidden") {
    Object.defineProperty(document, "visibilityState", { value: state, configurable: true });
  }
  afterEach(() => setVisibility("visible"));

  it("the first install claiming the page is not an update: no reload, no note", () => {
    render(<ServiceWorkerRegistration buildId="b1" />);
    act(() => {
      container.dispatchEvent(new Event("controllerchange"));
    });
    expect(reload).not.toHaveBeenCalled();
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("while the page is visible, shows a quiet note instead of reloading", () => {
    container.controller = {};
    render(<ServiceWorkerRegistration buildId="b2" />);
    act(() => {
      container.dispatchEvent(new Event("controllerchange"));
    });
    expect(reload).not.toHaveBeenCalled();
    expect(screen.getByRole("status").textContent).toContain("Updated");
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("reloads once when the tab is hidden after the note", () => {
    container.controller = {};
    render(<ServiceWorkerRegistration buildId="b2" />);
    act(() => {
      container.dispatchEvent(new Event("controllerchange"));
    });
    setVisibility("hidden");
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("reloads at once when the update lands while the tab is hidden", () => {
    container.controller = {};
    setVisibility("hidden");
    render(<ServiceWorkerRegistration buildId="b2" />);
    act(() => {
      container.dispatchEvent(new Event("controllerchange"));
    });
    expect(reload).toHaveBeenCalledTimes(1);
  });
});
