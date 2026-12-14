/**
 * Tests for `copyText` — the secure-context-safe clipboard-copy helper.
 *
 * See clipboard.ts's own doc comment: `navigator.clipboard` is another
 * "secure context" browser API, undefined on CollHive's supported plain-HTTP
 * deployment mode (see DEPLOYMENT.md's "Internal / no public DNS" section).
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { copyText } from "./clipboard";

describe("copyText", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  describe("when navigator.clipboard is absent", () => {
    it("returns false rather than throwing", async () => {
      vi.stubGlobal("navigator", {});
      await expect(copyText("hello")).resolves.toBe(false);
    });
  });

  describe("when navigator.clipboard is present", () => {
    it(
      "calls writeText as a METHOD on the clipboard object, not detached " +
        "(regression guard, same shape as newId's crypto.randomUUID test: a " +
        "detached Clipboard API call throws TypeError: Illegal invocation in " +
        "browsers — this fake clipboard throws exactly that unless `this` is " +
        "the clipboard object at call time, so this test fails against a " +
        "detached-call implementation and passes against a correct method-" +
        "call implementation)",
      async () => {
        const calls: string[] = [];
        const fakeClipboard = {
          async writeText(text: string) {
            if (this !== fakeClipboard) {
              throw new TypeError("Illegal invocation");
            }
            calls.push(text);
          },
        };
        vi.stubGlobal("navigator", { clipboard: fakeClipboard });

        await expect(copyText("copy me")).resolves.toBe(true);
        expect(calls).toEqual(["copy me"]);
      }
    );

    it("returns false (never throws) when writeText rejects", async () => {
      const fakeClipboard = {
        writeText: () => Promise.reject(new Error("permission denied")),
      };
      vi.stubGlobal("navigator", { clipboard: fakeClipboard });

      await expect(copyText("hello")).resolves.toBe(false);
    });
  });
});
