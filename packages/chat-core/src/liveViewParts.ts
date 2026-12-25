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

const HEAD_END = enc.encode("\r\n\r\n");
const CLOSING = enc.encode(`${DELIMITER}--`);
const OPENING = enc.encode(`${DELIMITER}\r\n`);

function indexOfBytes(hay: Uint8Array, needle: Uint8Array, from = 0): number {
  outer: for (let i = from; i <= hay.length - needle.length; i++) {
    for (let j = 0; j < needle.length; j++) if (hay[i + j] !== needle[j]) continue outer;
    return i;
  }
  return -1;
}

/**
 * Reads the body in whole parts. The bytes of a part are copied ONCE: chunks are kept as they
 * arrived (a list with a running length), only the small part head is peeked at, and a part's
 * body is assembled when its last byte is in. Re-joining the buffer for every chunk would cost
 * the square of a frame's size over its chunk size (a 2 MiB frame in 16 KiB chunks).
 */
export class LivePartReader {
  private chunks: Uint8Array[] = [];
  private total = 0;
  private pending: { kind: "frame" | "text"; length: number } | null = null;
  private done = false;
  /** Bytes copied while reading (a diagnostic: it stays near the bytes fed in). */
  copied = 0;

  /** True once the closing delimiter was read. */
  get ended(): boolean {
    return this.done;
  }

  /** A copy of the first `n` buffered bytes (n is small: the part head). */
  private peek(n: number): Uint8Array {
    const out = new Uint8Array(Math.min(n, this.total));
    let at = 0;
    for (const c of this.chunks) {
      if (at >= out.length) break;
      const piece = c.subarray(0, out.length - at);
      out.set(piece, at);
      at += piece.length;
    }
    this.copied += out.length;
    return out;
  }

  /** Drop the first `n` buffered bytes without copying them. */
  private skip(n: number): void {
    this.total -= n;
    while (n > 0) {
      const first = this.chunks[0];
      if (first.length <= n) {
        n -= first.length;
        this.chunks.shift();
      } else {
        this.chunks[0] = first.subarray(n);
        n = 0;
      }
    }
  }

  /** The first `n` buffered bytes, copied once into one array, and consumed. */
  private take(n: number): Uint8Array {
    const out = new Uint8Array(n);
    let at = 0;
    for (const c of this.chunks) {
      if (at >= n) break;
      const piece = c.subarray(0, n - at);
      out.set(piece, at);
      at += piece.length;
    }
    this.copied += n;
    this.skip(n);
    return out;
  }

  /** Feed bytes; returns the parts now whole. Throws on a malformed body. */
  feed(chunk: Uint8Array): LivePart[] {
    if (this.done || chunk.length === 0) return [];
    this.chunks.push(chunk);
    this.total += chunk.length;
    const parts: LivePart[] = [];
    for (;;) {
      if (this.pending) {
        const { kind, length } = this.pending;
        if (this.total < length + 2) return parts;
        const body = this.take(length);
        this.skip(2);
        this.pending = null;
        if (kind === "frame") {
          if (!(body[0] === 0xff && body[1] === 0xd8 && body[2] === 0xff)) {
            throw new Error("live view: not a JPEG");
          }
          parts.push({ kind: "frame", data: body });
        } else {
          parts.push({ kind: "text", text: dec.decode(body) });
        }
        continue;
      }
      if (this.total === 0) return parts;
      const buf = this.peek(HEAD_MAX + OPENING.length + HEAD_END.length);
      if (
        buf.length >= CLOSING.length &&
        indexOfBytes(buf.subarray(0, CLOSING.length), CLOSING) === 0
      ) {
        this.done = true;
        this.chunks = [];
        this.total = 0;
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
        if (this.total > HEAD_MAX) throw new Error("live view: part head too long");
        return parts;
      }
      const head = dec.decode(buf.subarray(OPENING.length, headEnd));
      const type = /^content-type:\s*([^\r\n;]+)/im.exec(head)?.[1]?.trim().toLowerCase();
      const length = Number(/^content-length:\s*(\d+)\s*$/im.exec(head)?.[1]);
      if (!Number.isInteger(length) || length < 0 || length > LIVE_PART_MAX_BYTES) {
        throw new Error("live view: bad part length");
      }
      if (type !== "image/jpeg" && type !== "text/plain") {
        throw new Error("live view: unknown part type");
      }
      this.skip(headEnd + HEAD_END.length);
      this.pending = { kind: type === "image/jpeg" ? "frame" : "text", length };
    }
  }
}
