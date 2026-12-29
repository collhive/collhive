/**
 * The environment form's pure rules: the parameter
 * builder's JSON schema, the argv-token syntax (mirroring
 * `backend/environments/validation.py::parse_argv_token`), client
 * validation (the server's rules, all at once) and where a server refusal
 * lands. No seams: everything runs for real.
 */
import type { ExecutionEnvironmentResponse } from "@collhive/types";
import { describe, expect, it } from "vitest";
import sharedCases from "../../../backend/tests/fixtures/argv_template_cases.json";
import specCases from "../../../backend/tests/fixtures/package_spec_cases.json";
import { newFile } from "./environmentFiles";
import {
  ALLOW_LEADING_DASH_KEYWORD,
  type ArgvItemDraft,
  argvItemOf,
  argvPreview,
  argvTokenCount,
  buildInputSchema,
  carryDraftKeys,
  EMPTY_ENVIRONMENT_DRAFT,
  type EnvironmentDraft,
  environmentBodyOf,
  environmentDraftOf,
  environmentRefusalOf,
  formPathOf,
  type GroupDraft,
  groupArgvItem,
  IMAGE_RE,
  insertPlaceholder,
  isGroupDraft,
  isUnreadable422,
  newGroup,
  newPackage,
  newParam,
  newToken,
  newTool,
  npmSpecName,
  PACKAGE_NAME_RE,
  type ParamDraft,
  parseArgvToken,
  pipSpecName,
  renameParamInArgv,
  renamePlaceholder,
  type ToolDraft,
  toolDraftOf,
  ungroupArgvItem,
  validateEnvironmentDraft,
} from "./executionEnvironments";

function param(over: Partial<ParamDraft>): ParamDraft {
  return { ...newParam(), ...over };
}

function tool(over: Partial<ToolDraft>): ToolDraft {
  return { ...newTool(), ...over };
}

function draftWith(over: Partial<EnvironmentDraft>): EnvironmentDraft {
  return { ...EMPTY_ENVIRONMENT_DRAFT(), displayName: "Py", ...over };
}

describe("buildInputSchema (the parameter builder)", () => {
  it("builds a NEW parameter's schema from what the admin typed: typed properties, constraints and required", () => {
    const t = tool({
      params: [
        param({
          name: "path",
          type: "string",
          description: " Where to write ",
          pattern: "^[a-z/]+$",
          required: true,
        }),
        param({ name: "mode", type: "string", enumText: "fast\n\n slow \n", required: false }),
        param({
          name: "count",
          type: "integer",
          enumText: "1\n2",
          minimum: "0",
          maximum: "10",
          required: true,
        }),
        param({ name: "ratio", type: "number", minimum: "0.5", required: false }),
        param({ name: "dry_run", type: "boolean", required: false }),
      ],
    });
    expect(buildInputSchema(t)).toEqual({
      additionalProperties: false,
      type: "object",
      properties: {
        path: { type: "string", description: "Where to write", pattern: "^[a-z/]+$" },
        mode: { type: "string", enum: ["fast", "slow"] },
        count: { type: "integer", enum: [1, 2], minimum: 0, maximum: 10 },
        ratio: { type: "number", minimum: 0.5 },
        dry_run: { type: "boolean" },
      },
      required: ["path", "count"],
    });
  });

  it("writes only the keywords that fit the type (a pattern left on a now-integer is dropped)", () => {
    const t = tool({
      params: [param({ name: "n", type: "integer", pattern: "x", required: false })],
    });
    expect(buildInputSchema(t)).toEqual({
      additionalProperties: false,
      type: "object",
      properties: { n: { type: "integer" } },
    });
  });

  it("round-trips a stored schema, keeping keywords the builder has no control for", () => {
    const stored = {
      name: "render",
      description: "Render it",
      input_schema: {
        type: "object",
        title: "Render",
        properties: {
          scene: { type: "string", title: "Scene", minLength: 1, default: "a" },
          frames: { type: "integer", default: 1, minimum: 1 },
        },
        required: ["scene"],
      },
      argv_template: ["blender", "{scene}", "--frames={frames}"],
      timeout_seconds: 120,
      read_only: false,
      destructive: true,
    };
    const draft = toolDraftOf(stored);
    expect(draft.params.map((p) => [p.name, p.type, p.required])).toEqual([
      ["scene", "string", true],
      ["frames", "integer", false],
    ]);
    expect(buildInputSchema(draft)).toEqual(stored.input_schema);
    expect(draft.argv.map(argvItemOf)).toEqual(stored.argv_template);
  });
});

/** A stored tool whose schema is `schema`, read into a draft. */
function storedTool(schema: Record<string, unknown>, argv: string[]) {
  return toolDraftOf({
    name: "t",
    description: "",
    input_schema: schema,
    argv_template: argv,
    timeout_seconds: 60,
    read_only: false,
    destructive: false,
  });
}

