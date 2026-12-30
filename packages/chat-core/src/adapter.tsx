import { createContext, type ReactNode, useContext } from "react";
import type { PushDevice } from "./pushDevice";

/** Mirrors Transport from @collhive/api-client — duplicated to avoid a build dependency on the dist. */
export interface Transport {
  fetch: (url: string, init?: RequestInit) => Promise<Response>;
}

export interface DeclinedConsents {
  [serverId: string]: { declined_at: string; server_name: string };
}

/**
 * Parameters sent by the backend in a local_dispatch_request frame.
 * The server is identified by `server_id`; `server_display_name`
 * is only the label shown in the consent prompt and messages, never a key.
 */
export interface LocalDispatchRequest {
  server_id: string;
  server_display_name: string;
  tool: string;
  arguments: Record<string, unknown>;
  /** Executable to spawn (e.g. npx, python). */
  command: string;
  /** Argument vector passed to command. */
  args: string[];
  /** Extra env vars for the spawned process. */
  env?: Record<string, string>;
}

/** Reply from the adapter's onLocalDispatch hook. */
export interface LocalDispatchReply {
  ok: boolean;
  result?: unknown;
  error?: { code: string; message: string };
}

/** A persisted grant for a local MCP server, keyed by the server's id. */
export interface GrantedLocalConsent {
  serverId: string;
  /** The server's display name when the grant was made (a label only). */
  displayName: string;
  grantedAt: string;
}

export interface PlatformAdapter {
  // Core — required by every platform
  getAuthToken(): Promise<string | null>;
  onAuthChange(cb: (token: string | null) => void): () => void;
  /**
   * Opens the MCP OAuth consent for *authorizeUrl* and resolves when it ends.
   * `success` with the one-time `claimHandle` the callback handed
   * this platform's consent window (`readOAuthCallbackMessage` /
   * `claimHandleFromUrl` from @collhive/api-client); the engine then claims it
   * (`finishOAuthConsent`). Without a handle nothing is stored.
   */
  openOAuthPopup(
    authorizeUrl: string
  ): Promise<{ closed: true; success: boolean; claimHandle?: string | null }>;
  getDeclinedConsents(): Promise<DeclinedConsents>;
  setDeclinedConsent(serverId: string, serverName: string): Promise<void>;
  clearDeclinedConsent(serverId: string): Promise<void>;
  getWorkspaceUrl(): string;
  // Optional — platform-specific capabilities
  getAppVersion?(): Promise<string | null>;
  getTransport?(): Transport | undefined;
  forceUpdate?(): void;
  setSupportEmail?(email: string): void;
  /** Return the CSRF token for WebSocket auth (web cookie path). Read from collhive_csrf cookie. */
  getCsrfToken?(): string | null;
  /**
   * Open a native file-open dialog and return the selected absolute path string,
   * or null if the user cancels. Only implemented by the Electron adapter; absent
   * on web/mobile. Use presence to gate the "Insert local file path" button.
   */
  pickLocalFile?(): Promise<string | null>;
  /**
   * Handle a local_dispatch_request frame from the backend.
   * Only implemented by the Electron adapter; absent on web/mobile.
   * The WS layer calls this and sends back a local_dispatch_result frame.
   */
  onLocalDispatch?(req: LocalDispatchRequest): Promise<LocalDispatchReply>;
  /**
   * Return all persistently-granted local MCP server consents.
   * Only implemented by the Electron adapter; absent on web/mobile.
   */
  getGrantedLocalConsents?(): Promise<GrantedLocalConsent[]>;
  /**
   * Revoke a previously granted local MCP server consent.
   * Removes both the persistent grant and any in-memory session entry so the
   * next dispatch re-prompts the user.
   * Only implemented by the Electron adapter; absent on web/mobile.
   */
  revokeLocalConsent?(serverId: string): Promise<void>;
  /**
   * The localStorage key this platform keeps its System / Dark / Light theme
   * choice under (`@collhive/brand/theme`'s `createThemeStore`).
   * Presence gates the settings menu's "Theme" group: implemented by the web
   * adapter (`collhive_web_theme`, whose root layout also renders the matching
   * bootstrap script); absent on Electron, which stays dark until it gets a theme switch.
   */
  getThemeStorageKey?(): string;
  /**
   * This device's Web Push subscription (`./pushDevice`). Presence gates the settings
   * menu's "Notifications" item: implemented by the web adapter; absent on Electron and mobile,
   * which have no Web Push.
   */
  push?: PushDevice;
  /**
   * Save downloaded bytes under a name (a file an execution
   * environment delivered). Absent on web and Electron, whose renderer saves
   * through the browser's own download (`saveBlobInBrowser`); the mobile
   * adapter writes a cache file and opens the share sheet.
   */
  saveFile?(blob: Blob, filename: string): Promise<void>;
  /**
   * Download a file STRAIGHT TO DISK from its URL with the given auth headers,
   * then offer it (mobile: `FileSystem.downloadAsync` + the share sheet), so
   * the bytes are never buffered in JS. When present it is used instead of
   * fetching a Blob and calling `saveFile`.
   */
  downloadFile?(request: {
    url: string;
    headers: Record<string, string>;
    filename: string;
  }): Promise<void>;
  /**
   * Call *cb* each time the app comes back to the foreground;
   * returns the unsubscribe. The engine re-reads a conversation whose turn
   * runs elsewhere then. Implemented by the mobile adapter (AppState);
   * absent on web and Electron, where the engine listens to the window's
   * `focus` itself.
   */
  onAppFocus?(cb: () => void): () => void;
  /**
   * The conversation the user was last in on this device, for
   * platforms with no local storage (mobile: the secure store). Absent on web
   * and Electron, where the chat engine keeps it in the local user settings.
   * `value` is a conversation id or the New chat marker; the stored value is
   * the one `userId` last wrote (null for another user's or none).
   */
  getLastConversationId?(userId: string): Promise<string | null>;
  /** Keep `value` as `userId`'s last conversation; null removes it. */
  setLastConversationId?(userId: string, value: string | null): Promise<void>;
}

const PlatformAdapterContext = createContext<PlatformAdapter | null>(null);

export function PlatformAdapterProvider({
  adapter,
  children,
}: {
  adapter: PlatformAdapter;
  children: ReactNode;
}) {
  return (
    <PlatformAdapterContext.Provider value={adapter}>{children}</PlatformAdapterContext.Provider>
  );
}

export function useAdapter(): PlatformAdapter {
  const ctx = useContext(PlatformAdapterContext);
  if (ctx === null) throw new Error("useAdapter() must be inside <PlatformAdapterProvider>");
  return ctx;
}
