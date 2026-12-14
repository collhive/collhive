import { describe, expect, it } from "vitest";
import { revision, service, tool } from "@/app/admin/tools/services/testSupport";
import {
  attachmentToken,
  authChangeRemovesCredentials,
  diffLineKind,
  emptyNewService,
  fileParametersOf,
  lineOf,
  lineRange,
  networkEntries,
  networkLineError,
  normalizeSecretName,
  OUTCOME_TEXT,
  parametersOf,
  parseArguments,
  publishCheck,
  refusalOf,
  SECRET_NAME_RE,
  STARTER_SOURCE,
  secretNameError,
  secretValueError,
  serviceAuthDraftOf,
  serviceAuthPatchOf,
  serviceErrorText,
  servicePackagesDraftOf,
  servicePackagesPatchOf,
  serviceRefusalOf,
  serviceSettingsDraftOf,
  serviceSettingsPatchOf,
  skeletonArguments,
  toolChanges,
  validateNewService,
  validateServiceAuth,
  validateServiceSettings,
} from "@/lib/services";

// biome-ignore lint/suspicious/noExplicitAny: fixtures are loose JSON
const svc = (over: Record<string, unknown> = {}) => service(over) as any;

describe("lineOf and lineRange", () => {
  it("takes the LAST (line N) a message names (an earlier one may be quoted text)", () => {
    expect(lineOf("tool 'a': description quotes (line 3) (line 17)")).toBe(17);
  });

  it("reads the line an error names", () => {
    expect(lineOf("SyntaxError (line 2): invalid syntax")).toBe(2);
    expect(lineOf("tool 'x': input_schema: bad (line 14)")).toBe(14);
    expect(lineOf("no line here")).toBeNull();
    expect(lineOf(null)).toBeNull();
    expect(lineOf("(line 0)")).toBeNull();
  });

  it("gives the offsets of a line, without its newline", () => {
    const src = "ab\ncde\n\nf";
    expect(lineRange(src, 1)).toEqual([0, 2]);
    expect(lineRange(src, 2)).toEqual([3, 6]);
    expect(lineRange(src, 3)).toEqual([7, 7]);
    expect(lineRange(src, 4)).toEqual([8, 9]);
    expect(lineRange(src, 5)).toBeNull();
    expect(lineRange(src, 0)).toBeNull();
  });
});

describe("refusals", () => {
  const e422 = (detail: unknown) => ({ status: 422, detail });

  it("places a ServiceRefusal under its field, or under _form when it names none", () => {
    expect(
      serviceRefusalOf(e422({ code: "base_image_invalid", field: "base_image", message: "no" }))
    ).toEqual({ base_image: "no" });
    expect(
      serviceRefusalOf(e422({ code: "revision_not_succeeded", field: null, message: "failed" }))
    ).toEqual({ _form: "failed" });
  });

  it("does not recognise another 422 or an unknown code", () => {
    expect(serviceRefusalOf(e422([{ msg: "x" }]))).toBeNull();
    expect(refusalOf(e422({ code: "mystery", field: "x", message: "m" }))).toBeNull();
    expect(refusalOf({ status: 409, detail: "x" })).toBeNull();
    expect(refusalOf(null)).toBeNull();
  });

  it("words any failure for the page", () => {
    expect(
      serviceErrorText(e422({ code: "source_too_large", field: "source", message: "Too big" }), "f")
    ).toBe("Too big");
    expect(serviceErrorText(e422([{ msg: "x" }]), "f")).toMatch(/could not accept/);
    expect(serviceErrorText({ status: 409, detail: "Already published" }, "f")).toBe(
      "Already published"
    );
    expect(serviceErrorText(new Error(""), "fallback")).toBe("fallback");
  });
});

