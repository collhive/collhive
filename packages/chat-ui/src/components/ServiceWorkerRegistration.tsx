"use client";

import { serviceWorkerUrl, shouldRegisterServiceWorker } from "@collhive/brand/pwa";
import { useEffect, useState } from "react";

interface Props {
  /** The build this page came from; the worker's script URL and cache name carry it. */
  buildId: string;
  /** Path prefixes of sign-in pages, where the worker is not registered (it is, once signed in). */
  skipPathPrefixes?: readonly string[];
}

/**
 * Registers the app's service worker, once, from the root layout. It does so only in a
 * production build and only on https or localhost (see `shouldRegisterServiceWorker`).
 *
 * When a worker takes control, its script URL's `?v=` says which release it is. A page built for
 * that same release is current (the first load after a release: the old worker controlled it,
 * the new one claims it) and shows nothing. Only a page built for another release is stale (its
 * next lazy chunk may no longer exist): it shows a quiet "Updated. Reload" note. It never
 * reloads by itself, so unsaved edits and a running turn are safe; the employee clicks the
 * note, or the next navigation loads the new build anyway.
 */
export default function ServiceWorkerRegistration({ buildId, skipPathPrefixes }: Props) {
  const [updated, setUpdated] = useState(false);

  useEffect(() => {
    if (
      !shouldRegisterServiceWorker({
        production: process.env.NODE_ENV === "production",
        protocol: window.location.protocol,
        hostname: window.location.hostname,
        pathname: window.location.pathname,
        skipPathPrefixes,
      }) ||
      !("serviceWorker" in navigator)
    ) {
      return;
    }
    const container = navigator.serviceWorker;

    function onControllerChange() {
      const script = container.controller?.scriptURL;
      if (!script) return;
      let released: string | null = null;
      try {
        released = new URL(script).searchParams.get("v");
      } catch {
        return;
      }
      if (released !== null && released !== buildId) setUpdated(true);
    }

    container.addEventListener("controllerchange", onControllerChange);
    // After the page has loaded and gone idle, so installing the worker (and its claim of this
    // page) never competes with the first paint and hydration; a form filled in that window
    // would otherwise be reset by hydration.
    let cancelled = false;
    function register() {
      if (cancelled) return;
      container.register(serviceWorkerUrl(buildId), { scope: "/" }).catch(() => {
        // Installing is a convenience; the app works the same without the worker.
      });
    }
    function whenIdle() {
      if (typeof window.requestIdleCallback === "function") {
        window.requestIdleCallback(register, { timeout: 5000 });
      } else {
        window.setTimeout(register, 1000);
      }
    }
    if (document.readyState === "complete") whenIdle();
    else window.addEventListener("load", whenIdle, { once: true });
    return () => {
      cancelled = true;
      window.removeEventListener("load", whenIdle);
      container.removeEventListener("controllerchange", onControllerChange);
    };
  }, [buildId, skipPathPrefixes]);

  if (!updated) return null;
  return (
    <div
      role="status"
      style={{
        position: "fixed",
        left: "50%",
        transform: "translateX(-50%)",
        bottom: "calc(12px + env(safe-area-inset-bottom))",
        zIndex: 60,
        display: "flex",
        alignItems: "center",
        gap: 12,
        padding: "8px 12px",
        fontSize: 13,
        color: "var(--color-text-primary)",
        background: "var(--color-surface-elevated)",
        border: "1px solid var(--color-border-dark)",
      }}
    >
      <span>Updated.</span>
      <button
        type="button"
        onClick={() => window.location.reload()}
        style={{
          minHeight: 32,
          padding: "0 12px",
          font: "inherit",
          fontWeight: 600,
          color: "var(--color-on-accent)",
          background: "var(--color-warm-authority)",
          border: "1px solid transparent",
          borderRadius: 0,
          cursor: "pointer",
        }}
      >
        Reload
      </button>
    </div>
  );
}
