/**
 * Pinned build-time files of an environment: the form's draft rows, the client
 * checks and the names shown for a file. The server is authoritative
 * (`backend/environments/build_files.py`, with migration 0189's CHECK behind it); the rules here
 * mirror it so the admin sees a problem as they type, with the same words the UX spec gives.
 */

/** Mirrors `ENVIRONMENT_MAX_FILES`. */
export const ENVIRONMENT_MAX_FILES = 32;
/** Mirrors `ENVIRONMENT_BUILD_FILE_ROOTS` and `ENVIRONMENT_BUILD_FILE_RESERVED_PATH`. */
export const ENVIRONMENT_FILE_ROOTS: readonly string[] = ["/opt/", "/usr/local/share/"];
export const ENVIRONMENT_FILE_RESERVED_PATH = "/opt/collhive";
const URL_MAX_CHARS = 2048;
const PATH_MAX_CHARS = 1024;

const SHA256_RE = /^[0-9a-f]{64}$/;
const PATH_RE = /^\/[A-Za-z0-9._+-]+(?:\/[A-Za-z0-9._+-]+)*$/;
const URL_CHARS_RE = /^[\x21-\x7e]+$/;
/** The address suffixes a file can be unpacked from, by the URL's path. */
const ARCHIVE_SUFFIXES = [".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2", ".tar", ".zip"];

export const FILE_ERROR_TEXT = {
  url: "Only https:// addresses.",
  sha256: "A SHA-256 is 64 hex characters.",
  path: "Put files under /opt/ or /usr/local/share/ (not /opt/collhive/).",
  duplicate: "Another file uses this path.",
} as const;

export interface FileDraft {
  key: string;
  url: string;
  sha256: string;
  path: string;
  unpack: boolean;
  /** With unpack: leading folders dropped from every member, 0 to 3. */
  stripComponents: number;
}

/** A file as the API carries it (`EnvironmentFile`). */
export interface FileBody {
  url: string;
  sha256: string;
  path: string;
  unpack: boolean;
  strip_components: number;
}

export const MAX_STRIP_COMPONENTS = 3;
/** The leading-folder counts the select offers (0 to `MAX_STRIP_COMPONENTS`). */
export const STRIP_CHOICES: readonly number[] = [0, 1, 2, 3];

let fileKeySeq = 0;
export function newFile(over: Partial<FileDraft> = {}): FileDraft {
  fileKeySeq += 1;
  return {
    key: `file-${fileKeySeq}`,
    url: "",
    sha256: "",
    path: "",
    unpack: false,
    stripComponents: 0,
    ...over,
  };
}

/** A stored file; the generated type marks the fields that have defaults as optional. */
export type StoredFile = Pick<FileBody, "url" | "sha256" | "path"> &
  Partial<Pick<FileBody, "unpack" | "strip_components">>;

export function fileDraftOf(f: StoredFile): FileDraft {
  return newFile({
    url: f.url,
    sha256: f.sha256,
    path: f.path,
    unpack: f.unpack ?? false,
    stripComponents: f.strip_components ?? 0,
  });
}

/** What is sent: trimmed (a pasted hash often carries a newline). */
export function fileBodyOf(f: FileDraft): FileBody {
  return {
    url: f.url.trim(),
    sha256: f.sha256.trim(),
    path: f.path.trim(),
    unpack: f.unpack,
    strip_components: f.unpack ? f.stripComponents : 0,
  };
}

/** The file's name for display: the last segment of the address's path, else its host. */
export function fileNameOf(url: string): string {
  try {
    const parsed = new URL(url);
    const last = parsed.pathname.replace(/\/+$/, "").split("/").pop() ?? "";
    return decodeURIComponent(last) || parsed.hostname || url;
  } catch {
    return url;
  }
}

export function fileHostOf(url: string): string {
  try {
    return new URL(url).hostname;
  } catch {
    return "";
  }
}

export function archiveSuffixOf(url: string): string | null {
  let path = url;
  try {
    path = new URL(url).pathname;
  } catch {
    // not an address: the suffix of the text itself
  }
  const lower = path.toLowerCase();
  return ARCHIVE_SUFFIXES.find((s) => lower.endsWith(s)) ?? null;
}

function privateIPv4(host: string): boolean {
  const m = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
  if (!m) return false;
  const [a, b] = [Number(m[1]), Number(m[2])];
  return (
    a === 0 ||
    a === 10 ||
    a === 127 ||
    (a === 169 && b === 254) ||
    (a === 172 && b >= 16 && b <= 31) ||
    (a === 192 && b === 168) ||
    (a === 100 && b >= 64 && b <= 127) ||
    a >= 224
  );
}