describe("a stored schema round-trips byte for byte", () => {
  // Each schema is one the server accepts (through REST or the Admin
  // Assistant) that a rebuild from the editor's text would alter.
  const cases: [string, Record<string, unknown>][] = [
    ["a boolean enum", { type: "object", properties: { f: { type: "boolean", enum: [true] } } }],
    [
      "a blank string in an enum",
      { type: "object", properties: { m: { type: "string", enum: ["", "a"] } } },
    ],
    [
      "edge spaces in enum values",
      { type: "object", properties: { m: { type: "string", enum: [" a ", "b"] } } },
    ],
    [
      "a line break inside an enum value",
      { type: "object", properties: { m: { type: "string", enum: ["a\nb"] } } },
    ],
    [
      "an empty pattern and description",
      { type: "object", properties: { m: { type: "string", pattern: "", description: "" } } },
    ],
    [
      "a padded description",
      { type: "object", properties: { m: { type: "string", description: "  padded  " } } },
    ],
    [
      "numbers in exponent form",
      { type: "object", properties: { n: { type: "number", minimum: 1e21, enum: [1e21, 0.5] } } },
    ],
    [
      "a required list in its own order",
      {
        type: "object",
        properties: { a: { type: "string" }, b: { type: "string" } },
        required: ["b", "a"],
      },
    ],
    [
      "a required list with a repeat",
      { type: "object", properties: { a: { type: "string" } }, required: ["a", "a"] },
    ],
    [
      "an empty required list",
      { type: "object", properties: { a: { type: "string" } }, required: [] },
    ],
    ["no properties key at all", { type: "object", additionalProperties: true }],
    [
      "keywords in a non-canonical order",
      { properties: { m: { description: "d", type: "string" } }, title: "T", type: "object" },
    ],
  ];

  for (const [label, schema] of cases) {
    it(`load → save with no edit sends an identical input_schema: ${label}`, () => {
      const argv = [
        "run",
        ...Object.keys((schema.properties as object) ?? {}).map((n) => `{${n}}`),
      ];
      const sent = buildInputSchema(storedTool(schema, argv));
      expect(JSON.stringify(sent)).toBe(JSON.stringify(schema));
    });
  }

  it("a whole environment saved after only toggling Enabled sends every schema unchanged", () => {
    const schema = { type: "object", properties: { m: { type: "string", enum: [" a ", ""] } } };
    const env = {
      id: "e1",
      display_name: "E",
      enabled: true,
      base_image: "debian:trixie-slim",
      packages: [],
      python_enabled: false,
      node_enabled: false,
      pip_packages: [],
      npm_packages: [],
      allow_install_scripts: false,
      files: [],
      daemons: [],
      internet_access: false,
      network_allowlist: null,
      exec_tool_enabled: false,
      idle_timeout_seconds: 900,
      max_lifetime_seconds: 7200,
      max_instances: 3,
      helper_max_count: 20,
      helper_max_bytes: 65536,
      stream_max_fps: 10,
      stream_max_frame_bytes: 524288,
      tools: [
        {
          name: "t",
          description: " d ",
          input_schema: schema,
          argv_template: ["run", "{m}"],
          timeout_seconds: 60,
          read_only: false,
          destructive: false,
          position: 0,
        },
      ],
      manifest_tool_names: [],
      created_at: "",
      updated_at: "",
    } as unknown as ExecutionEnvironmentResponse;
    const body = environmentBodyOf({ ...environmentDraftOf(env), enabled: false });
    expect(JSON.stringify(body.tools[0].input_schema)).toBe(JSON.stringify(schema));
    expect(body.tools[0].description).toBe(" d ");
  });

  it("locks an enum the one-per-line editor would alter, and keeps a lossless one editable", () => {
    const locked = storedTool(
      {
        type: "object",
        properties: {
          a: { type: "string", enum: [" a "] },
          b: { type: "boolean", enum: [false] },
          c: { type: "integer", enum: [1, 2] },
        },
      },
      ["run", "{a}", "{b}", "{c}"]
    );
    expect(locked.params.map((p) => [p.enumLocked, p.enumText])).toEqual([
      [true, ""],
      [true, ""],
      [false, "1\n2"],
    ]);
  });

  it("an edit replaces only the edited keyword, in place", () => {
    const t = storedTool(
      {
        type: "object",
        properties: { m: { description: " keep ", type: "string", enum: ["x", "y"], pattern: "" } },
      },
      ["run", "{m}"]
    );
    t.params[0] = { ...t.params[0], enumText: "x\nz" };
    expect(JSON.stringify(buildInputSchema(t))).toBe(
      JSON.stringify({
        type: "object",
        properties: { m: { description: " keep ", type: "string", enum: ["x", "z"], pattern: "" } },
      })
    );
  });

  it("a changed type rebuilds the parameter (old-type values cannot stay)", () => {
    const t = storedTool(
      { type: "object", properties: { m: { type: "boolean", enum: [true], description: "d" } } },
      ["run", "{m}"]
    );
    t.params[0] = { ...t.params[0], type: "string" };
    expect(buildInputSchema(t)).toEqual({
      type: "object",
      properties: { m: { type: "string", description: "d" } },
    });
  });
});

describe("carryDraftKeys", () => {
  it("keeps each parameter's key by name when the saved schema comes back re-sorted", () => {
    const tool = storedTool(
      { type: "object", properties: { zeta: { type: "string" }, alpha: { type: "string" } } },
      ["run", "{zeta}", "{alpha}"]
    );
    const prev = draftWith({ tools: [tool], packages: [newPackage("git")] });
    // The server's JSONB returns the properties in sorted key order.
    const saved = draftWith({
      tools: [
        storedTool(
          { type: "object", properties: { alpha: { type: "string" }, zeta: { type: "string" } } },
          ["run", "{zeta}", "{alpha}"]
        ),
      ],
      packages: [newPackage("git")],
    });
    const next = carryDraftKeys(saved, prev);
    const keyOf = (d: EnvironmentDraft, name: string) =>
      d.tools[0].params.find((p) => p.name === name)?.key;
    expect(keyOf(next, "zeta")).toBe(keyOf(prev, "zeta"));
    expect(keyOf(next, "alpha")).toBe(keyOf(prev, "alpha"));
    expect(next.tools[0].key).toBe(prev.tools[0].key);
    expect(next.tools[0].argv.map((t) => t.key)).toEqual(prev.tools[0].argv.map((t) => t.key));
    expect(next.packages[0].key).toBe(prev.packages[0].key);
  });
});

