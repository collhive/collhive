/**
 * The build id behind the service worker's cache name: the release's commit when given, else a
 * fresh random id for every build when there is no git either (a source build), and Next's own
 * build id is the same value.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("node:child_process", () => {
  const execSync = () => {
    throw new Error("not a git checkout");
  };
  return { default: { execSync }, execSync };
});

async function load() {
  vi.resetModules();
  const config = (await import("./next.config")).default;
  return {
    config,
    id: config.env?.NEXT_PUBLIC_BUILD_ID as string,
    next: await config.generateBuildId?.(),
  };
}

beforeEach(() => {
  vi.stubEnv("COLLHIVE_INTERNAL_BUILD_ID", "");
  vi.stubEnv("RELEASE_COMMIT", "");
});
afterEach(() => vi.unstubAllEnvs());

describe("build id", () => {
  it("is the release commit, shortened, when one is given", async () => {
    vi.stubEnv("RELEASE_COMMIT", "0123456789abcdef0123");
    const { id, next } = await load();
    expect(id).toBe("0123456789ab");
    expect(next).toBe(id);
  });

  it("is a fresh random id for each build when there is no commit and no git", async () => {
    const first = await load();
    vi.stubEnv("COLLHIVE_INTERNAL_BUILD_ID", "");
    const second = await load();
    expect(first.id).toMatch(/^[0-9a-f]{12}$/);
    expect(second.id).toMatch(/^[0-9a-f]{12}$/);
    expect(second.id).not.toBe(first.id);
    expect(first.next).toBe(first.id);
  });

  it("is shared by the build's other processes through COLLHIVE_INTERNAL_BUILD_ID", async () => {
    vi.stubEnv("COLLHIVE_INTERNAL_BUILD_ID", "fromparent");
    expect((await load()).id).toBe("fromparent");
  });
});
