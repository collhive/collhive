/**
 * Generates a locally-unique, RFC-4122-v4-shaped UUID string, preferring
 * `crypto.randomUUID()` when available and cascading through progressively
 * weaker fallbacks so every tier still returns a real UUID.
 *
 * The return value MUST always be UUID-shaped, not merely "unique enough for
 * a React key" — some call sites (the automation composer's draft
 * step/edge ids in `packages/chat-ui`'s `useAutomationDraft.ts` /
 * `automationBoardLogic.ts`) send this id to the server on Save, where
 * `backend/schemas/automations.py`'s `GraphStepIn.id` / `GraphEdgeIn.id` are
 * Pydantic `UUID` fields — a non-UUID string like `t-lx8k2-a9df3k` gets
 * rejected with a 422. So this helper cannot fall back to an arbitrary
 * "collision-resistant" string; every tier below constructs a real v4 UUID.
 * Do not "simplify" this back to a bare `crypto.randomUUID()` call, or loosen
 * the fallback to a non-UUID shape — both would silently break the composer
 * save path the moment `crypto.randomUUID` is unavailable.
 *
 * Three tiers, each covering a real gap the one above it doesn't:
 *
 *   1. `crypto.randomUUID()` — the normal path. Missing in two real,
 *      currently-supported cases: React Native/Hermes (no Web Crypto global
 *      at all), and a plain-HTTP CollHive deployment (Web Crypto's
 *      `randomUUID`/`subtle` are gated to a secure context — `https://` or
 *      `localhost` — so `randomUUID` is `undefined` on `http://`; see
 *      DEPLOYMENT.md's "Internal / no public DNS" section). Calling it on an
 *      unsupported browser throws `TypeError: crypto.randomUUID is not a
 *      function`.
 *   2. `crypto.getRandomValues()` — NOT secure-context-gated (unlike
 *      `randomUUID`/`subtle`), so this tier still fires on the plain-HTTP
 *      case above: fills 16 random bytes, sets the RFC-4122 version/variant
 *      bits, and hex-formats them as a v4 UUID. Still cryptographically
 *      random.
 *   3. `Math.random()` — the last resort for RN/Hermes (no Web Crypto global
 *      whatsoever, so neither tier 1 nor 2 exists). NOT cryptographically
 *      random — fine here because every consumer treats this purely as an
 *      opaque, structurally-valid identifier (a React key / a draft
 *      step-or-edge id / a turn-correlation id), never as a security token —
 *      but it must still be UUID-shaped for the reason above.
 */
export function newId(): string {
  // NOTE: call randomUUID/getRandomValues as a METHOD on `crypto` — do NOT
  // extract either into a local (`const f = crypto.randomUUID; f()`). Web
  // Crypto methods are bound to the `Crypto` receiver, so a detached call
  // throws `TypeError: Value of "this" must be of type Crypto` in Node and
  // `TypeError: Illegal invocation` in browsers — i.e. it would break the
  // ordinary HTTPS path, which is exactly what this helper exists to
  // preserve.
  const webCrypto = (globalThis as { crypto?: Crypto }).crypto;

  const viaRandomUUID = webCrypto?.randomUUID?.();
  if (viaRandomUUID) return viaRandomUUID;

  if (webCrypto?.getRandomValues) {
    const bytes = webCrypto.getRandomValues(new Uint8Array(16));
    return bytesToV4Uuid(bytes);
  }

  const bytes = new Uint8Array(16);
  for (let i = 0; i < 16; i++) {
    bytes[i] = Math.floor(Math.random() * 256);
  }
  return bytesToV4Uuid(bytes);
}

/** Stamps the RFC-4122 version-4/variant bits and hex-formats as 8-4-4-4-12. */
function bytesToV4Uuid(bytes: Uint8Array): string {
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;

  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}