describe("argv tokens", () => {
  it("parses literals, placeholders and escaped braces like the server", () => {
    expect(parseArgvToken("--out={path}.{{x}}")).toEqual([
      { literal: "--out=" },
      { placeholder: "path" },
      { literal: ".{x}" },
    ]);
    expect(() => parseArgvToken("{not a name}")).toThrow(/placeholder/);
    expect(() => parseArgvToken("a}")).toThrow(/unmatched/);
  });

  it("inserts a placeholder at a position and renames real placeholders only", () => {
    expect(insertPlaceholder("--out=", 6, "path")).toBe("--out={path}");
    expect(insertPlaceholder("ab", 1, "x")).toBe("a{x}b");
    // Never inside a `{{` / `}}` escape or an existing placeholder.
    expect(insertPlaceholder("a{{b", 2, "x")).toBe("a{{{x}b");
    expect(insertPlaceholder("a}}b", 2, "x")).toBe("a}}{x}b");
    expect(insertPlaceholder("{abc}", 2, "x")).toBe("{abc}{x}");
    expect(parseArgvToken(insertPlaceholder("a{{b", 2, "x"))).toEqual([
      { literal: "a{" },
      { placeholder: "x" },
      { literal: "b" },
    ]);
    const tokens = [newToken("cp"), newToken("{src}"), newToken("{{src}}"), newToken("{bad")];
    expect(renamePlaceholder(tokens, "src", "from").map((t) => t.value)).toEqual([
      "cp",
      "{from}",
      "{{src}}",
      "{bad",
    ]);
  });
});

describe("validateEnvironmentDraft (the server's rules, client-side)", () => {
  it("accepts a valid definition", () => {
    const d = draftWith({
      packages: [newPackage("python3"), newPackage("g++")],
      tools: [
        tool({
          name: "run",
          params: [param({ name: "file" })],
          argv: [newToken("python3"), newToken("{file}")],
        }),
      ],
    });
    expect(validateEnvironmentDraft(d)).toEqual({});
  });

  it("mirrors the package and image patterns", () => {
    expect(PACKAGE_NAME_RE.test("g++")).toBe(true);
    expect(PACKAGE_NAME_RE.test("pkg-")).toBe(false);
    expect(PACKAGE_NAME_RE.test("a")).toBe(false);
    expect(IMAGE_RE.test("debian:trixie-slim")).toBe(true);
    expect(IMAGE_RE.test("registry.example.com:5000/team/img:1.2")).toBe(true);
    expect(IMAGE_RE.test("-x")).toBe(false);
    expect(IMAGE_RE.test("debian\n")).toBe(false);
  });

  it("reports every problem at once, by the server's own paths", () => {
    const d = draftWith({
      displayName: " ",
      baseImage: "Not An Image",
      packages: [newPackage("ok"), newPackage("ok"), newPackage("Bad")],
      idleTimeout: "8000",
      maxLifetime: "7200",
      maxInstances: "0",
      tools: [
        tool({ name: "exec", argv: [newToken("true")] }),
        tool({
          name: "run",
          params: [param({ name: "a" }), param({ name: "b" })],
          argv: [newToken("-x"), newToken("{a}"), newToken("{zzz}")],
          timeout: "0",
          readOnly: true,
          destructive: true,
        }),
        tool({ name: "run", argv: [newToken("{p}")] }),
      ],
    });
    const errors = validateEnvironmentDraft(d);
    expect(Object.keys(errors).sort()).toEqual(
      [
        "display_name",
        "base_image",
        "packages[1]",
        "packages[2]",
        "idle_timeout_seconds",
        "max_instances",
        "tools[0].name",
        "tools[1].argv_template[0]",
        "tools[1].argv_template[2]",
        "tools[1].argv_template",
        "tools[1].timeout_seconds",
        "tools[1].read_only",
        "tools[2].name",
        "tools[2].argv_template[0]",
      ].sort()
    );
    expect(errors["tools[0].name"]).toMatch(/built-in tool/);
    expect(errors.idle_timeout_seconds).toMatch(/cannot exceed the maximum lifetime/);
    expect(errors["tools[1].argv_template"]).toMatch(/\{b\}/);
    expect(errors["tools[2].name"]).toMatch(/Two tools/);
  });

  it("refuses each reserved built-in name", () => {
    for (const name of [
      "session_start",
      "session_end",
      "exec",
      "read_file",
      "write_file",
      "import_attachment",
    ]) {
      const errors = validateEnvironmentDraft(
        draftWith({ tools: [tool({ name, argv: [newToken("true")] })] })
      );
      expect(errors["tools[0].name"]).toMatch(/built-in/);
    }
  });

  it("checks the parameter rows: names, duplicates, typed allowed values and bounds", () => {
    const errors = validateEnvironmentDraft(
      draftWith({
        tools: [
          tool({
            name: "t",
            params: [
              param({ name: "1x" }),
              param({ name: "n", type: "integer", enumText: "1\n2.5", minimum: "abc" }),
              param({ name: "n" }),
            ],
            argv: [newToken("t"), newToken("{n}")],
          }),
        ],
      })
    );
    expect(errors["tools[0].params[0].name"]).toMatch(/Letters/);
    expect(errors["tools[0].params[1].enum"]).toMatch(/'2.5' is not a whole number/);
    expect(errors["tools[0].params[1].minimum"]).toMatch(/number/);
    expect(errors["tools[0].params[2].name"]).toMatch(/Two parameters/);
  });

  it("accepts plain and exponent JSON numbers, refuses hex and other coercions", () => {
    const errorsFor = (minimum: string) =>
      validateEnvironmentDraft(
        draftWith({
          tools: [
            tool({
              name: "t",
              params: [param({ name: "n", type: "number", minimum })],
              argv: [newToken("t"), newToken("{n}")],
            }),
          ],
        })
      )["tools[0].params[0].minimum"];
    for (const ok of ["0", "-1.5", "1e3", "2E-2"]) expect(errorsFor(ok)).toBeUndefined();
    for (const bad of ["0x10", "Infinity", ".5", "1.", "01", "1_000"]) {
      expect(errorsFor(bad)).toMatch(/number/);
    }
  });
});

