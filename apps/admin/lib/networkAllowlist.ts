/**
 * A workspace's site list (`network_allowlist`): the client's early HINT, mirroring the server's
 * rule (`backend/environments/network_allowlist.py`). Studio sends what the admin typed and shows
 * the server's canonical form after the save; nothing here decides what is stored. An entry is a host name (`portal.example.com`)
 * or a one-level wildcard (`*.example.com`): never a port, never an IP address. The server checks
 * again and stays the authority.
 */

/** The most sites one workspace's list may hold. */
export const ENVIRONMENT_MAX_SITES = 64;

/** What the server says to a port or an IP address. */
export const PUBLIC_SITES_ONLY_TEXT =
  "A workspace reaches public sites only: use a host name, without a port.";

const LABEL_RE = /^[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?$/;

/** The characters the two IDNA standards encode differently (the server refuses them). */
const IDNA_DEVIATIONS = "\u00df\u03c2\u200c\u200d";

export type SiteEntryCheck =
  | { entry: string; error?: undefined }
  | { entry?: undefined; error: string };

/** One typed entry: its canonical form (trimmed, lower-case, punycode), or why it is not one. */
export function checkSiteEntry(raw: string): SiteEntryCheck {
  const typed = raw.trim();
  if (!typed) return { error: "Enter a host name, or remove this row." };
  if (/[:[\]/@\s]/.test(typed)) return { error: PUBLIC_SITES_ONLY_TEXT };
  if (Array.from(typed).some((c) => IDNA_DEVIATIONS.includes(c))) {
    return {
      error:
        "This name has two internationalised forms (ß, a final sigma or a joiner): write it in its xn-- form.",
    };
  }
  const wildcard = typed.startsWith("*.");
  const body = wildcard ? typed.slice(2) : typed;
  if (!body || body.includes("*")) {
    return {
      error:
        "Use a host name like 'portal.example.com', or '*.example.com' for any one name in front.",
    };
  }
  let host = body.toLowerCase();
  if (Array.from(host).some((c) => c.charCodeAt(0) > 127)) {
    try {
      host = new URL(`http://${host}`).hostname;
    } catch {
      return { error: "Not a valid host name." };
    }
  }
  const labels = host.split(".");
  if (host.length > 253 || labels.some((l) => !LABEL_RE.test(l))) {
    return {
      error: "Not a valid host name: letters, digits, '-' and '_' in labels split by dots.",
    };
  }
  // An address, not a name: the last label of a name is never a number ("1.2.3.4", "0x7f.1").
  const last = labels[labels.length - 1];
  if (/^(?:\d+|0x[0-9a-f]*)$/.test(last)) return { error: PUBLIC_SITES_ONLY_TEXT };
  return { entry: wildcard ? `*.${host}` : host };
}
