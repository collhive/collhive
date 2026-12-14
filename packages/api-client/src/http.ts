import { ApiError, type ClientConfig, type Transport } from "./types";

// NOT `{ fetch: globalThis.fetch.bind(globalThis) }` — that binds the reference
// present at MODULE IMPORT time and never re-reads it, so a test that swaps
// `globalThis.fetch` for a mock in `beforeEach` (the documented sociable-test
// seam) silently misses every request: they go out over the real network
// instead. Delegating per-call keeps `globalThis.fetch` a live lookup so
// mocking it actually works, with identical behavior in production (where
// `globalThis.fetch` never changes after startup anyway).
const defaultTransport: Transport = { fetch: (...args) => globalThis.fetch(...args) };

export interface RequestOptions {
  query?: Record<string, string | number | boolean | null | undefined | readonly string[]>;
  body?: unknown;
  /** Skip Authorization header (public endpoints). */
  noAuth?: boolean;
  /** A raw (non-JSON) request body, e.g. a file; sent as-is with `headers`. */
  rawBody?: BodyInit;
  /** Aborts the request (a composer chip removed while its file uploads). */
  signal?: AbortSignal;
  /** Extra request headers (a raw body's `Content-Type`, for one). */
  headers?: Record<string, string>;
}

export function makeHttp(config: ClientConfig) {
  const base = config.baseUrl.replace(/\/$/, "");

  // One authenticated request; resolves with the raw `Response` for a 2xx
  // (including 204) and throws `ApiError` otherwise. `request` parses JSON
  // from it, `requestRaw` hands it to a caller that needs the bytes.
  async function send(method: string, path: string, options: RequestOptions): Promise<Response> {
    let url = `${base}${path}`;

    if (options.query) {
      const params = new URLSearchParams();
      for (const [k, v] of Object.entries(options.query)) {
        if (Array.isArray(v)) for (const item of v) params.append(k, String(item));
        else if (v != null) params.set(k, String(v));
      }
      const qs = params.toString();
      if (qs) url += `?${qs}`;
    }

    const headers: Record<string, string> = { ...(options.headers ?? {}) };

    if (options.body != null) {
      headers["Content-Type"] = "application/json";
    }

    let sentCredentials = false;
    if (!options.noAuth) {
      await config.waitForAuth?.();
      const token = config.getToken();
      if (token) {
        headers.Authorization = `Bearer ${token}`;
        sentCredentials = true;
      } else {
        const csrf = config.getCsrfToken?.();
        if (csrf) {
          headers["X-CollHive-Csrf"] = csrf;
          sentCredentials = true;
        }
      }
    }

    if (config.appVersion) {
      headers["X-CollHive-App-Version"] = config.appVersion;
    }

    const res = await (config.transport ?? defaultTransport).fetch(url, {
      method,
      headers,
      body:
        options.rawBody !== undefined
          ? options.rawBody
          : options.body != null
            ? JSON.stringify(options.body)
            : undefined,
      credentials: config.transport ? undefined : "include",
      signal: options.signal,
    });

    if (!res.ok) {
      let detail = res.statusText;
      try {
        const err = (await res.json()) as { detail?: string };
        if (err.detail) detail = err.detail;
      } catch {
        // leave detail as statusText
      }
      if (res.status === 401 && sentCredentials) {
        // Only fire onUnauthorized when credentials were sent but rejected.
        // A 401 with no credentials means auth hasn't loaded yet — don't redirect.
        config.onUnauthorized?.();
      }
      throw new ApiError(res.status, detail);
    }

    return res;
  }

  async function request<T>(
    method: string,
    path: string,
    options: RequestOptions = {}
  ): Promise<T> {
    const res = await send(method, path, options);
    if (res.status === 204) return undefined as T;
    return res.json() as Promise<T>;
  }

  /** Same request, same auth and error handling, but the caller reads the body. */
  request.raw = (method: string, path: string, options: RequestOptions = {}): Promise<Response> =>
    send(method, path, options);

  return request;
}

/**
 * The file name in a `Content-Disposition` header: the RFC 5987
 * `filename*=UTF-8''...` form (percent-decoded) when present, else the plain
 * `filename="..."`; null when there is none.
 */
export function filenameFromDisposition(disposition: string): string | null {
  const star = /filename\*\s*=\s*([^']*)'[^']*'([^;]+)/i.exec(disposition);
  if (star) {
    try {
      return decodeURIComponent(star[2].trim());
    } catch {
      // fall through to the plain form
    }
  }
  const plain =
    /filename\s*=\s*"([^"]*)"/i.exec(disposition) ?? /filename\s*=\s*([^;]+)/i.exec(disposition);
  return plain ? plain[1].trim() : null;
}