describe("environmentBodyOf", () => {
  it("carries no size unless the admin touched one", () => {
    const stored = draftWith({ cpus: "4", memoryGib: "6", workGib: "" });
    const body = environmentBodyOf(stored, stored);
    for (const key of ["cpus", "memory_mib", "work_mib"])
      expect(Object.keys(body)).not.toContain(key);
    // A create (no stored draft) with empty sizes sends none either.
    const created = environmentBodyOf(draftWith({}));
    for (const key of ["cpus", "memory_mib", "work_mib"])
      expect(Object.keys(created)).not.toContain(key);
  });

  it("sends a changed size as a number and a cleared one as null", () => {
    const stored = draftWith({ cpus: "4", memoryGib: "6", workGib: "" });
    const body = environmentBodyOf({ ...stored, cpus: "", workGib: "1.5" }, stored);
    expect(body).toMatchObject({ cpus: null, work_mib: 1536 });
    expect(Object.keys(body)).not.toContain("memory_mib");
    // A create sends the sizes it was given.
    expect(environmentBodyOf(draftWith({ memoryGib: "4" }))).toMatchObject({ memory_mib: 4096 });
  });

  it("carries the GPU only when it was changed, a create only when it is not none", () => {
    const stored = draftWith({ gpu: "nvidia" });
    // An ordinary save of an environment that asks for a GPU sends none.
    expect(Object.keys(environmentBodyOf(stored, stored))).not.toContain("gpu");
    // A changed GPU is sent, including back to none.
    expect(environmentBodyOf({ ...stored, gpu: "any" }, stored)).toMatchObject({ gpu: "any" });
    expect(environmentBodyOf({ ...stored, gpu: "none" }, stored)).toMatchObject({ gpu: "none" });
    // A create sends what was chosen, and nothing for none.
    expect(environmentBodyOf(draftWith({ gpu: "amd" }))).toMatchObject({ gpu: "amd" });
    expect(Object.keys(environmentBodyOf(draftWith({})))).not.toContain("gpu");
  });

  it("never carries runner_id: an edit must leave the runner unchanged (an explicit null would move it to the default)", () => {
    const body = environmentBodyOf(draftWith({}));
    expect(Object.keys(body)).not.toContain("runner_id");
    expect(JSON.stringify(body)).not.toContain("runner");
  });

  it("sends the whole definition with every row in order (indices match the draft)", () => {
    const d = draftWith({
      packages: [newPackage("curl")],
      execToolEnabled: true,
      tools: [tool({ name: "a", argv: [newToken("true")], timeout: "5" })],
    });
    expect(environmentBodyOf(d)).toEqual({
      display_name: "Py",
      enabled: true,
      base_image: "debian:trixie-slim",
      packages: ["curl"],
      python_enabled: false,
      node_enabled: false,
      pip_packages: [],
      npm_packages: [],
      allow_install_scripts: false,
      files: [],
      daemons: [],
      internet_access: false,
      network_allowlist: null,
      exec_tool_enabled: true,
      idle_timeout_seconds: 900,
      max_lifetime_seconds: 7200,
      max_instances: 3,
      helper_max_count: 20,
      helper_max_bytes: 65536,
      stream_max_fps: 10,
      stream_max_frame_bytes: 524288,
      tools: [
        {
          name: "a",
          description: "",
          input_schema: { additionalProperties: false, type: "object", properties: {} },
          argv_template: ["true"],
          timeout_seconds: 5,
          read_only: false,
          destructive: false,
          live_view: false,
        },
      ],
    });
  });

  it("reads a stored environment back into the same body", () => {
    const stored = {
      id: "e1",
      display_name: "Py",
      enabled: false,
      base_image: "python:3.12-slim",
      packages: ["git"],
      python_enabled: false,
      node_enabled: false,
      pip_packages: [],
      npm_packages: [],
      allow_install_scripts: false,
      internet_access: true,
      exec_tool_enabled: false,
      idle_timeout_seconds: 600,
      max_lifetime_seconds: 3600,
      max_instances: 2,
      helper_max_count: 5,
      helper_max_bytes: 2048,
      tools: [],
      manifest_tool_names: [],
      created_at: "",
      updated_at: "",
    } as unknown as ExecutionEnvironmentResponse;
    expect(environmentBodyOf(environmentDraftOf(stored))).toEqual({
      display_name: "Py",
      enabled: false,
      base_image: "python:3.12-slim",
      packages: ["git"],
      python_enabled: false,
      node_enabled: false,
      pip_packages: [],
      npm_packages: [],
      allow_install_scripts: false,
      files: [],
      daemons: [],
      internet_access: true,
      network_allowlist: null,
      exec_tool_enabled: false,
      idle_timeout_seconds: 600,
      max_lifetime_seconds: 3600,
      max_instances: 2,
      helper_max_count: 5,
      helper_max_bytes: 2048,
      stream_max_fps: 10,
      stream_max_frame_bytes: 524288,
      tools: [],
    });
  });
});

