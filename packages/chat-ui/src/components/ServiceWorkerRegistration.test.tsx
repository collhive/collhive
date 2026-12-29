/**
 * The registration component: it registers the worker only in a production build and only
 * on https or localhost, and a new release's worker never reloads a page someone is looking
 * at. Only the browser's `navigator.serviceWorker` is faked.
 */
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ServiceWorkerRegistration from "./ServiceWorkerRegistration";

class FakeContainer extends EventTarget {
  controller: { scriptURL: string } | null = null;
  register = vi.fn(async (_url: string, _options?: unknown) => ({}));
}

let container: FakeContainer;
const reload = vi.fn();
let idleCallbacks: Array<() => void> = [];
const goIdle = () =>
  act(() => {
    for (const cb of idleCallbacks.splice(0)) cb();
  });

function stubLocation(protocol: string, hostname: string) {
  vi.stubGlobal("location", { protocol, hostname, reload });
}

beforeEach(() => {
  container = new FakeContainer();
  Object.defineProperty(navigator, "serviceWorker", { value: container, configurable: true });
  reload.mockReset();
  vi.stubEnv("NODE_ENV", "production");
  idleCallbacks = [];
  vi.stubGlobal("requestIdleCallback", (cb: () => void) => {
    idleCallbacks.push(cb);
    return idleCallbacks.length;
  });
  stubLocation("https:", "chat.example.com");
});

afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  Reflect.deleteProperty(navigator, "serviceWorker");
});

describe("registration", () => {
  it("waits until the page has loaded and is idle, so it never competes with hydration", () => {
    Object.defineProperty(document, "readyState", { value: "loading", configurable: true });
    try {
      render(<ServiceWorkerRegistration buildId="b1" />);
      expect(idleCallbacks).toHaveLength(0);
      expect(container.register).not.toHaveBeenCalled();
      act(() => {
        window.dispatchEvent(new Event("load"));
      });
      expect(container.register).not.toHaveBeenCalled();
      goIdle();
      expect(container.register).toHaveBeenCalledTimes(1);
    } finally {
      Reflect.deleteProperty(document, "readyState");
    }
  });

  it("registers /sw.js with the build id, scoped to /", () => {
    render(<ServiceWorkerRegistration buildId="b1" />);
    goIdle();
    expect(container.register).toHaveBeenCalledWith("/sw.js?v=b1", { scope: "/" });
  });

  it("does nothing in a development build", () => {
    vi.stubEnv("NODE_ENV", "development");
    render(<ServiceWorkerRegistration buildId="b1" />);
    goIdle();
    expect(container.register).not.toHaveBeenCalled();
  });

  it("does nothing on http other than localhost", () => {
    stubLocation("http:", "chat.example.com");
    render(<ServiceWorkerRegistration buildId="b1" />);
    goIdle();
    expect(container.register).not.toHaveBeenCalled();
  });

  it("registers on http://localhost", () => {
    stubLocation("http:", "localhost");
    render(<ServiceWorkerRegistration buildId="b1" />);
    goIdle();
    expect(container.register).toHaveBeenCalledTimes(1);
  });

  it("does not register on a sign-in page, so the form is never competing with the worker", () => {
    vi.stubGlobal("location", {
      protocol: "https:",
      hostname: "chat.example.com",
      pathname: "/login",
      reload,
    });
    render(<ServiceWorkerRegistration buildId="b1" skipPathPrefixes={["/login", "/setup"]} />);
    goIdle();
    expect(container.register).not.toHaveBeenCalled();
  });

  it("registers on the page after sign-in", () => {
    vi.stubGlobal("location", {
      protocol: "https:",
      hostname: "chat.example.com",
      pathname: "/",
      reload,
    });
    render(<ServiceWorkerRegistration buildId="b1" skipPathPrefixes={["/login", "/setup"]} />);
    goIdle();
    expect(container.register).toHaveBeenCalledTimes(1);
  });

  it("does nothing in a browser without service workers", () => {
    Reflect.deleteProperty(navigator, "serviceWorker");
    expect(() => render(<ServiceWorkerRegistration buildId="b1" />)).not.toThrow();
  });

  it("survives a failed registration", async () => {
    container.register.mockRejectedValueOnce(new Error("blocked"));
    render(<ServiceWorkerRegistration buildId="b1" />);
    goIdle();
    await act(async () => {});
    expect(screen.queryByRole("status")).toBeNull();
  });
});

describe("a worker takes control", () => {
  function takeControl(version: string | null) {
    container.controller = {
      scriptURL:
        version === null
          ? "https://chat.example.com/sw.js"
          : `https://chat.example.com/sw.js?v=${version}`,
    };
    act(() => {
      container.dispatchEvent(new Event("controllerchange"));
    });
  }

  it("the first load after a release is current: the new worker claims a page built for it, and nothing shows", () => {
    container.controller = { scriptURL: "https://chat.example.com/sw.js?v=old" };
    render(<ServiceWorkerRegistration buildId="b2" />);
    takeControl("b2");
    expect(screen.queryByRole("status")).toBeNull();
    expect(reload).not.toHaveBeenCalled();
  });

  it("a stale page shows the quiet note and reloads only when it is clicked", () => {
    render(<ServiceWorkerRegistration buildId="b1" />);
    takeControl("b2");
    expect(screen.getByRole("status").textContent).toContain("Updated");
    expect(reload).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("never reloads when the tab is hidden", () => {
    render(<ServiceWorkerRegistration buildId="b1" />);
    takeControl("b2");
    Object.defineProperty(document, "visibilityState", { value: "hidden", configurable: true });
    try {
      act(() => {
        document.dispatchEvent(new Event("visibilitychange"));
      });
      takeControl("b3");
    } finally {
      Object.defineProperty(document, "visibilityState", { value: "visible", configurable: true });
    }
    expect(reload).not.toHaveBeenCalled();
  });

  it("a second controller change in the same page life is judged on its own", () => {
    render(<ServiceWorkerRegistration buildId="b1" />);
    takeControl("b1");
    expect(screen.queryByRole("status")).toBeNull();
    takeControl("b2");
    expect(screen.getByRole("status")).toBeTruthy();
  });

  it("ignores a change with no controller or a script URL with no version", () => {
    render(<ServiceWorkerRegistration buildId="b1" />);
    container.controller = null;
    act(() => {
      container.dispatchEvent(new Event("controllerchange"));
    });
    takeControl(null);
    expect(screen.queryByRole("status")).toBeNull();
  });
});