describe("new service", () => {
  it("starts from the Python starter, which uses the collhive decorator and the context", () => {
    const d = emptyNewService();
    expect(d.runtime).toBe("python");
    expect(d.source).toBe(STARTER_SOURCE.python);
    expect(STARTER_SOURCE.python).toContain("from collhive import tool");
    expect(STARTER_SOURCE.python).toContain("context.user");
    expect(STARTER_SOURCE.python).toContain("context.secrets");
    expect(STARTER_SOURCE.python).toContain("context.log");
    expect(STARTER_SOURCE.node).toContain("import { tool");
    expect(STARTER_SOURCE.node).toContain('from "collhive"');
    expect(STARTER_SOURCE.node).toContain("context.log");
  });

  it("needs a name and a code that fits", () => {
    expect(validateNewService({ ...emptyNewService(), displayName: "  " })).toHaveProperty(
      "display_name"
    );
    expect(validateNewService({ ...emptyNewService(), displayName: "A" })).toEqual({});
    expect(
      validateNewService({ ...emptyNewService(), displayName: "A", source: "x".repeat(300_000) })
    ).toHaveProperty("source");
  });
});

describe("settings draft", () => {
  it("mirrors the server's ranges", () => {
    const d = serviceSettingsDraftOf(svc());
    expect(validateServiceSettings(d)).toEqual({});
    expect(validateServiceSettings({ ...d, callTimeout: "0" })).toHaveProperty(
      "call_timeout_seconds"
    );
    expect(validateServiceSettings({ ...d, callTimeout: "601" })).toHaveProperty(
      "call_timeout_seconds"
    );
    expect(validateServiceSettings({ ...d, maxConcurrent: "65" })).toHaveProperty(
      "max_concurrent_calls"
    );
    expect(validateServiceSettings({ ...d, idleTimeout: "59" })).toHaveProperty(
      "idle_timeout_seconds"
    );
    expect(validateServiceSettings({ ...d, maxLifetime: "299" })).toHaveProperty(
      "max_lifetime_seconds"
    );
    expect(validateServiceSettings({ ...d, maxLifetime: "abc" })).toHaveProperty(
      "max_lifetime_seconds"
    );
    expect(
      validateServiceSettings({ ...d, idleTimeout: "900", maxLifetime: "600" })
    ).toHaveProperty("idle_timeout_seconds");
    expect(validateServiceSettings({ ...d, displayName: " " })).toHaveProperty("display_name");
  });

  it("sends only what changed", () => {
    const stored = svc();
    const d = serviceSettingsDraftOf(stored);
    expect(serviceSettingsPatchOf(d, stored)).toEqual({});
    expect(
      serviceSettingsPatchOf(
        { ...d, enabled: false, callTimeout: "30", displayName: " New " },
        stored
      )
    ).toEqual({ enabled: false, call_timeout_seconds: 30, display_name: "New" });
  });

  it("sends the CPUs only when changed: a number when set, null when cleared", () => {
    const stored = svc({ cpus: 3 });
    const d = serviceSettingsDraftOf(stored);
    expect(d.cpus).toBe("3");
    expect(serviceSettingsPatchOf(d, stored)).toEqual({});
    expect(serviceSettingsPatchOf({ ...d, cpus: "6" }, stored)).toEqual({ cpus: 6 });
    expect(serviceSettingsPatchOf({ ...d, cpus: "" }, stored)).toEqual({ cpus: null });
    const plain = svc();
    expect(serviceSettingsDraftOf(plain).cpus).toBe("");
    expect(serviceSettingsPatchOf(serviceSettingsDraftOf(plain), plain)).toEqual({});
    expect(
      validateServiceSettings({ ...serviceSettingsDraftOf(plain), cpus: "1.5" })
    ).toHaveProperty("cpus");
  });
});