describe("a server refusal, placed by its field path", () => {
  const d = draftWith({
    packages: [newPackage("a1"), newPackage("b2")],
    tools: [
      tool({ name: "t0", argv: [newToken("x")] }),
      tool({
        name: "t1",
        params: [param({ name: "p" }), param({ name: "q" })],
        argv: [newToken("y"), newToken("{p}"), newToken("{q}")],
      }),
    ],
  });
  const refusal = (field: string | null, code = "argv_template_invalid") => ({
    status: 422,
    detail: { code, field, message: `bad ${field}` },
  });

  it("places a GPU refusal on the GPU select", () => {
    for (const code of ["runner_not_dedicated", "runner_has_no_gpu"]) {
      expect(environmentRefusalOf(refusal("gpu", code), d)).toEqual({ gpu: "bad gpu" });
    }
  });

  it("maps paths to the matching input, parameters by name", () => {
    expect(environmentRefusalOf(refusal("tools[1].argv_template[2]"), d)).toEqual({
      "tools[1].argv_template[2]": "bad tools[1].argv_template[2]",
    });
    expect(environmentRefusalOf(refusal("packages[1]", "package_name_invalid"), d)).toEqual({
      "packages[1]": "bad packages[1]",
    });
    expect(
      environmentRefusalOf(
        refusal("tools[1].input_schema.properties.q", "input_schema_property_invalid"),
        d
      )
    ).toEqual({ "tools[1].params[1]": "bad tools[1].input_schema.properties.q" });
    expect(environmentRefusalOf(refusal("tools[0].read_only", "tool_hints_conflict"), d)).toEqual({
      "tools[0].read_only": "bad tools[0].read_only",
    });
    // The helper library's two limits.
    expect(
      environmentRefusalOf(refusal("helper_max_count", "helper_max_count_out_of_range"), d)
    ).toEqual({ helper_max_count: "bad helper_max_count" });
    expect(
      environmentRefusalOf(refusal("helper_max_bytes", "helper_max_bytes_out_of_range"), d)
    ).toEqual({ helper_max_bytes: "bad helper_max_bytes" });
  });

  it("validates the helper limits against the server's bounds", () => {
    const ok = EMPTY_ENVIRONMENT_DRAFT();
    ok.displayName = "E";
    expect(validateEnvironmentDraft(ok)).toEqual({});
    for (const [count, bytes, bad] of [
      ["0", "65536", "helper_max_count"],
      ["101", "65536", "helper_max_count"],
      ["20", "1023", "helper_max_bytes"],
      ["20", "262145", "helper_max_bytes"],
      ["", "65536", "helper_max_count"],
    ] as const) {
      const draft = { ...ok, helperMaxCount: count, helperMaxBytes: bytes };
      expect(Object.keys(validateEnvironmentDraft(draft))).toEqual([bad]);
    }
    expect(
      validateEnvironmentDraft({ ...ok, helperMaxCount: "100", helperMaxBytes: "262144" })
    ).toEqual({});
  });

  it("returns null for anything it cannot place — unknown code, null field, an index past the rows, a path the form never sends", () => {
    expect(environmentRefusalOf(refusal("tools[1].name", "brand_new_code"), d)).toBeNull();
    expect(environmentRefusalOf(refusal(null), d)).toBeNull();
    expect(environmentRefusalOf(refusal("tools[5].name"), d)).toBeNull();
    expect(environmentRefusalOf(refusal("packages[9]", "package_name_invalid"), d)).toBeNull();
    expect(environmentRefusalOf(refusal("name", "name_blank"), d)).toBeNull();
    expect(environmentRefusalOf(refusal("tools[1].input_schema.properties.zz"), d)).toBeNull();
  });

  it("tells a list-shaped 422 apart by shape: never placed, always unreadable", () => {
    const list = { status: 422, detail: [{ loc: ["body", "tools"], msg: "x", type: "y" }] };
    expect(environmentRefusalOf(list, d)).toBeNull();
    expect(isUnreadable422(list)).toBe(true);
    expect(isUnreadable422({ status: 409, detail: "taken" })).toBe(false);
    expect(isUnreadable422({ status: 422, detail: "a string" })).toBe(false);
  });
});

// ── Structured argv templates ──────────────────────────

type SharedCase = {
  label: string;
  input_schema: Record<string, unknown>;
  argv_template: (string | { when: string; tokens: string[] })[];
  error: { code: string; field: string } | null;
};

/** Every error the client puts on tool 0's command, by path. */
function argvErrorPaths(schema: Record<string, unknown>, argv: SharedCase["argv_template"]) {
  const errors = validateEnvironmentDraft(
    draftWith({ tools: [{ ...storedTool(schema, []), name: "t", argv: argv.map(groupless) }] })
  );
  return Object.keys(errors).filter((k) => k.startsWith("tools[0]"));
}

/** A stored item as a draft (what `toolDraftOf` does per item). */
function groupless(item: SharedCase["argv_template"][number]): ArgvItemDraft {
  return typeof item === "string"
    ? newToken(item)
    : newGroup(
        item.tokens.map((t) => newToken(t)),
        item.when
      );
}

