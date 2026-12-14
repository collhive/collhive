/**
 * Sociable tests for ModelEditorFields — carries forward test coverage lost
 * when AddEditModelModal.test.tsx was deleted for the InlineEditorBand
 * migration: the modality gate (Audio/
 * Video disabled, not yet wired end to end) and the
 * edit-mode identifier lock (an existing model's `model_identifier` is
 * immutable) must both still go red if the underlying behaviour breaks.
 *
 * External seams mocked: fetch (useClient's real client, never exercised
 * here — no Discover click) and next/navigation. useClient/AuthProvider run
 * for real, per the repo's sociable-testing convention.
 */

import { render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import type { ModelEditorTab } from "@/lib/modelEditorTabs";
import { EMPTY_MODEL_FORM, ModelEditorFields, type ModelFormState } from "./ModelEditorFields";

vi.hoisted(() => {
  vi.stubGlobal("fetch", vi.fn());
});

vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: vi.fn() })),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderFields(
  mode: "add" | "edit",
  form: ModelFormState = EMPTY_MODEL_FORM,
  tab: ModelEditorTab = "general"
) {
  return render(
    <Wrapper>
      <ModelEditorFields
        providerId="p1"
        mode={mode}
        form={form}
        onChange={vi.fn()}
        thinkingBudget={{ supported: true }}
        tab={tab}
        onTabChange={vi.fn()}
        errorTabs={new Set()}
      />
    </Wrapper>
  );
}

function checkbox(name: string): HTMLInputElement {
  return screen.getByRole("checkbox", { name }) as HTMLInputElement;
}

describe("ModelEditorFields — modality toggles", () => {
  it("enables the Image and Document checkboxes", () => {
    renderFields("add", EMPTY_MODEL_FORM, "reasoning");
    expect(checkbox("Image").disabled).toBe(false);
    expect(checkbox("Document").disabled).toBe(false);
  });

  it("disables the Audio and Video checkboxes (not yet supported end-to-end)", () => {
    renderFields("add", EMPTY_MODEL_FORM, "reasoning");
    expect(checkbox("Audio (not yet supported)").disabled).toBe(true);
    expect(checkbox("Video (not yet supported)").disabled).toBe(true);
  });
});

describe("ModelEditorFields — edit mode locks the identifier field", () => {
  it("add mode leaves the Model Identifier field editable", () => {
    renderFields("add");
    expect(screen.getByLabelText("Model Identifier")).not.toBeDisabled();
  });

  it("edit mode disables the Model Identifier field", () => {
    renderFields("edit", { ...EMPTY_MODEL_FORM, model_identifier: "claude-opus-4-5" });
    expect(screen.getByDisplayValue("claude-opus-4-5")).toBeDisabled();
  });
});
