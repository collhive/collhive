/**
 * useAdminAgentFiles — the Assistant composer's attachments: upload on attach,
 * the limits the server holds, take-back, and handing the ready files to a send.
 *
 * Sociable: the real hook, `useClient` (real AuthProvider + api-client). Only `fetch` is mocked.
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ADMIN_AGENT_FILE_MAX_BYTES, ADMIN_AGENT_FILE_MAX_PER_PROMPT } from "@/lib/adminAgentFiles";
import { AuthProvider } from "@/lib/auth";
import { useAdminAgentFiles } from "./useAdminAgentFiles";

vi.mock("next/navigation", () => {
  const router = { push: vi.fn() };
  return { useRouter: () => router };
});

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function stored(id: string, name: string, size = 3) {
  return {
    id,
    number: 1,
    token: "<attachment:1>",
    direction: "upload",
    name,
    content_type: "application/zip",
    size,
    expired: false,
  };
}

function json(data: unknown, status = 201) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.setItem("collhive_token", "test-admin-token");
});

describe("useAdminAgentFiles", () => {
  it("uploads an attached file and offers it ready, then hands it to a send", async () => {
    fetchStub.mockResolvedValue(json(stored("f1", "smb.zip")));
    const { result } = renderHook(() => useAdminAgentFiles(), { wrapper });
    act(() => result.current.add([new File(["zip"], "smb.zip")]));
    expect(result.current.files[0]).toMatchObject({ name: "smb.zip", status: "uploading" });
    expect(result.current.busy).toBe(true);
    await waitFor(() => expect(result.current.files[0].status).toBe("ready"));
    expect(result.current.busy).toBe(false);
    const [url, init] = fetchStub.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/admin/agent/files");
    expect((init.body as FormData).get("file")).toBeInstanceOf(File);

    let taken: ReturnType<typeof result.current.take> = [];
    act(() => {
      taken = result.current.take();
    });
    expect(taken).toEqual([
      {
        id: "f1",
        token: "<attachment:1>",
        name: "smb.zip",
        size: 3,
        contentType: "application/zip",
      },
    ]);
    expect(result.current.files).toEqual([]);
    expect(fetchStub).toHaveBeenCalledTimes(1);
  });

  it("refuses a file over the server's limit without uploading it", async () => {
    const { result } = renderHook(() => useAdminAgentFiles(), { wrapper });
    const big = new File(["x"], "big.bin");
    Object.defineProperty(big, "size", { value: ADMIN_AGENT_FILE_MAX_BYTES + 1 });
    act(() => result.current.add([big]));
    expect(result.current.files[0]).toMatchObject({ status: "error" });
    expect(result.current.files[0].error).toMatch(/larger than 16 MB/);
    expect(fetchStub).not.toHaveBeenCalled();
    expect(result.current.take()).toEqual([]);
  });

  it("holds the number of files one prompt may carry", async () => {
    fetchStub.mockImplementation(async () => json(stored(crypto.randomUUID(), "a.zip")));
    const { result } = renderHook(() => useAdminAgentFiles(), { wrapper });
    const many = Array.from(
      { length: ADMIN_AGENT_FILE_MAX_PER_PROMPT + 2 },
      (_, i) => new File(["a"], `f${i}`)
    );
    act(() => result.current.add(many));
    expect(result.current.files).toHaveLength(ADMIN_AGENT_FILE_MAX_PER_PROMPT);
    expect(result.current.notice).toMatch(/at most 10/);
  });

  it("shows the server's refusal on the chip and leaves it out of the send", async () => {
    fetchStub.mockResolvedValue(
      json({ detail: { message: "The file is larger than 16 MB." } }, 413)
    );
    const { result } = renderHook(() => useAdminAgentFiles(), { wrapper });
    act(() => result.current.add([new File(["x"], "x.bin")]));
    await waitFor(() => expect(result.current.files[0].status).toBe("error"));
    expect(result.current.files[0].error).toContain("larger than 16 MB");
    expect(result.current.take()).toEqual([]);
  });

  it("takes a ready file back with a discard call, and an uploading one by aborting it", async () => {
    fetchStub.mockResolvedValueOnce(json(stored("f1", "a.zip")));
    const { result } = renderHook(() => useAdminAgentFiles(), { wrapper });
    act(() => result.current.add([new File(["a"], "a.zip")]));
    await waitFor(() => expect(result.current.files[0].status).toBe("ready"));
    fetchStub.mockResolvedValueOnce(new Response(null, { status: 204 }));
    act(() => result.current.remove(result.current.files[0].key));
    expect(result.current.files).toEqual([]);
    await waitFor(() => expect(fetchStub).toHaveBeenCalledTimes(2));
    const [url, init] = fetchStub.mock.calls[1] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/admin/agent/files/f1");
    expect(init.method).toBe("DELETE");

    // An upload still in flight is aborted, never discarded by id (it has none yet).
    let signal: AbortSignal | undefined;
    fetchStub.mockImplementationOnce(
      (_u: string, init: RequestInit) =>
        new Promise((_resolve, reject) => {
          signal = init.signal as AbortSignal;
          signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
        })
    );
    act(() => result.current.add([new File(["b"], "b.zip")]));
    await waitFor(() => expect(signal).toBeDefined());
    act(() => result.current.remove(result.current.files[0].key));
    expect(signal?.aborted).toBe(true);
    expect(result.current.files).toEqual([]);
  });
});
