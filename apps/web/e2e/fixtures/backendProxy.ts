import http from "node:http";
import type { AddressInfo } from "node:net";
import net from "node:net";

/**
 * A reverse proxy that puts a browser on a DIFFERENT backend than the employee
 * web app's own.
 *
 * The employee web app (`next start`) forwards `/api/*` and `/ws/*` to the one
 * backend it was built for. The bus spec needs a second tab on a second copy
 * of the backend, so this proxy sits in front of the web app: everything goes
 * to the web app EXCEPT `/api/*` and `/ws/*` (the WebSocket upgrade included),
 * which go to `backendOrigin`. The page uses the proxy's origin; cookies are
 * not port-scoped, so the session the second backend issues is the one every
 * later request carries, and absolute redirects to the web app's own origin
 * (the dev-login lands on `frontend_url`) are rewritten back onto the proxy.
 * It counts what went to the backend, so a spec can show the tab really was on
 * it.
 */
export interface BackendProxy {
  /** `http://localhost:<port>` - what the page uses as its origin. */
  url: string;
  /** HTTP requests and WebSocket upgrades forwarded to the backend. */
  seen: { api: number; websockets: number };
  close(): Promise<void>;
}

function originParts(origin: string): { host: string; port: number } {
  const url = new URL(origin);
  return { host: url.hostname, port: Number(url.port || (url.protocol === "https:" ? 443 : 80)) };
}

function goesToBackend(path: string | undefined): boolean {
  return !!path && (path.startsWith("/api/") || path.startsWith("/ws/"));
}

export async function startBackendProxy(opts: {
  webOrigin: string;
  backendOrigin: string;
  port?: number;
}): Promise<BackendProxy> {
  const web = originParts(opts.webOrigin);
  const backend = originParts(opts.backendOrigin);
  const seen = { api: 0, websockets: 0 };
  let proxyOrigin = "";

  const server = http.createServer((req, res) => {
    const toBackend = goesToBackend(req.url);
    const target = toBackend ? backend : web;
    if (toBackend) seen.api += 1;
    const upstream = http.request(
      {
        host: target.host,
        port: target.port,
        method: req.method,
        path: req.url,
        headers: { ...req.headers, host: `${target.host}:${target.port}` },
      },
      (upstreamRes) => {
        const headers = { ...upstreamRes.headers };
        const location = headers.location;
        if (typeof location === "string" && location.startsWith(opts.webOrigin)) {
          headers.location = proxyOrigin + location.slice(opts.webOrigin.length);
        }
        res.writeHead(upstreamRes.statusCode ?? 502, headers);
        upstreamRes.pipe(res);
      }
    );
    upstream.on("error", () => {
      if (!res.headersSent) res.writeHead(502);
      res.end();
    });
    req.pipe(upstream);
  });

  server.on("upgrade", (req, socket, head) => {
    // Only the chat socket is proxied; the web app's own (dev HMR) is not used
    // by a production build.
    const toBackend = goesToBackend(req.url);
    const target = toBackend ? backend : web;
    if (toBackend) seen.websockets += 1;
    const upstream = net.connect(target.port, target.host, () => {
      const headerLines: string[] = [];
      for (let i = 0; i < req.rawHeaders.length; i += 2) {
        const name = req.rawHeaders[i];
        const value =
          name.toLowerCase() === "host" ? `${target.host}:${target.port}` : req.rawHeaders[i + 1];
        headerLines.push(`${name}: ${value}`);
      }
      upstream.write(`${req.method} ${req.url} HTTP/1.1\r\n${headerLines.join("\r\n")}\r\n\r\n`);
      if (head.length > 0) upstream.write(head);
      socket.pipe(upstream);
      upstream.pipe(socket);
    });
    const end = () => {
      socket.destroy();
      upstream.destroy();
    };
    upstream.on("error", end);
    socket.on("error", end);
    upstream.on("close", end);
    socket.on("close", end);
  });

  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(opts.port ?? 0, resolve);
  });
  const port = (server.address() as AddressInfo).port;
  proxyOrigin = `http://localhost:${port}`;

  return {
    url: proxyOrigin,
    seen,
    close: () =>
      new Promise<void>((resolve) => {
        server.closeAllConnections();
        server.close(() => resolve());
      }),
  };
}
