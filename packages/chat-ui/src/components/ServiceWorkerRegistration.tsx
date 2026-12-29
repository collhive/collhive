"use client";

import { serviceWorkerUrl, shouldRegisterServiceWorker } from "@collhive/brand/pwa";
import { useEffect, useState } from "react";

interface Props {
  /** The build this page came from; the worker's script URL and cache name carry it. */
  buildId: string;
}

/**
 * Registers the app's service worker, once, from the root layout. It does so only in a
 * production build and only on https or localhost (see `shouldRegisterServiceWorker`).
 *
 * When a new release's worker takes over, the page it is showing was built for the old
 * release, and its next lazy chunk may no longer exist. The page then reloads once, but
 * never while someone is looking at it (a turn may be running): it reloads when the tab is
 * hidden, and until then shows a quiet "Updated" note with a Reload button. A first
 * install, which also claims the page, is not an update and never reloads.
 */
export default function ServiceWorkerRegistration({ buildId }: Props) {
  const [updated, setUpdated] = useState(false);

  useEffect(() => {
    if (
      !shouldRegisterServiceWorker({
        production: process.env.NODE_ENV === "production",
        protocol: window.location.protocol,
        hostname: window.location.hostname,
      }) ||
      !("serviceWorker" in navigator)
    ) {
      return;
    }
    const container = navigator.serviceWorker;
    const hadController = container.controller !== null;
    let waitingForHidden = false;
    let reloaded = false;

    function reloadOnce() {
      if (reloaded) return;
      reloaded = true;
      window.location.reload();
    }
    function onControllerChange() {
      if (!hadController) return;
      if (document.visibilityState === "hidden") {
        reloadOnce();
        return;
      }
      waitingForHidden = true;
      setUpdated(true);
    }
    function onVisibilityChange() {
      if (waitingForHidden && document.visibilityState === "hidden") reloadOnce();
    }

    container.addEventListener("controllerchange", onControllerChange);
    document.addEventListener("visibilitychange", onVisibilityChange);
    container.register(serviceWorkerUrl(buildId), { scope: "/" }).catch(() => {
      // Installing is a convenience; the app works the same without the worker.
    });
    return () => {
      container.removeEventListener("controllerchange", onControllerChange);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [buildId]);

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