describe("the client-server differential (backend/tests/fixtures/argv_template_cases.json)", () => {
  // The same file runs through the server's `validate_tools` in
  // `backend/tests/unit/test_environment_argv_groups.py`: each case holds
  // at most one fault, and both sides refuse it at the same field.
  for (const c of (sharedCases as { cases: SharedCase[] }).cases) {
    it(`${c.error ? "refuses" : "accepts"} like the server: ${c.label}`, () => {
      const draft = draftWith({
        tools: [{ ...storedTool(c.input_schema, []), argv: c.argv_template.map(groupless) }],
      });
      // Where the server's refusal of this case lands in the form — the
      // same input the client's own error must sit on.
      const placed = c.error ? formPathOf(c.error.field, draft) : null;
      if (c.error) expect(placed).not.toBeNull();
      expect(argvErrorPaths(c.input_schema, c.argv_template)).toEqual(placed ? [placed] : []);
    });
  }
});

describe("argv groups in the draft", () => {
  const schema = {
    type: "object",
    properties: {
      input: { type: "string" },
      quality: { type: "integer" },
      strip: { type: "boolean" },
    },
    required: ["input"],
  };
  const argv = [
    "convert",
    "{input}",
    { when: "quality", tokens: ["-quality", "{quality}"] },
    { when: "strip", tokens: ["--strip"] },
  ];
  const loaded = () =>
    toolDraftOf({
      name: "convert",
      description: "",
      input_schema: schema,
      argv_template: argv,
      timeout_seconds: 60,
      read_only: false,
      destructive: false,
    });

  it("reads a stored template with groups and sends it back unchanged", () => {
    const draft = loaded();
    expect(draft.argv.map(isGroupDraft)).toEqual([false, false, true, true]);
    expect(draft.argv.map(argvItemOf)).toEqual(argv);
    expect(validateEnvironmentDraft(draftWith({ tools: [draft] }))).toEqual({});
    const body = environmentBodyOf(draftWith({ tools: [draft] }));
    expect(JSON.stringify(body.tools[0].argv_template)).toBe(JSON.stringify(argv));
  });

  it("counts group tokens toward the bound and previews groups readably", () => {
    const draft = loaded();
    expect(argvTokenCount(draft.argv)).toBe(5);
    expect(argvPreview(draft.argv, draft.params)).toBe(
      "convert {input} [only when quality is given: -quality {quality}] [only when strip is true: --strip]"
    );
    expect(argvPreview([newToken("x"), newGroup([newToken("-v")])], [])).toBe(
      "x [only when …: -v]"
    );
  });

  it("turns an argument into a group and back, in place; never the program", () => {
    const items: ArgvItemDraft[] = [newToken("ls"), newToken("-la"), newToken("{dir}")];
    expect(groupArgvItem(items, 0)).toBe(items);
    const grouped = groupArgvItem(items, 1);
    const group = grouped[1] as GroupDraft;
    expect(isGroupDraft(group)).toBe(true);
    expect(group.when).toBe("");
    expect(group.tokens).toEqual([items[1]]);
    expect(groupArgvItem(grouped, 1)).toBe(grouped);
    const withTwo = grouped.map((x, i) =>
      i === 1 ? { ...group, tokens: [...group.tokens, newToken("-h")] } : x
    );
    const back = ungroupArgvItem(withTwo, 1);
    expect(back.map(argvItemOf)).toEqual(["ls", "-la", "-h", "{dir}"]);
    expect(ungroupArgvItem(back, 1)).toBe(back);
  });

  it("renames a parameter inside groups, and every group's condition on it", () => {
    const draft = loaded();
    const renamed = renameParamInArgv(draft.argv, "quality", "q");
    expect(renamed.map(argvItemOf)).toEqual([
      "convert",
      "{input}",
      { when: "q", tokens: ["-quality", "{q}"] },
      { when: "strip", tokens: ["--strip"] },
    ]);
    // Untouched items keep their identity (no needless rewrite).
    expect(renamed[3]).toBe(draft.argv[3]);
    expect(renameParamInArgv(draft.argv, "strip", "s")[2]).toBe(draft.argv[2]);
  });

  it("reports the group rules by path, all at once", () => {
    const draft = loaded();
    draft.params = draft.params.map((p) => (p.name === "quality" ? { ...p, required: true } : p));
    draft.argv = [
      ...draft.argv,
      newGroup([newToken("{strip}")], "strip"),
      newGroup([], "strip"),
      newGroup([newToken("-x")], ""),
    ];
    const errors = validateEnvironmentDraft(draftWith({ tools: [draft] }));
    expect(errors).toEqual({
      "tools[0].argv_template[2].when": expect.stringMatching(/'quality' is required/),
      "tools[0].argv_template[4].tokens[0]": expect.stringMatching(/true\/false parameter/),
      "tools[0].argv_template[5]": expect.stringMatching(/at least one argument/),
      "tools[0].argv_template[6].when": "Pick the parameter this group depends on.",
    });
  });

  it("places a server refusal inside a group, and only where the draft has it", () => {
    const draft = draftWith({ tools: [loaded()] });
    expect(formPathOf("tools[0].argv_template[2].when", draft)).toBe(
      "tools[0].argv_template[2].when"
    );
    expect(formPathOf("tools[0].argv_template[2].tokens[1]", draft)).toBe(
      "tools[0].argv_template[2].tokens[1]"
    );
    expect(formPathOf("tools[0].argv_template[2].tokens[2]", draft)).toBeNull();
    expect(formPathOf("tools[0].argv_template[1].when", draft)).toBeNull();
    expect(formPathOf("tools[0].argv_template[1].tokens[0]", draft)).toBeNull();
    expect(formPathOf("tools[0].argv_template[9]", draft)).toBeNull();
    for (const code of [
      "argv_group_invalid",
      "argv_group_condition_unknown",
      "argv_group_condition_required",
      "argv_boolean_placeholder",
    ]) {
      expect(
        environmentRefusalOf(
          {
            status: 422,
            detail: { code, field: "tools[0].argv_template[2].when", message: "m" },
          },
          draft
        )
      ).toEqual({ "tools[0].argv_template[2].when": "m" });
    }
  });

  it("carries group token keys across a save", () => {
    const prev = draftWith({ tools: [loaded()] });
    const next = carryDraftKeys(draftWith({ tools: [loaded()] }), prev);
    const keysOf = (d: EnvironmentDraft) =>
      d.tools[0].argv.flatMap((i) =>
        isGroupDraft(i) ? [i.key, ...i.tokens.map((t) => t.key)] : [i.key]
      );
    expect(keysOf(next)).toEqual(keysOf(prev));
  });
});

