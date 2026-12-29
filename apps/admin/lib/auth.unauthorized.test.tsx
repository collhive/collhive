/**
 * An expired session (a 401 on a call that sent the token) clears the token AND every cache the
 * installed app's service worker made, through the same `clearToken` a sign-out uses.
 */
import { render } from "@testing-library/react";
import { useEffect } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "./auth";
import { useClient } from "./client";

const fetchStub = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({ useRouter: vi.fn(() => ({ push: vi.fn() })) }));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function Caller({ onDone }: { onDone: () => void }) {
  const client = useClient();
  useEffect(() => {
    client.admin
      .listMcpServers()
      .catch(() => {})
      .finally(onDone);
  }, [client, onDone]);
  return null;
}

afterEach(() => vi.unstubAllGlobals());

describe("a 401 in Studio", () => {
  it("deletes every cache the service worker made, along with the token", async () => {
    const names = new Set(["collhive-app-abc", "collhive-app-old"]);
    vi.stubGlobal("caches", {
      keys: async () => [...names],
      delete: async (n: string) => names.delete(n),
    });
    vi.stubGlobal("fetch", fetchStub);
    fetchStub.mockResolvedValue(
      new Response(JSON.stringify({ detail: "expired" }), {
        status: 401,
        headers: { "Content-Type": "application/json" },
      })
    );
    localStorage.setItem("collhive_token", "real-token");
    const onDone = vi.fn();
    render(
      <AuthProvider>
        <Caller onDone={onDone} />
      </AuthProvider>
    );
    await vi.waitFor(() => expect(onDone).toHaveBeenCalled());
    await vi.waitFor(() => expect(names.size).toBe(0));
    expect(localStorage.getItem("collhive_token")).toBeNull();
  });
});
