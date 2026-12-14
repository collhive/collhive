import type { EmployeePersona } from "@collhive/types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { usePersonas } from "./usePersonas";

const persona = (name: string) => ({ id: name, name }) as unknown as EmployeePersona;

function deferred<T>() {
  let resolve!: (v: T) => void;
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

describe("usePersonas", () => {
  it("an older response that arrives after a newer one never overwrites it", async () => {
    const calls = [deferred<EmployeePersona[]>(), deferred<EmployeePersona[]>()];
    const client = {
      listPersonas: () => {
        const next = calls.shift();
        if (!next) throw new Error("unexpected call");
        return next.promise;
      },
    };
    const first = calls[0];
    const second = calls[1];
    // biome-ignore lint/suspicious/noExplicitAny: a two-method stand-in for the client
    const { result } = renderHook(() => usePersonas(client as any));
    // The mount read is call 1 (still pending); start a newer one.
    let newer: Promise<void> = Promise.resolve();
    act(() => {
      newer = result.current.refetch({ silent: true });
    });

    await act(async () => {
      second.resolve([persona("new")]);
      await newer;
    });
    expect(result.current.personas.map((p) => p.name)).toEqual(["new"]);

    await act(async () => {
      first.resolve([persona("old")]);
    });
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.personas.map((p) => p.name)).toEqual(["new"]);
  });

  it("the latest answer still lands when reads do not overlap", async () => {
    const client = { listPersonas: async () => [persona("a")] };
    // biome-ignore lint/suspicious/noExplicitAny: a one-method stand-in for the client
    const { result } = renderHook(() => usePersonas(client as any));
    await waitFor(() => expect(result.current.personas.map((p) => p.name)).toEqual(["a"]));
    expect(result.current.loading).toBe(false);
  });
});
