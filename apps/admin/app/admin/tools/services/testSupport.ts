/**
 * Shared fixtures and seams for the Services page tests.
 * Only seams are faked here: a URL-routing `fetch` and a small stand-in for
 * the App Router's URL; every component and hook under test stays real.
 */

import React from "react";
import type { Mock } from "vitest";
import { vi } from "vitest";
import { forceFetchDelay, loadedPageBudget, PAGE_LOAD_TIMEOUT_MS } from "@/test-support/pageLoad";

export { forceFetchDelay, loadedPageBudget, PAGE_LOAD_TIMEOUT_MS };

export const API = "http://localhost:8000";
export const SERVICE_ID = "svc-1";
export const BASE = `/api/admin/tools/services`;

export function jsonResponse(data: unknown, status = 200): Response {
  return new Response(status === 204 ? null : JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

export function tool(over: Record<string, unknown> = {}) {
  return {
    name: "greet",
    description: "Say hello to someone.",
    input_schema: {
      type: "object",
      properties: { name: { type: "string", description: "Who to greet.", default: "world" } },
      required: [],
    },
    read_only: true,
    destructive: false,
    ...over,
  };
}

export function revision(over: Record<string, unknown> = {}) {
  return {
    id: "rev-1",
    service_id: SERVICE_ID,
    number: 1,
    source_hash: "abcdef0123456789abcdef",
    image_hash: "img1",
    runtime: "python",
    status: "succeeded",
    error: null,
    requested_by: null,
    created_at: "2026-10-30T10:00:00Z",
    started_at: "2026-10-30T10:00:01Z",
    finished_at: "2026-10-30T10:00:05Z",
    ...over,
  };
}

/** A service with version 1 published and version 2 the succeeded draft. */
export function service(over: Record<string, unknown> = {}) {
  const v1 = revision();
  const v2 = revision({ id: "rev-2", number: 2, source_hash: "fedcba9876543210fedcba" });
  return {
    id: SERVICE_ID,
    display_name: "Customer lookup",
    enabled: true,
    runtime: "python",
    source: "from collhive import tool\n\n@tool\ndef greet(context):\n    pass\n",
    source_hash: "fedcba9876543210fedcba",
    base_image: "debian:trixie-slim",
    packages: [],
    pip_packages: [],
    npm_packages: [],
    allow_install_scripts: false,
    network_allowlist: [],
    network_access: "none",
    has_secrets: false,
    call_timeout_seconds: 60,
    max_concurrent_calls: 5,
    memory_mib: 2048,
    call_nproc: 64,
    storage_enabled: false,
    storage_size_mb: 512,
    storage_used_bytes: null,
    storage_locked: false,
    storage_measured_at: null,
    forget_user_hook: false,
    pending_forget_jobs: 0,
    forget_user_last_error: null,
    forget_jobs_without_hook: 0,
    max_concurrent_calls_allowed: 5,
    call_memory_mib: 377,
    idle_timeout_seconds: 900,
    max_lifetime_seconds: 7200,
    lifecycle: "per_call",
    lifecycle_options: ["per_call"],
    session_idle_seconds: 600,
    session_max_lifetime_seconds: 3600,
    max_warm_sessions: 5,
    max_warm_sessions_allowed: 5,
    auth_type: null,
    credential_scope: "per_user",
    credential_scheme: "bearer",
    credential_header: "Authorization",
    oauth_authorize_url: null,
    oauth_token_url: null,
    oauth_scopes: null,
    oauth_client_id: null,
    has_oauth_client_secret: false,
    tools: [tool()],
    draft_revision: v2,
    using_previous_revision: false,
    latest_revision: v2,
    published_revision: v1,
    published_at: "2026-10-30T10:30:00Z",
    published_by: null,
    manifest_tool_names: ["greet"],
    has_unpublished_changes: true,
    missing_secrets: [],
    image_hash: "img1",
    image_status: "ready",
    latest_build: null,
    installed: null,
    created_at: "2026-10-29T10:00:00Z",
    updated_at: "2026-10-30T10:00:00Z",
    ...over,
  };
}

// biome-ignore lint/suspicious/noExplicitAny: a request body is loose JSON the test reads freely
export type Handler = (ctx: { body: any; url: string }) => unknown;

/**
 * Route `fetch` by "METHOD /path" (the query is ignored). A handler returns a
 * `Response`, or plain data answered as 200 JSON. An unrouted call answers
 * 404 and is recorded in `unrouted`, so a test can assert nothing stray was asked.
 */
export function routeFetch(stub: Mock, handlers: Record<string, Handler>) {
  const unrouted: string[] = [];
  stub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    const path = url.replace(API, "").split("?")[0];
    const handler = handlers[`${method} ${path}`];
    if (!handler) {
      unrouted.push(`${method} ${path}`);
      return Promise.resolve(jsonResponse({ detail: "unrouted" }, 404));
    }
    const body = init?.body ? JSON.parse(init.body as string) : undefined;
    const out = handler({ body, url });
    const response = Promise.resolve(out instanceof Response ? out : jsonResponse(out));
    return forceFetchDelay(response);
  });
  return { unrouted };
}