describe("Allow values starting with - (x-collhive-allow-leading-dash)", () => {
  it("reads the keyword into the checkbox and round-trips it untouched, false included", () => {
    for (const value of [true, false]) {
      const schema = {
        type: "object",
        properties: { p: { type: "string", [ALLOW_LEADING_DASH_KEYWORD]: value } },
      };
      const t = storedTool(schema, ["run", "{p}"]);
      expect(t.params[0].allowLeadingDash).toBe(value);
      expect(JSON.stringify(buildInputSchema(t))).toBe(JSON.stringify(schema));
    }
  });

  it("toggling it writes or removes only that keyword, in place", () => {
    const t = storedTool(
      { type: "object", properties: { p: { type: "string", description: "d" } } },
      ["run", "{p}"]
    );
    t.params[0] = { ...t.params[0], allowLeadingDash: true };
    expect(JSON.stringify(buildInputSchema(t))).toBe(
      JSON.stringify({
        type: "object",
        properties: { p: { type: "string", description: "d", [ALLOW_LEADING_DASH_KEYWORD]: true } },
      })
    );
    const on = storedTool(
      {
        type: "object",
        properties: { p: { type: "string", [ALLOW_LEADING_DASH_KEYWORD]: true, title: "T" } },
      },
      ["run", "{p}"]
    );
    on.params[0] = { ...on.params[0], allowLeadingDash: false };
    expect(buildInputSchema(on)).toEqual({
      type: "object",
      properties: { p: { type: "string", title: "T" } },
    });
  });

  it("a new string parameter writes it only when checked; any other type never does", () => {
    const t = tool({
      params: [
        param({ name: "a", allowLeadingDash: true }),
        param({ name: "b" }),
        param({ name: "n", type: "integer", allowLeadingDash: true }),
      ],
    });
    const props = buildInputSchema(t).properties as Record<string, Record<string, unknown>>;
    expect(props.a[ALLOW_LEADING_DASH_KEYWORD]).toBe(true);
    expect(ALLOW_LEADING_DASH_KEYWORD in props.b).toBe(false);
    expect(ALLOW_LEADING_DASH_KEYWORD in props.n).toBe(false);
  });

  it("a stored string turned into an integer drops it (the server refuses it there)", () => {
    const t = storedTool(
      { type: "object", properties: { p: { type: "string", [ALLOW_LEADING_DASH_KEYWORD]: true } } },
      ["run", "{p}"]
    );
    t.params[0] = { ...t.params[0], type: "integer" };
    expect(buildInputSchema(t)).toEqual({
      type: "object",
      properties: { p: { type: "integer" } },
    });
  });
});

