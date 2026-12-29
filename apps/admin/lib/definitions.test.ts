import type { DefinitionPreviewResponse } from "@collhive/types";
import { describe, expect, it } from "vitest";
import {
  definitionErrorText,
  definitionRefusalOf,
  fileSizeLabel,
  importedRecordRoute,
  isDisplayNameTaken,
  needLines,
  suggestDefinitionId,
} from "./definitions";

const refusal = { code: "entry_file_missing", field: "entry", message: "Needs service.py" };

describe("definition refusals", () => {
  it("recognises a 422 refusal by shape and names its path", () => {
    expect(definitionRefusalOf({ status: 422, detail: refusal })).toEqual(refusal);
    expect(definitionRefusalOf({ status: 422, detail: { ...refusal, field: undefined } })).toEqual({
      ...refusal,
      field: null,
    });
    expect(definitionRefusalOf({ status: 500, detail: refusal })).toBeNull();
    expect(definitionRefusalOf({ status: 422, detail: "text" })).toBeNull();
    expect(definitionRefusalOf({ status: 422, detail: [refusal] })).toBeNull();
    expect(definitionErrorText({ status: 422, detail: refusal }, "x")).toBe(
      "entry: Needs service.py"
    );
    expect(definitionErrorText({ status: 413, detail: "Too big" }, "x")).toBe("Too big");
    expect(definitionErrorText(new Error("boom"), "x")).toBe("boom");
    expect(definitionErrorText(null, "fallback")).toBe("fallback");
  });

  it("recognises the taken-name 409 only", () => {
    expect(
      isDisplayNameTaken({ status: 409, detail: { code: "display_name_taken", message: "m" } })
    ).toBe(true);
    expect(isDisplayNameTaken({ status: 409, detail: "A tool source already exists." })).toBe(
      false
    );
    expect(isDisplayNameTaken({ status: 422, detail: { code: "display_name_taken" } })).toBe(false);
  });
});

describe("export and import wording", () => {
  it("suggests a definition id like the server's slug", () => {
    expect(suggestDefinitionId("Cloud Files — v2!", "service")).toBe("cloud-files-v2");
    expect(suggestDefinitionId("***", "service")).toBe("service");
    expect(suggestDefinitionId("a".repeat(80), "x")).toHaveLength(63);
  });

  it("routes an imported record to its page and sizes files", () => {
    expect(importedRecordRoute("service", "s1")).toBe("/admin/tools/services/s1");
    expect(importedRecordRoute("workspace", "e1")).toBe("/admin/tools/environments/e1");
    expect(fileSizeLabel(12)).toBe("12 B");
    expect(fileSizeLabel(2048)).toBe("2.0 KiB");
  });

  it("lists what a service and a workspace need", () => {
    const base = {
      id: "x",
      name: "X",
      description: "",
      version: "1.0.0",
      requires: { definition_schema: 1 },
      compatible: true,
      files: [],
    };
    const service_needs = {
      pip_packages: [],
      npm_packages: [],
      packages: [],
      allow_install_scripts: false,
      network_allowlist: [],
      internet_access: false,
      secrets: [],
      tools: [],
      tools_read_from_code: true,
    };
    const service = needLines({
      ...base,
      kind: "service",
      needs: {
        pip_packages: ["smbprotocol>=1"],
        npm_packages: [],
        packages: [],
        allow_install_scripts: true,
        network_allowlist: ["files.example.com:445"],
        internet_access: false,
        auth_type: "oauth",
        secrets: ["API_TOKEN"],
        tools: [],
        tools_read_from_code: true,
      },
    } as DefinitionPreviewResponse);
    const byLabel = Object.fromEntries(service.map((l) => [l.label, l.value]));
    expect(byLabel["Python packages"]).toBe("smbprotocol>=1");
    expect(byLabel.Network).toBe("files.example.com:445");
    const web = needLines({
      ...base,
      kind: "service",
      needs: { ...service_needs, network_access: "public_web", auth_type: "none" },
    } as DefinitionPreviewResponse);
    expect(Object.fromEntries(web.map((l) => [l.label, l.value])).Network).toBe(
      "Any public website"
    );
    expect(byLabel["Secrets to set"]).toBe("API_TOKEN");
    expect(byLabel.Tools).toMatch(/after the build/);
    expect(byLabel["Install scripts"]).toBeDefined();
    expect(byLabel["Sign-in"]).toMatch(/OAuth/);

    const keyed = (scope: string) =>
      needLines({
        ...base,
        kind: "service",
        needs: { ...service_needs, auth_type: "static_api_key", credential_scope: scope },
      } as DefinitionPreviewResponse).find((l) => l.label === "Sign-in")?.value;
    expect(keyed("per_user")).toBe("Each employee's own credential");
    expect(keyed("shared")).toBe("One shared credential for every employee");

    const workspace = needLines({
      ...base,
      kind: "workspace",
      needs: {
        pip_packages: [],
        npm_packages: [],
        packages: [],
        allow_install_scripts: false,
        network_allowlist: [],
        internet_access: false,
        secrets: [],
        tools: ["count_words", "count_matches"],
        daemons: ["browser", "cache"],
        tools_read_from_code: false,
      },
    } as DefinitionPreviewResponse);
    const wb = Object.fromEntries(workspace.map((l) => [l.label, l.value]));
    expect(wb.Internet).toBe("None");
    expect(wb["Declared tools"]).toBe("count_words, count_matches");
    expect(wb["Background processes"]).toBe("browser, cache");
    expect(wb["Python packages"]).toBeUndefined();

    const limited = needLines({
      ...base,
      kind: "workspace",
      needs: {
        pip_packages: [],
        npm_packages: [],
        packages: [],
        allow_install_scripts: false,
        secrets: [],
        tools: [],
        tools_read_from_code: false,
        internet_access: true,
        network_allowlist: ["portal.example.com", "*.cdn.example.com"],
      },
    } as DefinitionPreviewResponse);
    expect(limited.find((l) => l.label === "Internet")?.value).toBe(
      "Only portal.example.com, *.cdn.example.com"
    );
  });
});
