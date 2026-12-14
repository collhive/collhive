import { describe, expect, it } from "vitest";
import {
  archiveSuffixOf,
  downloadSizeLabel,
  fileBodyOf,
  fileHostOf,
  fileNameOf,
  fileUrlError,
  newFile,
  validateFiles,
} from "@/lib/environmentFiles";

const SHA = "a".repeat(64);
let counter = 0;
/** A good row; each call has its own hash (the same download twice is refused). */
const good = (over = {}) => {
  counter += 1;
  return newFile({
    url: "https://example.com/a.bin",
    sha256: counter.toString(16).padStart(64, "0"),
    path: "/opt/a.bin",
    ...over,
  });
};

describe("environment file checks", () => {
  it("accepts a good list, a colon in the path included", () => {
    const url = `https://extensions.blender.org/download/sha256:${SHA}/add-on-x-v1.zip`;
    expect(
      validateFiles([good(), good({ url, path: "/opt/x", unpack: true, sha256: "b".repeat(64) })])
    ).toEqual({});
    expect(archiveSuffixOf(url)).toBe(".zip");
  });

  it.each([
    ["http://example.com/a", "Only https:// addresses."],
    ["https://user:pw@example.com/a", "Leave out the user name and password"],
    ["https://10.0.0.5/a", "private or local"],
    ["https://127.0.0.1/a", "private or local"],
    ["https://localhost/a", "private or local"],
    ["https://[::1]/a", "private or local"],
    ["https://example.com/a b", "Spaces"],
    ["", "Enter an https:// address."],
  ])("refuses the address %s", (url, text) => {
    expect(fileUrlError(url)).toContain(text);
  });

  it("uses the server's words for a hash and a path", () => {
    const errors = validateFiles([good({ sha256: "xyz", path: "/etc/x" })]);
    expect(errors["files[0].sha256"]).toBe("A SHA-256 is 64 hex characters.");
    expect(errors["files[0].path"]).toBe(
      "Put files under /opt/ or /usr/local/share/ (not /opt/collhive/)."
    );
    expect(validateFiles([good({ path: "/opt/collhive/x" })])["files[0].path"]).toContain(
      "not /opt/collhive"
    );
  });

  it("applies files in order: later inside an earlier archive, never the reverse", () => {
    const release = good({
      url: "https://e.com/r.tar.xz",
      path: "/opt/blender",
      unpack: true,
      stripComponents: 1,
    });
    const ext = good({ url: "https://e.com/x.zip", path: "/opt/blender/5.2/x", unpack: true });
    expect(validateFiles([release, ext])).toEqual({});
    expect(validateFiles([ext, release])["files[1].path"]).toContain("list this one first");
    expect(validateFiles([good(), good()])["files[1].path"]).toBe("Another file uses this path.");
    expect(
      validateFiles([good({ path: "/opt/p" }), good({ path: "/opt/p/q" })])["files[1].path"]
    ).toBe("This path is inside another file.");
  });

  it("judges an IPv4 address inside an IPv6 literal as the server does", () => {
    expect(fileUrlError("https://[::ffff:8.8.8.8]/a")).toBeNull();
    expect(fileUrlError("https://[::ffff:808:808]/a")).toBeNull();
    expect(fileUrlError("https://[::ffff:127.0.0.1]/a")).toContain("private or local");
    expect(fileUrlError("https://[::ffff:7f00:1]/a")).toContain("private or local");
    expect(fileUrlError("https://[::ffff:10.0.0.1]/a")).toContain("private or local");
  });

  it("refuses the same download twice, by address or by hash", () => {
    const a = good();
    expect(
      validateFiles([a, good({ path: "/opt/b", url: a.url, sha256: "c".repeat(64) })])[
        "files[1].url"
      ]
    ).toBe("Another file already uses this address.");
    expect(
      validateFiles([
        a,
        good({ path: "/opt/b", url: "https://e.com/other.bin", sha256: a.sha256 }),
      ])["files[1].url"]
    ).toBe("Another file already has this SHA-256.");
  });

  it("needs an archive suffix to unpack and caps the list at 32", () => {
    expect(validateFiles([good({ unpack: true })])["files[0].url"]).toContain("Unpack needs");
    const many = Array.from({ length: 33 }, (_, i) => good({ path: `/opt/f${i}` }));
    expect(validateFiles(many).files).toBe("At most 32 files.");
  });

  it("sends trimmed values and no strip without unpack", () => {
    expect(fileBodyOf(good({ sha256: ` ${SHA}\n`, stripComponents: 2 }))).toEqual({
      url: "https://example.com/a.bin",
      sha256: SHA,
      path: "/opt/a.bin",
      unpack: false,
      strip_components: 0,
    });
    expect(
      fileBodyOf(good({ url: "https://e.com/a.zip", unpack: true, stripComponents: 2 }))
        .strip_components
    ).toBe(2);
  });

  it("names a file and sizes a download", () => {
    expect(fileNameOf("https://download.blender.org/release/b-4.5.tar.xz?x=1")).toBe(
      "b-4.5.tar.xz"
    );
    expect(fileHostOf("https://download.blender.org/a")).toBe("download.blender.org");
    expect(downloadSizeLabel(345_000_000)).toBe("329 MiB");
    expect(downloadSizeLabel(2048)).toBe("2.0 KiB");
  });
});

describe("underscores in a path", () => {
  it("are accepted, as the server does", () => {
    for (const name of ["bool_tool", "extra_curve_objectes", "add_camera_rigs"]) {
      const path = `/opt/blender/5.2/extensions/system/${name}`;
      expect(
        validateFiles([
          newFile({ url: "https://e.com/x.zip", sha256: "a".repeat(64), path, unpack: true }),
        ])
      ).toEqual({});
    }
  });
});