/** Why an address is refused, or null. The server's rules, in its words. */
export function fileUrlError(raw: string): string | null {
  const url = raw.trim();
  if (!url) return "Enter an https:// address.";
  if (url.length > URL_MAX_CHARS) return `At most ${URL_MAX_CHARS} characters.`;
  if (!URL_CHARS_RE.test(url) || url.includes("\\")) {
    return "Spaces, control characters and other characters outside plain ASCII are not allowed.";
  }
  if (!url.startsWith("https://")) return FILE_ERROR_TEXT.url;
  const authority = url.slice("https://".length).split(/[/?#]/, 1)[0];
  if (authority.includes("@")) {
    return "Leave out the user name and password: the address must be public.";
  }
  let host = "";
  try {
    host = new URL(url).hostname.toLowerCase();
  } catch {
    return "That address is not valid.";
  }
  if (!host) return "The address has no host.";
  if (url.includes("#")) return "Leave out the #fragment.";
  if (host === "localhost" || host.endsWith(".localhost") || privateIPv4(host)) {
    return "That is a private or local address.";
  }
  if (host.startsWith("[")) {
    const inner = host.slice(1, -1).toLowerCase();
    // An IPv4 address in an IPv6 literal (::ffff:a.b.c.d, or the hex pair WHATWG URLs normalise it
    // to) is judged as the IPv4 address: the server unwraps it the same way.
    const dotted = /^::ffff:(\d{1,3}(?:\.\d{1,3}){3})$/.exec(inner);
    const pair = /^::ffff:([0-9a-f]{1,4}):([0-9a-f]{1,4})$/.exec(inner);
    const mapped = dotted
      ? dotted[1]
      : pair
        ? [
            Number.parseInt(pair[1], 16) >> 8,
            Number.parseInt(pair[1], 16) & 255,
            Number.parseInt(pair[2], 16) >> 8,
            Number.parseInt(pair[2], 16) & 255,
          ].join(".")
        : null;
    if (mapped !== null) {
      return privateIPv4(mapped) ? "That is a private or local address." : null;
    }
    if (inner === "::" || inner === "::1" || /^f[cd]/.test(inner) || /^fe[89ab]/.test(inner)) {
      return "That is a private or local address.";
    }
  }
  return null;
}

export function fileShaError(raw: string): string | null {
  return SHA256_RE.test(raw.trim()) ? null : FILE_ERROR_TEXT.sha256;
}

export function filePathError(raw: string): string | null {
  const path = raw.trim();
  const reserved =
    path === ENVIRONMENT_FILE_RESERVED_PATH ||
    path.startsWith(`${ENVIRONMENT_FILE_RESERVED_PATH}/`);
  const underRoot = ENVIRONMENT_FILE_ROOTS.some(
    (r) => path.startsWith(r) && path.length > r.length
  );
  if (
    !path ||
    path.length > PATH_MAX_CHARS ||
    !PATH_RE.test(path) ||
    path.split("/").some((part) => part === "." || part === "..") ||
    reserved ||
    !underRoot
  ) {
    return FILE_ERROR_TEXT.path;
  }
  return null;
}

/** Every problem of the file rows, by path (`files[2].url`, `files` for the list). The same
 * rules as the server, all reported at once. */
export function validateFiles(files: FileDraft[]): Record<string, string> {
  const errors: Record<string, string> = {};
  if (files.length > ENVIRONMENT_MAX_FILES)
    errors.files = `At most ${ENVIRONMENT_MAX_FILES} files.`;
  files.forEach((f, i) => {
    const url = fileUrlError(f.url);
    const sha = fileShaError(f.sha256);
    const path = filePathError(f.path);
    if (url) errors[`files[${i}].url`] = url;
    else if (f.unpack && !archiveSuffixOf(f.url.trim())) {
      errors[`files[${i}].url`] =
        "Unpack needs an address ending in .zip, .tar, .tar.gz, .tgz, .tar.xz, .txz or .tar.bz2.";
    }
    if (sha) errors[`files[${i}].sha256`] = sha;
    if (path) errors[`files[${i}].path`] = path;
  });
  // Entries are applied in order: a later one may sit inside an earlier archive's folder, never
  // the other way round, and nothing sits inside a plain file.
  const paths = files.map((f) => f.path.trim());
  // The same download twice, by address or by content, is refused on the later row's address.
  files.forEach((f, i) => {
    if (errors[`files[${i}].url`]) return;
    for (let j = 0; j < i; j += 1) {
      if (files[j].url.trim() === f.url.trim()) {
        errors[`files[${i}].url`] = "Another file already uses this address.";
        break;
      }
      if (files[j].sha256.trim() === f.sha256.trim() && !errors[`files[${i}].sha256`]) {
        errors[`files[${i}].url`] = "Another file already has this SHA-256.";
        break;
      }
    }
  });
  files.forEach((_f, i) => {
    if (errors[`files[${i}].path`]) return;
    const mine = paths[i];
    for (let j = 0; j < i; j += 1) {
      const other = paths[j];
      if (other === mine) errors[`files[${i}].path`] = FILE_ERROR_TEXT.duplicate;
      else if (mine.startsWith(`${other}/`) && !files[j].unpack)
        errors[`files[${i}].path`] = "This path is inside another file.";
      else if (other.startsWith(`${mine}/`))
        errors[`files[${i}].path`] = "An earlier file is inside this path: list this one first.";
      if (errors[`files[${i}].path`]) break;
    }
  });
  return errors;
}

/** "3.4 MiB" for a build's downloaded size. */
export function downloadSizeLabel(bytes: number): string {
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(2)} GiB`;
  if (bytes >= 1024 ** 2)
    return `${(bytes / 1024 ** 2).toFixed(bytes < 10 * 1024 ** 2 ? 1 : 0)} MiB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(bytes < 10 * 1024 ? 1 : 0)} KiB`;
  return `${bytes} B`;
}
