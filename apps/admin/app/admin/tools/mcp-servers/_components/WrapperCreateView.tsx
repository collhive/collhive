"use client";

import { ChevronLeft } from "lucide-react";
import { useState } from "react";
import { Btn } from "@/app/admin/_components/Btn";
import { ManualWrapperForm } from "@/app/admin/tools/api-wrappers/_components/ManualWrapperForm";
import { OpenApiImportForm } from "@/app/admin/tools/api-wrappers/_components/OpenApiImportForm";

type CreateStep = "picker" | "openapi" | "manual";

export function WrapperCreateView({
  onCreated,
  onCancel,
  embedded = false,
}: {
  onCreated: () => void;
  onCancel: () => void;
  /** Drops the picker step's own top "‹ Cancel API Wrapper" bar — the caller already renders a
   * kind-card row carrying that exact affordance (the selected card
   * IS the "API Wrapper" label, and its own Cancel/switch-kind is one
   * click away), so the duplicate bar + duplicate Cancel button was
   * leftover detail-pane chrome once this view stopped being swapped
   * into a whole detail pane. The two DEEPER steps (openapi/manual)
   * keep their own "‹ Back" bar regardless — there is no other way
   * back to the picker once one of them is entered. */
  embedded?: boolean;
}) {
  const [step, setStep] = useState<CreateStep>("picker");
  const [pickerChoice, setPickerChoice] = useState<"openapi" | "manual">("openapi");

  if (step === "openapi") {
    return (
      <div className="flex h-full flex-col overflow-hidden">
        <div
          className="flex shrink-0 items-center gap-2 border-b px-8 py-3"
          style={{ borderColor: "var(--color-border-dark)" }}
        >
          <button
            type="button"
            onClick={() => setStep("picker")}
            className="flex items-center gap-1 text-xs transition-opacity hover:opacity-70"
            style={{ color: "var(--color-text-muted)" }}
            aria-label="Back to wrapper type picker"
          >
            <ChevronLeft size={13} />
            Back
          </button>
          <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            Import from OpenAPI spec
          </span>
        </div>
        <div className="flex-1 overflow-y-auto p-4 sm:p-8">
          <OpenApiImportForm onCreated={onCreated} />
        </div>
      </div>
    );
  }

  if (step === "manual") {
    return (
      <div className="flex h-full flex-col overflow-hidden">
        <div
          className="flex shrink-0 items-center gap-2 border-b px-8 py-3"
          style={{ borderColor: "var(--color-border-dark)" }}
        >
          <button
            type="button"
            onClick={() => setStep("picker")}
            className="flex items-center gap-1 text-xs transition-opacity hover:opacity-70"
            style={{ color: "var(--color-text-muted)" }}
            aria-label="Back to wrapper type picker"
          >
            <ChevronLeft size={13} />
            Back
          </button>
          <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            New manual wrapper
          </span>
        </div>
        <div className="flex-1 overflow-y-auto p-4 sm:p-8">
          <ManualWrapperForm onSaved={onCreated} onCancel={() => setStep("picker")} />
        </div>
      </div>
    );
  }

  // ── Picker step ──────────────────────────────────────────────────────────────
  return (
    <div className="flex h-full flex-col overflow-hidden">
      {!embedded && (
        <div
          className="flex shrink-0 items-center gap-2 border-b px-8 py-3"
          style={{ borderColor: "var(--color-border-dark)" }}
        >
          <button
            type="button"
            onClick={onCancel}
            className="flex items-center gap-1 text-xs transition-opacity hover:opacity-70"
            style={{ color: "var(--color-text-muted)" }}
            aria-label="Cancel adding API wrapper"
          >
            <ChevronLeft size={13} />
            Cancel
          </button>
          <span className="text-xs" style={{ color: "var(--color-text-muted)" }}>
            API Wrapper
          </span>
        </div>
      )}
      <div className="flex flex-1 items-center justify-center overflow-y-auto p-4 sm:p-8">
        <div className="w-full max-w-sm">
          <h2
            className="mb-1 text-base font-semibold text-[var(--color-text-primary)]"
            data-agent-id="wrapper-create-heading"
          >
            Add API Wrapper
          </h2>
          <p className="mb-5 text-xs" style={{ color: "var(--color-text-muted)" }}>
            Choose how to define your wrapper.
          </p>

          <div className="flex flex-col gap-2">
            {(
              [
                {
                  key: "openapi" as const,
                  label: "OpenAPI spec",
                  desc: "Import from a .json or .yaml spec file or URL",
                },
                {
                  key: "manual" as const,
                  label: "Manual definition",
                  desc: "Define HTTP or CLI operations by hand",
                },
              ] as const
            ).map(({ key, label, desc }) => (
              <button
                key={key}
                type="button"
                onClick={() => setPickerChoice(key)}
                aria-pressed={pickerChoice === key}
                className="flex items-start gap-3 rounded-none border p-3 text-left transition-colors"
                style={{
                  borderColor:
                    pickerChoice === key
                      ? "var(--color-warm-authority)"
                      : "var(--color-border-dark)",
                  background:
                    pickerChoice === key
                      ? "color-mix(in srgb, var(--color-warm-authority) 8%, transparent)"
                      : "transparent",
                }}
              >
                <span
                  className="mt-0.5 h-3.5 w-3.5 shrink-0 rounded-full border-2"
                  style={{
                    borderColor:
                      pickerChoice === key
                        ? "var(--color-warm-authority)"
                        : "var(--color-text-muted)",
                    background:
                      pickerChoice === key ? "var(--color-warm-authority)" : "transparent",
                  }}
                />
                <div>
                  <p
                    className="text-sm font-medium"
                    style={{
                      color:
                        pickerChoice === key
                          ? "var(--color-accent-text)"
                          : "var(--color-text-primary)",
                    }}
                  >
                    {label}
                  </p>
                  <p className="mt-0.5 text-xs" style={{ color: "var(--color-text-muted)" }}>
                    {desc}
                  </p>
                </div>
              </button>
            ))}
          </div>

          <div className="mt-5 flex gap-2">
            <Btn
              data-agent-id="btn-wrapper-create-continue"
              onClick={() => setStep(pickerChoice === "openapi" ? "openapi" : "manual")}
            >
              Continue
            </Btn>
            <Btn variant="ghost" onClick={onCancel}>
              Cancel
            </Btn>
          </div>
        </div>
      </div>
    </div>
  );
}
