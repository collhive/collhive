/**
 * The launch spec form model: a service's parsed spec becomes a form, a form
 * becomes the YAML a save sends (JSON-style scalars), the editor's baseline matches a spec it
 * did not change, and a server refusal finds its place in the form. Pure.
 */
import type { ServiceResponse } from "@collhive/types";
import { describe, expect, it } from "vitest";
import {
  editableSource,
  emptyConfigFile,
  emptyEnvRow,
  launchErrorsOf,
  launchFieldPlace,
  launchFormOf,
  launchYamlOf,
  secretNamesOf,
  secretPlaceholder,
} from "./launchSpec";

const LAUNCH = {
  package: "@scope/github@1.2.3",
  command: ["github-mcp", "--stdio", "--flag"],
  env: { GITHUB_TOKEN: "{{ credential.value }}", API_KEY: "{{ secrets.GH_KEY }}" },
  config_file: {
    template: '{"who": "{{ user.email }}"}\n',
    filename: "server.json",
    path_in_env: "CONFIG_PATH",
    arg_placeholder: false,
  },
};

describe("launchFormOf / launchYamlOf", () => {
  it("round-trips a spec through the form and writes JSON-style YAML scalars", () => {
    const form = launchFormOf(LAUNCH);
    expect(form.program).toBe("github-mcp");
    expect(form.args.map((a) => a.value)).toEqual(["--stdio", "--flag"]);
    expect(form.env.map((r) => [r.name, r.value])).toEqual([
      ["GITHUB_TOKEN", "{{ credential.value }}"],
      ["API_KEY", "{{ secrets.GH_KEY }}"],
    ]);
    expect(form.configFile).toMatchObject({ pathMode: "env", envName: "CONFIG_PATH" });
    expect(launchYamlOf(form)).toBe(
      [
        'package: "@scope/github@1.2.3"',
        'command: ["github-mcp", "--stdio", "--flag"]',
        "env:",
        '  "GITHUB_TOKEN": "{{ credential.value }}"',
        '  "API_KEY": "{{ secrets.GH_KEY }}"',
        "config_file:",
        '  template: "{\\"who\\": \\"{{ user.email }}\\"}\\n"',
        '  filename: "server.json"',
        '  path_in: {"env": "CONFIG_PATH"}',
        "",
      ].join("\n")
    );
  });

  it("leaves out blank rows, the default file name and an unused section", () => {
    const form = launchFormOf({
      package: "mcp-server-time==2025.7.1",
      command: ["mcp-server-time"],
    });
    form.args.push({ key: "x", value: "" });
    form.env.push(emptyEnvRow());
    expect(launchYamlOf(form)).toBe(
      'package: "mcp-server-time==2025.7.1"\ncommand: ["mcp-server-time"]\n'
    );
    form.configFile = { ...emptyConfigFile(), template: "t", pathMode: "arg" };
    expect(launchYamlOf(form)).toContain('  path_in: {"arg_placeholder": true}');
    expect(launchYamlOf(form)).not.toContain("filename");
  });

  it("keeps an empty-string argument of the stored spec, but not a blank row just added", () => {
    const form = launchFormOf({ package: "p@1.0.0", command: ["bin", "", "--x"] });
    expect(launchYamlOf(form)).toContain('command: ["bin", "", "--x"]');
    form.args.push({ key: "new", value: "" });
    expect(launchYamlOf(form)).toContain('command: ["bin", "", "--x"]');
  });

  it("is an empty form without a spec", () => {
    expect(launchFormOf(null)).toEqual({
      pkg: "",
      program: "",
      args: [],
      env: [],
      configFile: null,
    });
  });
});

describe("editableSource", () => {
  const stdio = { runtime: "stdio_mcp", source: "package: x\n", launch: LAUNCH };

  it("is the form's own rendering of a stdio spec, so an untouched form is not 'unsaved'", () => {
    expect(editableSource(stdio as unknown as ServiceResponse)).toBe(
      launchYamlOf(launchFormOf(LAUNCH))
    );
  });

  it("is the stored code for any other service", () => {
    expect(
      editableSource({ runtime: "python", source: "print(1)\n" } as unknown as ServiceResponse)
    ).toBe("print(1)\n");
    expect(
      editableSource({
        runtime: "stdio_mcp",
        source: "raw",
        launch: null,
      } as unknown as ServiceResponse)
    ).toBe("raw");
  });
});

describe("a server refusal's place", () => {
  it("maps a launch field to the form part", () => {
    expect(launchFieldPlace("source.package")).toEqual({ part: "package" });
    expect(launchFieldPlace("source.command[0]")).toEqual({ part: "program" });
    expect(launchFieldPlace("source.command[2]")).toEqual({ part: "arg", index: 1 });
    expect(launchFieldPlace("source.env.GITHUB_TOKEN")).toEqual({
      part: "env",
      name: "GITHUB_TOKEN",
    });
    expect(launchFieldPlace("source.config_file")).toEqual({ part: "configFile" });
    expect(launchFieldPlace(null)).toEqual({ part: "other" });
    expect(launchFieldPlace("network_allowlist")).toEqual({ part: "other" });
  });

  it("splits errors into the form's and the rest", () => {
    expect(
      launchErrorsOf({
        "source.package": "Pin it.",
        "source.command[1]": "No placeholders.",
        "source.env.PATH": "Reserved.",
        "source.config_file": "Bad file.",
        _form: "Something else.",
      })
    ).toEqual({
      form: {
        package: "Pin it.",
        "arg:0": "No placeholders.",
        "env:PATH": "Reserved.",
        config_file: "Bad file.",
      },
      other: "Something else.",
    });
  });
});

describe("secretNamesOf", () => {
  it("offers the secrets the spec uses and the ones still missing, sorted", () => {
    const service = {
      missing_secrets: ["Z_KEY"],
      launch: LAUNCH,
    } as unknown as ServiceResponse;
    expect(secretNamesOf(service)).toEqual(["GH_KEY", "Z_KEY"]);
    expect(secretPlaceholder("GH_KEY")).toBe("{{ secrets.GH_KEY }}");
  });
});