describe("lifecycle settings", () => {
  const mcp = () => svc({ lifecycle: "per_user", lifecycle_options: ["per_call", "per_user"] });

  it("reads the stored lifecycle and the limits of a kept process", () => {
    const d = serviceSettingsDraftOf(mcp());
    expect(d).toMatchObject({
      lifecycle: "per_user",
      sessionIdle: "600",
      sessionLifetime: "3600",
      maxWarm: "5",
    });
    expect(serviceSettingsDraftOf(svc()).lifecycle).toBe("per_call");
  });

  it("mirrors the server's ranges, idle within lifetime and the memory rule", () => {
    const d = serviceSettingsDraftOf(mcp());
    expect(validateServiceSettings(d)).toEqual({});
    expect(validateServiceSettings({ ...d, sessionIdle: "59" })).toHaveProperty(
      "session_idle_seconds"
    );
    expect(validateServiceSettings({ ...d, sessionLifetime: "299" })).toHaveProperty(
      "session_max_lifetime_seconds"
    );
    expect(
      validateServiceSettings({ ...d, sessionIdle: "4000", sessionLifetime: "3600" })
    ).toHaveProperty("session_idle_seconds");
    expect(validateServiceSettings({ ...d, maxWarm: "0" })).toHaveProperty("max_warm_sessions");
    expect(validateServiceSettings({ ...d, maxWarm: "65" })).toHaveProperty("max_warm_sessions");
    // 2048 MiB carry 5 kept processes: 6 is judged only when processes are kept.
    expect(validateServiceSettings({ ...d, maxWarm: "6" })).toHaveProperty("max_warm_sessions");
    expect(validateServiceSettings({ ...d, lifecycle: "per_call", maxWarm: "6" })).toEqual({});
    expect(validateServiceSettings({ ...d, maxWarm: "6", memory: "4096" })).toEqual({});
  });

  it("sends only the lifecycle settings that changed", () => {
    const stored = mcp();
    const d = serviceSettingsDraftOf(stored);
    expect(serviceSettingsPatchOf(d, stored)).toEqual({});
    expect(
      serviceSettingsPatchOf(
        { ...d, lifecycle: "per_call", sessionIdle: "120", maxWarm: "3" },
        stored
      )
    ).toEqual({ lifecycle: "per_call", session_idle_seconds: 120, max_warm_sessions: 3 });
  });
});

describe("packages draft", () => {
  it("sends only the changed lists, blank rows left out, the language's own list", () => {
    const stored = svc({ packages: ["curl"], pip_packages: ["requests"] });
    const d = servicePackagesDraftOf(stored);
    expect(servicePackagesPatchOf(d, stored)).toEqual({});
    const changed = {
      ...d,
      packages: [...d.packages, { key: "k", value: "  " }],
      specs: [...d.specs, { key: "k2", value: "httpx==0.27" }],
      allowInstallScripts: true,
    };
    expect(servicePackagesPatchOf(changed, stored)).toEqual({
      pip_packages: ["requests", "httpx==0.27"],
      allow_install_scripts: true,
    });
    const node = svc({ runtime: "node", npm_packages: ["lodash"] });
    const nd = servicePackagesDraftOf(node);
    expect(servicePackagesPatchOf({ ...nd, specs: [] }, node)).toEqual({ npm_packages: [] });
  });
});

describe("network allowlist", () => {
  it("keeps the textarea line of each entry, skipping blank lines", () => {
    expect(networkEntries("a.com\n\n  b.com:8443 \r\n")).toEqual([
      { line: 1, entry: "a.com" },
      { line: 3, entry: "b.com:8443" },
    ]);
  });

  it("names the textarea line the server's entry index refers to", () => {
    const text = "a.com\n\nbad entry";
    const e = {
      status: 422,
      detail: {
        code: "network_allowlist_invalid",
        field: "network_allowlist[1]",
        message: "Not a host",
      },
    };
    expect(networkLineError(e, text)).toBe("Line 3: Not a host");
    expect(
      networkLineError(
        {
          status: 422,
          detail: {
            code: "too_many_network_allowlist_entries",
            field: "network_allowlist",
            message: "Too many",
          },
        },
        text
      )
    ).toBe("Too many");
    expect(networkLineError({ status: 500 }, text)).toBeNull();
  });
});

