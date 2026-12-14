/**
 * ModelSetting (one list per setting) — every
 * model setting's one control: a labelled fieldset around ONE
 * `ModelListEditor`, the entries in and out, and one inline problem line (the
 * server's refusal when the page passes it, else the first rule the value
 * breaks, in the server's own words).
 *
 * External seams mocked: fetch (models, chains) and next/navigation.
 * Everything else is real, under a stateful harness.
 */
import type { ModelListEntry } from "@collhive/types";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { type ModelSettingErrorCode, SETTING_RULE_TEXT } from "@/lib/modelList";
import { ModelSetting } from "./ModelSetting";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => {
  const router = { push: vi.fn() };
  return { useRouter: () => router, usePathname: () => "/admin/models" };
});

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function json(data: unknown) {
  return new Response(JSON.stringify(data), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  fetchStub.mockImplementation(async (url: string) => {
    const path = new URL(url).pathname;
    if (path === "/api/admin/providers")
      return json([{ id: "p1", name: "Mistral", enabled: true }]);
    if (path === "/api/admin/providers/p1/models") {
      return json([
        { id: "m1", display_name: "Large", enabled: true },
        { id: "m2", display_name: "Small", enabled: true },
      ]);
    }
    if (path === "/api/admin/model-chains") return json([]);
    return json({});
  });
  localStorage.setItem("collhive_token", "test-token");
});

let values: ModelListEntry[][] = [];

function Harness({
  entries,
  error,
  required,
}: {
  entries: ModelListEntry[];
  error?: ModelSettingErrorCode | null;
  required?: boolean;
}) {
  const [value, setValue] = useState<ModelListEntry[]>(entries);
  return (
    <ModelSetting
      id="setting"
      label="Supervisor Model"
      description="Routes turns."
      value={value}
      required={required}
      onChange={(next) => {
        values.push(next);
        setValue(next);
      }}
      error={error}
    />
  );
}

async function renderSetting(props: {
  entries: ModelListEntry[];
  error?: ModelSettingErrorCode;
  required?: boolean;
}) {
  values = [];
  render(
    <AuthProvider>
      <Harness {...props} />
    </AuthProvider>
  );
  await waitFor(() => expect(screen.queryByText(/Loading/)).toBeNull());
}

const last = () => values[values.length - 1];

describe("ModelSetting", () => {
  it("renders the label, its description and the one list — no separate primary picker", async () => {
    await renderSetting({ entries: [{ model_id: "m1" }, { model_id: "m2" }] });
    expect(screen.getByRole("group", { name: "Supervisor Model setting" })).toBeInTheDocument();
    expect(screen.getByText("Routes turns.")).toBeInTheDocument();
    expect(screen.getByRole("list", { name: "Supervisor Model list" })).toBeInTheDocument();
    expect(screen.getByLabelText("Entry 1 model")).toHaveValue("m1");
    expect(screen.getByLabelText("Entry 2 model")).toHaveValue("m2");
    expect(screen.getByTestId("setting-entry-caption-0")).toHaveTextContent("First choice");
    expect(screen.queryByLabelText("Supervisor Model")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("changing an entry keeps the others; adding appends a blank row", async () => {
    const user = userEvent.setup();
    await renderSetting({ entries: [{ chain_id: "c9" }, { model_id: "m1" }] });
    await user.selectOptions(screen.getByLabelText("Entry 2 model"), "m2");
    expect(last()).toEqual([{ chain_id: "c9" }, { model_id: "m2" }]);
    await user.click(screen.getByRole("button", { name: "Add model or chain" }));
    expect(last()).toEqual([{ chain_id: "c9" }, { model_id: "m2" }, { model_id: "" }]);
  });

  it("hints, as a polite status, when an entry is listed twice (pickers never offer a held model)", async () => {
    const user = userEvent.setup();
    await renderSetting({ entries: [{ model_id: "m1" }, { model_id: "m2" }] });
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
    // The second row's picker does not offer the model the first row holds.
    expect(
      Array.from((screen.getByLabelText("Entry 2 model") as HTMLSelectElement).options).map(
        (o) => o.value
      )
    ).not.toContain("m1");
    cleanup();

    // A list that already repeats an entry (loaded so) says so, as a `status`.
    await renderSetting({ entries: [{ model_id: "m1" }, { model_id: "m1" }] });
    // A pre-save hint is a `status`, never an `alert`.
    expect(screen.getByRole("status")).toHaveTextContent(SETTING_RULE_TEXT.duplicate_model);
    expect(screen.queryByRole("alert")).toBeNull();
    // Removing the repeat clears the hint.
    await user.click(screen.getAllByRole("button", { name: /^Remove / })[1]);
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
  });

  it("hints that a required setting needs at least one model", async () => {
    await renderSetting({ entries: [], required: true });
    expect(screen.getByTestId("setting-hint")).toHaveTextContent(SETTING_RULE_TEXT.empty_list);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("does not hint an empty list when the setting is optional", async () => {
    await renderSetting({ entries: [] });
    expect(screen.getByTestId("setting-hint")).toBeEmptyDOMElement();
  });

  it("shows the server's refusal, worded by its code, as an alert", async () => {
    await renderSetting({ entries: [{ model_id: "m1" }], error: "unknown_chain" });
    expect(screen.getByRole("alert")).toHaveTextContent(SETTING_RULE_TEXT.unknown_chain);
    expect(screen.getByTestId("setting-problem")).toHaveTextContent(
      SETTING_RULE_TEXT.unknown_chain
    );
  });
});
