import { randomUUID } from "node:crypto";
import type { Server } from "node:http";
import http from "node:http";

/**
 * A minimal MCP server over plain HTTP for specs that need the backend to
 * really fetch a tool manifest. It speaks what the backend's client sends on
 * every operation: `initialize` (answered with the protocol version the
 * client asked for and an `Mcp-Session-Id`), the `notifications/initialized`
 * notification (202, no body), then `tools/list`. Every request after
 * `initialize` must carry the issued session id, else it gets 400, so a
 * regression in the client's session handling fails here. A `DELETE` (the
 * client ending its session) is accepted and forgets the session.
 *
 * `requiredAuthorization`, when set, makes every request answer 401 unless
 * the Authorization header matches exactly (the session end included).
 * `tools` is read on each `tools/list`, so a spec can change what the next
 * fetch returns.
 */
export interface McpStubOptions {
  port: number;
  tools: () => object[];
  requiredAuthorization?: string;
}

export function startMcpStub(options: McpStubOptions): Promise<Server> {
  return new Promise((resolve) => {
    const sessions = new Set<string>();
    const server = http.createServer((req, res) => {
      let body = "";
      req.on("data", (chunk) => {
        body += chunk;
      });
      req.on("end", () => {
        if (options.requiredAuthorization !== undefined) {
          if ((req.headers.authorization ?? "") !== options.requiredAuthorization) {
            res.writeHead(401, { "Content-Type": "application/json" });
            res.end(JSON.stringify({ error: { message: "unauthorized" } }));
            return;
          }
        }
        const sessionId = req.headers["mcp-session-id"];
        if (req.method === "DELETE") {
          if (typeof sessionId === "string") sessions.delete(sessionId);
          res.writeHead(200).end();
          return;
        }
        let payload: {
          id?: number | string;
          method?: string;
          params?: { protocolVersion?: string };
        } = {};
        try {
          payload = JSON.parse(body);
        } catch {
          // not JSON: answered as an unknown method below
        }
        if (
          payload.method !== "initialize" &&
          !(typeof sessionId === "string" && sessions.has(sessionId))
        ) {
          res.writeHead(400, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ error: { code: -32600, message: "no session" } }));
          return;
        }
        if (payload.id === undefined) {
          // A notification (notifications/initialized): accepted, no body.
          res.writeHead(202).end();
          return;
        }
        let result: object;
        const headers: Record<string, string> = { "Content-Type": "application/json" };
        if (payload.method === "initialize") {
          const issued = randomUUID();
          sessions.add(issued);
          headers["Mcp-Session-Id"] = issued;
          result = {
            protocolVersion: payload.params?.protocolVersion ?? "2025-03-26",
            capabilities: { tools: {} },
            serverInfo: { name: "e2e-stub", version: "1.0.0" },
          };
        } else if (payload.method === "tools/list") {
          result = { tools: options.tools() };
        } else {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(
            JSON.stringify({
              jsonrpc: "2.0",
              id: payload.id,
              error: { code: -32601, message: "Method not found" },
            })
          );
          return;
        }
        res.writeHead(200, headers);
        res.end(JSON.stringify({ jsonrpc: "2.0", id: payload.id, result }));
      });
    });
    server.listen(options.port, () => resolve(server));
  });
}