describe("auth draft", () => {
  it("builds the patch for each mode", () => {
    const stored = svc();
    const d = serviceAuthDraftOf(stored);
    expect(serviceAuthPatchOf(d)).toEqual({ auth_type: "none" });
    expect(
      serviceAuthPatchOf({ ...d, mode: "static_api_key", scheme: "header", header: " X-Key " })
    ).toEqual({
      auth_type: "static_api_key",
      credential_scope: "per_user",
      credential_scheme: "header",
      credential_header: "X-Key",
    });
    expect(serviceAuthPatchOf({ ...d, mode: "static_api_key", scheme: "basic" })).toMatchObject({
      credential_scheme: "basic",
      credential_header: "Authorization",
    });
    const oauth = serviceAuthPatchOf({
      ...d,
      mode: "oauth",
      authorizeUrl: "https://a/authorize",
      tokenUrl: "https://a/token",
      clientId: "cid",
      clientSecret: "",
      scopes: "read\nwrite",
    });
    expect(oauth).toEqual({
      auth_type: "oauth",
      oauth_authorize_url: "https://a/authorize",
      oauth_token_url: "https://a/token",
      oauth_client_id: "cid",
      oauth_scopes: ["read", "write"],
    });
    expect(serviceAuthPatchOf({ ...d, mode: "oauth", clientSecret: "s" })).toHaveProperty(
      "oauth_client_secret",
      "s"
    );
  });

  it("requires the OAuth fields, the secret only while none is stored", () => {
    const stored = svc();
    const d = { ...serviceAuthDraftOf(stored), mode: "oauth" as const };
    expect(Object.keys(validateServiceAuth(d, stored)).sort()).toEqual([
      "oauth_authorize_url",
      "oauth_client_id",
      "oauth_client_secret",
      "oauth_token_url",
    ]);
    const withSecret = svc({ has_oauth_client_secret: true });
    expect(
      validateServiceAuth({ ...d, authorizeUrl: "a", tokenUrl: "b", clientId: "c" }, withSecret)
    ).toEqual({});
    expect(
      validateServiceAuth({ ...d, mode: "static_api_key", scheme: "header", header: " " }, stored)
    ).toHaveProperty("credential_header");
  });

  it("knows when a save removes the employees' credentials", () => {
    const none = svc();
    expect(authChangeRemovesCredentials({ ...serviceAuthDraftOf(none), mode: "oauth" }, none)).toBe(
      false
    );
    const stored = svc({ auth_type: "static_api_key" });
    const d = serviceAuthDraftOf(stored);
    expect(authChangeRemovesCredentials(d, stored)).toBe(false);
    expect(authChangeRemovesCredentials({ ...d, mode: "none" }, stored)).toBe(true);
    const oauth = svc({
      auth_type: "oauth",
      oauth_token_url: "https://a/t",
      oauth_scopes: ["a", "b"],
    });
    const od = serviceAuthDraftOf(oauth);
    expect(authChangeRemovesCredentials(od, oauth)).toBe(false);
    expect(authChangeRemovesCredentials({ ...od, scopes: "b a" }, oauth)).toBe(false);
    expect(authChangeRemovesCredentials({ ...od, tokenUrl: "https://a/other" }, oauth)).toBe(true);
  });
});

describe("publishing", () => {
  it("allows a succeeded version that is not the published one", () => {
    expect(publishCheck(svc()).ok).toBe(true);
  });

  it("explains why not", () => {
    expect(publishCheck(svc({ draft_revision: null })).reason).toMatch(/no version/);
    const published = svc({ draft_revision: revision() });
    expect(publishCheck(published).reason).toBe("Version 1 is already published.");
    expect(
      publishCheck(svc({ draft_revision: revision({ id: "r3", number: 3, status: "running" }) }))
        .reason
    ).toMatch(/still being extracted/);
    expect(
      publishCheck(svc({ draft_revision: revision({ id: "r3", number: 3, status: "failed" }) }))
        .reason
    ).toMatch(/failed/);
  });

  it("compares tools by name and content", () => {
    const a = tool({ name: "a" });
    const b = tool({ name: "b" });
    const a2 = tool({ name: "a", description: "changed" });
    expect(toolChanges([a, b], [a])).toEqual({ added: ["b"], removed: [], changed: [] });
    expect(toolChanges([a2], [a, b])).toEqual({ added: [], removed: ["b"], changed: ["a"] });
  });
});