/** The calls made to `fetch`, as { method, path, body }. */
export function calls(stub: Mock, method?: string, pathPrefix = "") {
  return stub.mock.calls
    .map(([url, init]) => {
      const i = init as RequestInit | undefined;
      return {
        method: (i?.method ?? "GET").toUpperCase(),
        path: (url as string).replace(API, "").split("?")[0],
        body: i?.body ? JSON.parse(i.body as string) : undefined,
      };
    })
    .filter((c) => (!method || c.method === method) && c.path.startsWith(pathPrefix));
}

// -- A stand-in for the App Router's URL ----------------------------------------

let search = new URLSearchParams();
const listeners = new Set<() => void>();

export const nav = {
  get: () => search,
  subscribe: (l: () => void) => {
    listeners.add(l);
    return () => listeners.delete(l);
  },
  set(query: string) {
    search = new URLSearchParams(query);
    for (const l of listeners) l();
  },
};

/** The `next/navigation` module for `vi.mock`: `useSearchParams` follows `history.replaceState`. */
export function navigationMock(pathname: string, push: () => void = () => {}) {
  return {
    useRouter: () => ({ push, replace: vi.fn() }),
    usePathname: () => pathname,
    useSearchParams: () => React.useSyncExternalStore(nav.subscribe, nav.get, nav.get),
  };
}

/** Make `history.replaceState` rewrite the stand-in URL, as the App Router does. */
export function installReplaceState() {
  vi.spyOn(window.history, "replaceState").mockImplementation((_state, _title, url) => {
    nav.set(String(url).split("?")[1] ?? "");
  });
}

// -- A service that runs an existing stdio MCP server -----------------

export function mcpTool(over: Record<string, unknown> = {}) {
  return {
    name: "create_issue",
    description: "Create an issue.",
    input_schema: { type: "object", properties: { title: { type: "string" } }, required: [] },
    read_only: false,
    destructive: false,
    enabled: true,
    read_only_override: null,
    destructive_override: null,
    description_override: null,
    server_description: "Create an issue.",
    server_read_only: false,
    server_destructive: false,
    ...over,
  };
}

export const MCP_LAUNCH = {
  package: "@scope/github@1.2.3",
  command: ["github-mcp", "--stdio"],
  env: { GITHUB_TOKEN: "{{ credential.value }}" },
  config_file: null,
};

/** A stdio MCP service whose newest version succeeded with two tools. */
export function mcpService(over: Record<string, unknown> = {}) {
  const v1 = revision({ runtime: "stdio_mcp" });
  return service({
    runtime: "stdio_mcp",
    source: 'package: "@scope/github@1.2.3"\ncommand: [github-mcp, --stdio]\n',
    launch: MCP_LAUNCH,
    npm_packages: ["@scope/github@1.2.3"],
    tools: [mcpTool({ name: "search_issues", read_only: true, server_read_only: true }), mcpTool()],
    draft_revision: v1,
    latest_revision: v1,
    published_revision: v1,
    has_unpublished_changes: false,
    manifest_tool_names: ["search_issues", "create_issue"],
    lifecycle: "per_user",
    lifecycle_options: ["per_call", "per_user"],
    auth_type: "static_api_key",
    ...over,
  });
}
