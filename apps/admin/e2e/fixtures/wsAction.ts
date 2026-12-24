import type { AgentAction } from "@collhive/types";
import type { Page } from "@playwright/test";

/**
 * Lets a test simulate the backend pushing an `action` frame down the
 * admin-agent WebSocket (`/ws/admin/agent`) WITHOUT a real assistant turn —
 * the harness has no LLM ("Admin MCP Assistant is out of
 * scope"). Per the earlier decision, driving this via `page.evaluate`
 * against the real client socket is acceptable; a fake WS server is not
 * needed.
 *
 * How it works: an `addInitScript` wraps `window.WebSocket` so that the
 * (real) socket the app opens to `/ws/admin/agent` is captured on
 * `window.__e2eAdminAgentSocket` the moment it's constructed. The socket
 * itself connects for real (dev-bypass auth succeeds, `onopen` fires) — we
 * just ALSO dispatch a synthetic `message` event on it, which invokes the
 * real client code's `ws.onmessage` handler exactly as a genuine server
 * frame would. No prompt is ever sent, so the real backend never has
 * anything to push on its own; the injected frame is the only thing the
 * client sees.
 */
export async function installAdminAgentSocketCapture(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const w = window as unknown as { __e2eAdminAgentSocket?: WebSocket };
    const OriginalWebSocket = window.WebSocket;
    class CapturingWebSocket extends OriginalWebSocket {
      constructor(url: string | URL, protocols?: string | string[]) {
        super(url, protocols);
        if (String(url).includes("/ws/admin/agent")) {
          w.__e2eAdminAgentSocket = this;
        }
      }
    }
    // Cast rather than `@ts-expect-error`: whether reassigning `window.WebSocket`
    // needs a suppression is TS-lib-version-dependent, so a cast that's always
    // valid is more portable than a directive that can flip between "needed"
    // and "unused" (and fail the build either way) across TS/lib versions.
    (window as unknown as { WebSocket: typeof WebSocket }).WebSocket = CapturingWebSocket;
  });
}

/**
 * Waits for the admin-agent socket to be open, then dispatches a `message`
 * event carrying `frame` — the same shape `backend/api/admin/agent_ws.py`
 * sends (`{"type": "action", **action.model_dump()}`, see that file's
 * module docstring for the wire protocol).
 *
 * `frame` is typed against the generated `AgentAction` union (codegen from
 * `backend/admin_agent/actions.py`) rather than a bare `Record<string,
 * unknown>` — so a future action field rename/addition on the Python side
 * that codegen picks up becomes a TypeScript compile error here instead of
 * silently letting the spec construct a frame the real client can no longer
 * parse (meaningful once the tsc gate runs the
 * specs through the compiler).
 */
export async function injectAdminAgentAction(
  page: Page,
  frame: { type: "action" } & AgentAction
): Promise<void> {
  await page.waitForFunction(
    () => {
      const w = window as unknown as { __e2eAdminAgentSocket?: WebSocket };
      return w.__e2eAdminAgentSocket?.readyState === WebSocket.OPEN;
    },
    undefined,
    { timeout: 60_000 }
  );
  await page.evaluate((data) => {
    const w = window as unknown as { __e2eAdminAgentSocket?: WebSocket };
    const socket = w.__e2eAdminAgentSocket;
    if (!socket) throw new Error("admin agent socket was never captured");
    socket.dispatchEvent(new MessageEvent("message", { data: JSON.stringify(data) }));
  }, frame);
}
