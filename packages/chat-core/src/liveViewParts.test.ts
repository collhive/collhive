import { describe, expect, it } from "vitest";
import { LivePartReader } from "./liveViewParts";

const enc = new TextEncoder();
const JPEG = Uint8Array.from([0xff, 0xd8, 0xff, 0xe0, 1, 2, 3, 0xff, 0xd9]);

function part(type: string, data: Uint8Array): Uint8Array {
  const head = enc.encode(
    `--collhive-stream\r\nContent-Type: ${type}\r\nContent-Length: ${data.length}\r\n\r\n`
  );
  const out = new Uint8Array(head.length + data.length + 2);
  out.set(head, 0);
  out.set(data, head.length);
  out.set(enc.encode("\r\n"), head.length + data.length);
  return out;
}
const END = enc.encode("--collhive-stream--\r\n");
function join(...a: Uint8Array[]): Uint8Array {
  const out = new Uint8Array(a.reduce((n, x) => n + x.length, 0));
  let at = 0;
  for (const x of a) {
    out.set(x, at);
    at += x.length;
  }
  return out;
}

describe("LivePartReader", () => {
  it("yields whole parts from any split of the bytes, then the end", () => {
    const wire = join(
      part("image/jpeg", JPEG),
      part("text/plain; charset=utf-8", enc.encode("Hej ✓")),
      END
    );
    for (const step of [1, 7, wire.length]) {
      const reader = new LivePartReader();
      const got = [];
      for (let i = 0; i < wire.length; i += step) got.push(...reader.feed(wire.slice(i, i + step)));
      expect(got).toEqual([
        { kind: "frame", data: JPEG },
        { kind: "text", text: "Hej ✓" },
      ]);
      expect(reader.ended).toBe(true);
    }
  });

  it.each([
    ["a non-JPEG frame", part("image/jpeg", enc.encode("GIF89a-no"))],
    ["an unknown type", part("application/octet-stream", enc.encode("abc"))],
    [
      "a part with no length",
      enc.encode("--collhive-stream\r\nContent-Type: image/jpeg\r\n\r\nxx\r\n"),
    ],
    [
      "an oversize length",
      enc.encode(
        "--collhive-stream\r\nContent-Type: text/plain\r\nContent-Length: 99999999\r\n\r\n"
      ),
    ],
    ["not a part at all", enc.encode("<html>nope</html>")],
  ])("refuses %s", (_name, wire) => {
    expect(() => new LivePartReader().feed(wire)).toThrow();
  });
});
