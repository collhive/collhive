/**
 * Sociable tests for the shared schema->fields renderer (extracted
 * from `NewAutomationForm`, consumed by BOTH it and
 * `AutomationStepConfigPanel`). No external seams.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import SchemaParamFields from "./SchemaParamFields";

describe("SchemaParamFields", () => {
  it('renders "this block has no settings" for a schema with zero properties', () => {
    render(<SchemaParamFields schema={{ properties: {} }} values={{}} onChange={vi.fn()} />);
    expect(screen.getByText("This block has no settings.")).toBeTruthy();
  });

  it("renders the same message for a null/undefined schema", () => {
    render(<SchemaParamFields schema={null} values={{}} onChange={vi.fn()} />);
    expect(screen.getByText("This block has no settings.")).toBeTruthy();
  });

  it("renders one field per declared property, labelled by title, falling back to the key", () => {
    render(
      <SchemaParamFields
        schema={{
          properties: {
            focus: { type: "string", title: "Focus" },
            untitled_key: { type: "string" },
          },
        }}
        values={{}}
        onChange={vi.fn()}
      />
    );
    expect(screen.getByLabelText("Focus")).toBeTruthy();
    expect(screen.getByLabelText(/untitled_key/)).toBeTruthy();
  });

  it("shows the schema description alongside the label", () => {
    render(
      <SchemaParamFields
        schema={{
          properties: { focus: { type: "string", title: "Focus", description: "what to cover" } },
        }}
        values={{}}
        onChange={vi.fn()}
      />
    );
    expect(screen.getByText(/what to cover/)).toBeTruthy();
  });

  it("reflects the given value and calls onChange with (key, newValue)", () => {
    const onChange = vi.fn();
    render(
      <SchemaParamFields
        schema={{ properties: { focus: { type: "string", title: "Focus" } } }}
        values={{ focus: "sales" }}
        onChange={onChange}
      />
    );
    const field = screen.getByLabelText("Focus");
    expect(field).toHaveProperty("value", "sales");

    fireEvent.change(field, { target: { value: "marketing" } });
    expect(onChange).toHaveBeenCalledWith("focus", "marketing");
  });

  it("disables every field when disabled=true", () => {
    render(
      <SchemaParamFields
        schema={{ properties: { focus: { type: "string", title: "Focus" } } }}
        values={{}}
        onChange={vi.fn()}
        disabled
      />
    );
    expect(screen.getByLabelText("Focus")).toBeDisabled();
  });

  it("renders a fieldError message under the matching field only", () => {
    render(
      <SchemaParamFields
        schema={{
          properties: {
            focus: { type: "string", title: "Focus" },
            other: { type: "string", title: "Other" },
          },
        }}
        values={{}}
        onChange={vi.fn()}
        fieldErrors={{ focus: "Focus is required" }}
      />
    );
    expect(screen.getByText("Focus is required")).toBeTruthy();
  });

  it("wires registerField's ref/onFocus per field when provided", () => {
    const onFocus = vi.fn();
    const registerField = vi.fn(() => ({ ref: vi.fn(), onFocus }));
    render(
      <SchemaParamFields
        schema={{ properties: { focus: { type: "string", title: "Focus" } } }}
        values={{}}
        onChange={vi.fn()}
        registerField={registerField}
      />
    );
    expect(registerField).toHaveBeenCalledWith("focus");
    fireEvent.focus(screen.getByLabelText("Focus"));
    expect(onFocus).toHaveBeenCalled();
  });
});
