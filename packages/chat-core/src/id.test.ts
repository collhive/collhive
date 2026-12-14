/**
 * Tests for `newId` — the secure-context-safe / RN-safe UUID generator.
 *
 * See id.ts's own doc comment for why every tier must return a real
 * RFC-4122-v4-shaped UUID (not merely a "unique enough" string): some
 * callers — the automation composer's draft step/edge ids — send
 * this value to a server endpoint whose Pydantic schema types it as `UUID`.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { newId } from "./id";

const UUID_V4_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

describe("newId", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  describe("tier 3: no Web Crypto at all (React Native/Hermes)", () => {
    it("returns a valid v4-shaped UUID (Math.random fallback)", () => {
      vi.stubGlobal("crypto", undefined);
      const id = newId();
      expect(id).toMatch(UUID_V4_RE);
    });

    it("returns unique ids across repeated calls", () => {
      vi.stubGlobal("crypto", undefined);
      const ids = new Set(Array.from({ length: 50 }, () => newId()));
      expect(ids.size).toBe(50);
    });
  });

  describe("tier 2: randomUUID absent but getRandomValues present (plain-HTTP deployment)", () => {
    it("returns a valid v4-shaped UUID (getRandomValues fallback)", () => {
      vi.stubGlobal("crypto", {
        getRandomValues: (arr: Uint8Array) => {
          for (let i = 0; i < arr.length; i++) arr[i] = Math.floor(Math.random() * 256);
          return arr;
        },
      });
      const id = newId();
      expect(id).toMatch(UUID_V4_RE);
    });

    it("returns unique ids across repeated calls", () => {
      vi.stubGlobal("crypto", {
        getRandomValues: (arr: Uint8Array) => {
          for (let i = 0; i < arr.length; i++) arr[i] = Math.floor(Math.random() * 256);
          return arr;
        },
      });
      const ids = new Set(Array.from({ length: 50 }, () => newId()));
      expect(ids.size).toBe(50);
    });

    it(
      "calls getRandomValues as a METHOD on the crypto object, not detached " +
        "(same receiver-binding trap as randomUUID — see the tier-1 test below)",
      () => {
        const fakeCrypto = {
          getRandomValues(arr: Uint8Array) {
            if (this !== fakeCrypto) {
              throw new TypeError("Illegal invocation");
            }
            for (let i = 0; i < arr.length; i++) arr[i] = 0x42;
            return arr;
          },
        };
        vi.stubGlobal("crypto", fakeCrypto);

        expect(newId()).toMatch(UUID_V4_RE);
      }
    );
  });

  describe("tier 1: randomUUID present (the normal HTTPS/localhost path)", () => {
    it(
      "returns the real UUID it produces, called as a METHOD not detached " +
        "(regression guard: the previous implementation extracted `randomUUID` " +
        "into a local before calling it, which throws `TypeError: Value of " +
        '"this" must be of type Crypto` in Node / `Illegal invocation` in ' +
        "browsers on a detached call — this fake `crypto` throws exactly that " +
        "if `this` isn't the crypto object at call time, so this test fails " +
        "against the buggy detached-call implementation and passes against " +
        "the corrected method-call implementation)",
      () => {
        const REAL_UUID = "11111111-1111-4111-8111-111111111111";
        const fakeCrypto = {
          randomUUID() {
            if (this !== fakeCrypto) {
              throw new TypeError("Illegal invocation");
            }
            return REAL_UUID;
          },
        };
        vi.stubGlobal("crypto", fakeCrypto);

        expect(newId()).toBe(REAL_UUID);
      }
    );

    it("returns unique ids across repeated calls", () => {
      // The real Node/jsdom Web Crypto implementation — no fake needed here,
      // just proving real randomUUID() output is unique call over call.
      const ids = new Set(Array.from({ length: 50 }, () => newId()));
      expect(ids.size).toBe(50);
    });
  });
});
