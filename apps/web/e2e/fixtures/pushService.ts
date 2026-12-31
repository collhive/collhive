import { createDecipheriv, createECDH, type ECDH, hkdfSync, randomBytes } from "node:crypto";
import { createServer, type IncomingMessage, type Server } from "node:http";
import type { AddressInfo } from "node:net";

/**
 * A browser's push service, as the backend sees it: an HTTP endpoint that takes the encrypted
 * notification POSTed to a subscription's address. It also plays the browser: it holds the
 * subscription's key pair and auth secret and decrypts what arrives (RFC 8291, aes128gcm), so a
 * spec reads the notification exactly as the service worker would.
 *
 * The backend posts to an `http://127.0.0.1` address only when it runs with
 * `PUSH_ALLOW_LOCAL_ENDPOINTS=true` in a development environment (which `make e2e-up` is).
 */
export interface ReceivedPush {
  path: string;
  headers: IncomingMessage["headers"];
  body: Buffer;
  /** The notification the worker would show: the decrypted JSON payload. */
  payload: { title: string; body: string; tag: string; data: { url: string } };
}

export interface PushService {
  endpoint: string;
  p256dh: string;
  auth: string;
  received: ReceivedPush[];
  /** What the next pushes are answered with (201 accepted; 410 means the subscription is gone). */
  respondWith(status: number): void;
  close(): Promise<void>;
}

const b64url = (buf: Buffer) => buf.toString("base64url");

function decrypt(body: Buffer, ua: ECDH, auth: Buffer): ReceivedPush["payload"] {
  const salt = body.subarray(0, 16);
  const idLength = body[20];
  const senderPublic = body.subarray(21, 21 + idLength);
  const ciphertext = body.subarray(21 + idLength);
  const secret = ua.computeSecret(senderPublic);
  const prkKey = Buffer.from(
    hkdfSync(
      "sha256",
      secret,
      auth,
      Buffer.concat([Buffer.from("WebPush: info\0"), ua.getPublicKey(), senderPublic]),
      32
    )
  );
  const key = Buffer.from(
    hkdfSync("sha256", prkKey, salt, Buffer.from("Content-Encoding: aes128gcm\0"), 16)
  );
  const nonce = Buffer.from(
    hkdfSync("sha256", prkKey, salt, Buffer.from("Content-Encoding: nonce\0"), 12)
  );
  const decipher = createDecipheriv("aes-128-gcm", key, nonce);
  decipher.setAuthTag(ciphertext.subarray(ciphertext.length - 16));
  const padded = Buffer.concat([
    decipher.update(ciphertext.subarray(0, ciphertext.length - 16)),
    decipher.final(),
  ]);
  // The last record ends with the 0x02 delimiter and optional zero padding.
  let end = padded.length;
  while (end > 0 && padded[end - 1] === 0) end -= 1;
  if (padded[end - 1] !== 2) throw new Error("push payload has no delimiter");
  return JSON.parse(padded.subarray(0, end - 1).toString("utf-8"));
}

export async function startPushService(): Promise<PushService> {
  const ua = createECDH("prime256v1");
  ua.generateKeys();
  const auth = randomBytes(16);
  const received: ReceivedPush[] = [];
  let status = 201;
  const server: Server = createServer((req, res) => {
    const chunks: Buffer[] = [];
    req.on("data", (c: Buffer) => chunks.push(c));
    req.on("end", () => {
      const body = Buffer.concat(chunks);
      if (status === 201) {
        try {
          received.push({
            path: req.url ?? "",
            headers: req.headers,
            body,
            payload: decrypt(body, ua, auth),
          });
        } catch (error) {
          console.error("could not read a push:", error);
        }
      }
      res.statusCode = status;
      res.end();
    });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as AddressInfo;
  return {
    endpoint: `http://127.0.0.1:${port}/push/${randomBytes(12).toString("hex")}`,
    p256dh: b64url(ua.getPublicKey()),
    auth: b64url(auth),
    received,
    respondWith: (next) => {
      status = next;
    },
    close: () => new Promise<void>((resolve) => server.close(() => resolve())),
  };
}