describe("Try it arguments", () => {
  it("builds a skeleton: required first, defaults, first enum value, strings empty", () => {
    const schema = {
      type: "object",
      properties: {
        limit: { type: "integer", default: 5 },
        q: { type: "string" },
        mode: { type: "string", enum: ["fast", "best"] },
        flag: { type: "boolean" },
        unused: { type: "string", default: "x" },
        count: { type: "integer", minimum: 1 },
      },
      required: ["q", "mode", "count"],
    };
    const out = skeletonArguments(schema);
    expect(Object.keys(out)).toEqual(["q", "mode", "count", "limit", "unused"]);
    expect(out).toEqual({ q: "", mode: "fast", count: 1, limit: 5, unused: "x" });
    expect(skeletonArguments(null)).toEqual({});
    expect(skeletonArguments({ type: "object" })).toEqual({});
  });

  it("leaves file parameters out of the skeleton and lists them with their requirement", () => {
    const schema = {
      type: "object",
      properties: {
        file: { type: "string", description: "The file.", "x-collhive-attachment": true },
        extra: { type: "string", "x-collhive-attachment": true },
        folder: { type: "string", default: "/in" },
        notes: { type: "string", "x-collhive-attachment": false },
      },
      required: ["file", "notes"],
    };
    expect(skeletonArguments(schema)).toEqual({ notes: "", folder: "/in" });
    expect(fileParametersOf(schema)).toEqual([
      { name: "file", required: true, description: "The file." },
      { name: "extra", required: false, description: "" },
    ]);
    expect(fileParametersOf(null)).toEqual([]);
    expect(attachmentToken(3)).toBe("<attachment:3>");
  });

  it("lists parameters with their type, whether required and description", () => {
    const rows = parametersOf({
      type: "object",
      properties: {
        a: { type: "string", description: "Letter" },
        b: { type: "string", enum: ["x", "y"] },
      },
      required: ["b"],
    });
    expect(rows).toEqual([
      { name: "b", type: '"x" | "y"', required: true, description: "" },
      { name: "a", type: "string", required: false, description: "Letter" },
    ]);
  });

  it("parses arguments or says why not", () => {
    expect(parseArguments("")).toEqual({ ok: true, value: {} });
    expect(parseArguments('{"a": 1}')).toEqual({ ok: true, value: { a: 1 } });
    expect(parseArguments("{oops")).toMatchObject({ ok: false });
    expect(parseArguments("[1]")).toEqual({
      ok: false,
      error: "The arguments must be a JSON object.",
    });
    expect(parseArguments(JSON.stringify({ a: "x".repeat(70_000) }))).toMatchObject({ ok: false });
  });

  it("has a sentence for every outcome", () => {
    for (const text of Object.values(OUTCOME_TEXT)) expect(text.length).toBeGreaterThan(10);
  });
});

describe("diff lines", () => {
  it("classifies unified diff lines", () => {
    expect(diffLineKind("+++ b/service.py")).toBe("meta");
    expect(diffLineKind("--- a/service.py")).toBe("meta");
    expect(diffLineKind("@@ -1,2 +1,3 @@")).toBe("hunk");
    expect(diffLineKind("+added")).toBe("add");
    expect(diffLineKind("-removed")).toBe("del");
    expect(diffLineKind(" context")).toBe("context");
  });
});

describe("secrets", () => {
  it("accepts the server's name pattern only", () => {
    expect(SECRET_NAME_RE.test("API_KEY")).toBe(true);
    expect(SECRET_NAME_RE.test("A1")).toBe(true);
    expect(SECRET_NAME_RE.test("api_key")).toBe(false);
    expect(SECRET_NAME_RE.test("1KEY")).toBe(false);
    expect(SECRET_NAME_RE.test("A".repeat(65))).toBe(false);
    expect(secretNameError("")).toBe("Enter a name.");
    expect(secretNameError("bad name")).toMatch(/capital letters/);
    expect(secretNameError("OK_NAME")).toBeUndefined();
    expect(normalizeSecretName("my key-2")).toBe("MY_KEY_2");
  });

  it("needs a value that fits", () => {
    expect(secretValueError("")).toBe("Enter a value.");
    expect(secretValueError("x".repeat(9000))).toMatch(/at most 8 KiB/);
    expect(secretValueError("ok")).toBeUndefined();
  });
});
