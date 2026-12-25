/**
 * The live view's `multipart/x-mixed-replace` body, in whole parts. The relay writes exactly
 * `--collhive-stream\r\nContent-Type: <type>\r\nContent-Length: <n>\r\n\r\n<n bytes>\r\n` per
 * part and `--collhive-stream--\r\n` at the end, so a part is read by its length, never by
 * scanning the bytes for a boundary. A frame is `image/jpeg`, a status line `text/plain`.
 * Anything else (another type, a missing length, bytes that are no JPEG) ends the view: the
 * parser throws and the caller shows nothing more.
 */

export type LivePart = { kind: "frame"; data: Uint8Array } | { kind: "text"; text: string };

const DELIMITER = "--collhive-stream";
/** A frame is at most 2 MiB by the settings; a part longer than this is refused unread. */
export const LIVE_PART_MAX_BYTES = 2 * 1024 * 1024 + 1024;
/** The part headers are a few dozen bytes; more than this before the blank line is malformed. */
const HEAD_MAX = 512;
const enc = new TextEncoder();
const dec = new TextDecoder("utf-8");

function concat(a: Uint8Array, b: Uint8Array): Uint8Array {
  if (a.length === 0) return b;
  const out = new Uint8Array(a.length + b.length);
  out.set(a, 0);
  out.set(b, a.length);
  return out;
}

function indexOfBytes(hay: Uint8Array, needle: Uint8Array, from = 0): number {
  outer: for (let i = from; i <= hay.length - needle.length; i++) {
    for (let j = 0; j < needle.length; j++) if (hay[i + j] !== needle[j]) continue outer;
    return i;
  }
  return -1;
}

const HEAD_END = enc.encode("\r\n\r\n");
const CLOSING = enc.encode(`${DELIMITER}--`);
const OPENING = enc.encode(`${DELIMITER}\r\n`);

export class LivePartReader {
  private buffer: Uint8Array = new Uint8Array(0);
  private done = false;

  /** True once the closing delimiter was read. */
  get ended(): boolean {
    return this.done;
  }

  /** Feed bytes; returns the parts now whole. Throws on a malformed body. */
  feed(chunk: Uint8Array): LivePart[] {
    if (this.done) return [];
    this.buffer = concat(this.buffer, chunk);
    const parts: LivePart[] = [];
    for (;;) {
      const buf = this.buffer;
      if (
        buf.length >= CLOSING.length &&
        indexOfBytes(buf.subarray(0, CLOSING.length), CLOSING) === 0
      ) {
        this.done = true;
        this.buffer = new Uint8Array(0);
        return parts;
      }
      // The start must be the delimiter (or the closing one) from the first byte.
      const n = Math.min(buf.length, OPENING.length);
      let isOpening = true;
      let isClosing = true;
      for (let i = 0; i < Math.min(buf.length, CLOSING.length); i++) {
        if (i < n && buf[i] !== OPENING[i]) isOpening = false;
        if (buf[i] !== CLOSING[i]) isClosing = false;
      }
      if (!isOpening && !isClosing) throw new Error("live view: not a part");
      if (isClosing && !isOpening) return parts; // waiting for the rest of the closing line
      if (buf.length < OPENING.length) return parts;
      const headEnd = indexOfBytes(buf, HEAD_END, OPENING.length);
      if (headEnd < 0) {
        if (buf.length > HEAD_MAX) throw new Error("live view: part head too long");
        return parts;
      }
      const head = dec.decode(buf.subarray(OPENING.length, headEnd));
      const type = /^content-type:\s*([^\r\n;]+)/im.exec(head)?.[1]?.trim().toLowerCase();
      const length = Number(/^content-length:\s*(\d+)\s*$/im.exec(head)?.[1]);
      if (!Number.isInteger(length) || length < 0 || length > LIVE_PART_MAX_BYTES) {
        throw new Error("live view: bad part length");
      }
      const start = headEnd + HEAD_END.length;
      if (buf.length < start + length + 2) return parts;
      const body = buf.slice(start, start + length);
      this.buffer = buf.slice(start + length + 2);
      if (type === "image/jpeg") {
        if (!(body[0] === 0xff && body[1] === 0xd8 && body[2] === 0xff)) {
          throw new Error("live view: not a JPEG");
        }
        parts.push({ kind: "frame", data: body });
      } else if (type === "text/plain") {
        parts.push({ kind: "text", text: dec.decode(body) });
      } else {
        throw new Error("live view: unknown part type");
      }
    }
  }
}