describe("pip and npm package lists", () => {
  const withLists = (over: Partial<EnvironmentDraft>) =>
    validateEnvironmentDraft(draftWith({ pythonEnabled: true, nodeEnabled: true, ...over }));

  // The very table the backend's unit test runs, so the two copies of the
  // patterns cannot drift.
  it.each(specCases.pip.good)("accepts the pip entry %j", (spec) => {
    expect(withLists({ pipPackages: [newPackage(spec)] })).toEqual({});
  });
  it.each(specCases.pip.bad)("refuses the pip entry %j, naming the row", (spec) => {
    const errors = withLists({ pipPackages: [newPackage("pandas"), newPackage(spec)] });
    expect(Object.keys(errors)).toEqual(["pip_packages[1]"]);
  });
  it.each(specCases.npm.good)("accepts the npm entry %j", (spec) => {
    expect(withLists({ npmPackages: [newPackage(spec)] })).toEqual({});
  });
  it.each(specCases.npm.bad)("refuses the npm entry %j, naming the row", (spec) => {
    const errors = withLists({ npmPackages: [newPackage("lodash"), newPackage(spec)] });
    expect(Object.keys(errors)).toEqual(["npm_packages[1]"]);
  });

  it("refuses a duplicate by normalised name", () => {
    expect(
      withLists({ pipPackages: [newPackage("Foo_Bar"), newPackage("foo-bar==1")] })
    ).toHaveProperty(["pip_packages[1]"], "'foo-bar' is listed twice.");
    expect(withLists({ npmPackages: [newPackage("@a/b"), newPackage("@a/b@1")] })).toHaveProperty(
      ["npm_packages[1]"],
      "'@a/b' is listed twice."
    );
    expect(withLists({ npmPackages: [newPackage("@a/b"), newPackage("b")] })).toEqual({});
  });

  it("refuses a list while its box is off, and a list over the cap", () => {
    expect(
      validateEnvironmentDraft(draftWith({ pipPackages: [newPackage("pandas")] }))
    ).toHaveProperty("pip_packages", "Check Python to use a pip package list.");
    expect(
      validateEnvironmentDraft(draftWith({ npmPackages: [newPackage("lodash")] }))
    ).toHaveProperty("npm_packages", "Check Node.js to use an npm package list.");
    const many = Array.from({ length: 201 }, (_, i) => newPackage(`p${i}`));
    expect(withLists({ pipPackages: many })).toHaveProperty(
      "pip_packages",
      "At most 200 pip packages."
    );
  });

  it("names the package in a name-only spec", () => {
    expect(pipSpecName("Foo_Bar.baz>=1,<2")).toBe("foo-bar-baz");
    expect(npmSpecName("@types/node@^20")).toBe("@types/node");
    expect(npmSpecName("lodash@4")).toBe("lodash");
  });

  it("sends the new fields and reads them back into the same body", () => {
    const d = draftWith({
      pythonEnabled: true,
      nodeEnabled: true,
      pipPackages: [newPackage("pandas==2.2.3")],
      npmPackages: [newPackage("lodash")],
      allowInstallScripts: true,
    });
    expect(environmentBodyOf(d)).toMatchObject({
      python_enabled: true,
      node_enabled: true,
      pip_packages: ["pandas==2.2.3"],
      npm_packages: ["lodash"],
      allow_install_scripts: true,
    });
    const stored = {
      id: "e1",
      display_name: "Py",
      enabled: true,
      base_image: "debian:trixie-slim",
      packages: [],
      python_enabled: true,
      node_enabled: false,
      pip_packages: ["a", "b==1"],
      npm_packages: [],
      allow_install_scripts: true,
      internet_access: false,
      exec_tool_enabled: false,
      idle_timeout_seconds: 900,
      max_lifetime_seconds: 7200,
      max_instances: 3,
      helper_max_count: 20,
      helper_max_bytes: 65536,
      tools: [],
      manifest_tool_names: [],
      created_at: "",
      updated_at: "",
    };
    const draft = environmentDraftOf(stored as never);
    expect(draft.pipPackages.map((p) => p.value)).toEqual(["a", "b==1"]);
    expect(draft.pythonEnabled && !draft.nodeEnabled && draft.allowInstallScripts).toBe(true);
    // A save keeps the rows' keys.
    const next = carryDraftKeys(environmentDraftOf(stored as never), draft);
    expect(next.pipPackages.map((p) => p.key)).toEqual(draft.pipPackages.map((p) => p.key));
  });

  it("places a server refusal on the row or the list", () => {
    const d = draftWith({
      pythonEnabled: true,
      pipPackages: [newPackage("a"), newPackage("b")],
    });
    const refusal = (field: string, code: string) => ({
      status: 422,
      detail: { code, field, message: `bad ${field}` },
    });
    expect(environmentRefusalOf(refusal("pip_packages[1]", "pip_package_invalid"), d)).toEqual({
      "pip_packages[1]": "bad pip_packages[1]",
    });
    expect(
      environmentRefusalOf(refusal("pip_packages", "python_disabled_with_packages"), d)
    ).toEqual({ pip_packages: "bad pip_packages" });
    expect(environmentRefusalOf(refusal("pip_packages[5]", "pip_package_invalid"), d)).toBeNull();
    expect(environmentRefusalOf(refusal("npm_packages", "too_many_npm_packages"), d)).toEqual({
      npm_packages: "bad npm_packages",
    });
  });
});

describe("pinned build-time files in the draft", () => {
  const filesDraft = () => ({
    ...EMPTY_ENVIRONMENT_DRAFT(),
    displayName: "Blender",
    files: [
      newFile({
        url: "https://e.com/r.tar.xz",
        sha256: "a".repeat(64),
        path: "/opt/blender",
        unpack: true,
        stripComponents: 1,
      }),
    ],
  });

  it("sends the files whole, with the strip count", () => {
    expect(environmentBodyOf(filesDraft()).files).toEqual([
      {
        url: "https://e.com/r.tar.xz",
        sha256: "a".repeat(64),
        path: "/opt/blender",
        unpack: true,
        strip_components: 1,
      },
    ]);
    expect(environmentBodyOf(EMPTY_ENVIRONMENT_DRAFT()).files).toEqual([]);
  });

  it("validates them with the rest of the draft", () => {
    expect(validateEnvironmentDraft(filesDraft())).toEqual({});
    const bad = { ...filesDraft(), files: [newFile({ url: "http://x", path: "/etc/x" })] };
    expect(Object.keys(validateEnvironmentDraft(bad))).toEqual(
      expect.arrayContaining(["files[0].url", "files[0].sha256", "files[0].path"])
    );
  });

  it("places a server refusal under the file's own input", () => {
    const draft = filesDraft();
    const refusal = (field: string, code: string) =>
      environmentRefusalOf({ status: 422, detail: { code, field, message: "Nope." } }, draft);
    expect(refusal("files[0].sha256", "file_sha256_invalid")).toEqual({
      "files[0].sha256": "Nope.",
    });
    expect(refusal("files[0].strip_components", "file_path_invalid")).toEqual({
      "files[0].strip_components": "Nope.",
    });
    expect(refusal("files", "too_many_files")).toEqual({ files: "Nope." });
    expect(refusal("files[3].url", "file_url_invalid")).toBeNull();
  });

  it("reads a stored environment back into rows", () => {
    const draft = environmentDraftOf({
      ...({} as ExecutionEnvironmentResponse),
      display_name: "B",
      enabled: true,
      base_image: "debian:trixie-slim",
      packages: [],
      pip_packages: [],
      npm_packages: [],
      tools: [],
      files: [
        {
          url: "https://e.com/a.zip",
          sha256: "c".repeat(64),
          path: "/opt/a",
          unpack: true,
          strip_components: 2,
        },
      ],
    } as ExecutionEnvironmentResponse);
    expect(draft.files).toHaveLength(1);
    expect(draft.files[0]).toMatchObject({ path: "/opt/a", unpack: true, stripComponents: 2 });
  });
});
