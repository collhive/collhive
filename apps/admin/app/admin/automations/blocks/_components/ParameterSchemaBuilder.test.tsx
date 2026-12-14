/**
 * Sociable tests for ParameterSchemaBuilder component and its helper functions.
 *
 * Tests:
 *  1. buildSchemaFromRows — correctly produces {properties, required} from rows.
 *  2. parseSchemaToRows — round-trips an existing schema back into rows.
 *  3. Component interaction — adding a row and toggling required produces the right schema.
 *
 * External seams mocked: none (pure functions + real React rendering).
 */
import { act, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it } from "vitest";
import type { ParameterSchema, ParamRow } from "./ParameterSchemaBuilder";
import {
  buildSchemaFromRows,
  ParameterSchemaBuilder,
  parseSchemaToRows,
} from "./ParameterSchemaBuilder";

// ── buildSchemaFromRows ────────────────────────────────────────────────────────

describe("buildSchemaFromRows", () => {
  it("produces correct {properties, required} from rows", () => {
    const rows: ParamRow[] = [
      { _id: "1", name: "topic", type: "string", required: true, description: "The topic" },
      { _id: "2", name: "count", type: "number", required: false, description: "" },
      { _id: "3", name: "verbose", type: "boolean", required: false, description: "Verbose mode" },
    ];
    const schema = buildSchemaFromRows(rows);
    expect(schema.required).toEqual(["topic"]);
    expect(schema.properties.topic).toEqual({ type: "string", description: "The topic" });
    expect(schema.properties.count).toEqual({ type: "number" });
    expect(schema.properties.verbose).toEqual({ type: "boolean", description: "Verbose mode" });
  });

  it("skips rows with blank names", () => {
    const rows: ParamRow[] = [
      { _id: "1", name: "", type: "string", required: true, description: "" },
      { _id: "2", name: "foo", type: "string", required: false, description: "" },
    ];
    const schema = buildSchemaFromRows(rows);
    expect(Object.keys(schema.properties)).toEqual(["foo"]);
    expect(schema.required).toEqual([]);
  });

  it("returns empty schema for empty rows", () => {
    const schema = buildSchemaFromRows([]);
    expect(schema).toEqual({ properties: {}, required: [] });
  });

  it("omits description when empty", () => {
    const rows: ParamRow[] = [
      { _id: "1", name: "x", type: "string", required: false, description: "" },
    ];
    const schema = buildSchemaFromRows(rows);
    expect(schema.properties.x).toEqual({ type: "string" });
    expect("description" in schema.properties.x).toBe(false);
  });
});

// ── parseSchemaToRows ──────────────────────────────────────────────────────────

describe("parseSchemaToRows", () => {
  it("round-trips a schema back to rows", () => {
    const schema: ParameterSchema = {
      properties: {
        topic: { type: "string", description: "The topic" },
        count: { type: "number" },
      },
      required: ["topic"],
    };
    const rows = parseSchemaToRows(schema as Record<string, unknown>);
    expect(rows).toHaveLength(2);
    const topicRow = rows.find((r) => r.name === "topic");
    expect(topicRow).toBeTruthy();
    expect(topicRow?.required).toBe(true);
    expect(topicRow?.description).toBe("The topic");
    const countRow = rows.find((r) => r.name === "count");
    expect(countRow?.required).toBe(false);
    expect(countRow?.type).toBe("number");
  });

  it("returns empty array for null/undefined schema", () => {
    expect(parseSchemaToRows(null)).toEqual([]);
    expect(parseSchemaToRows(undefined)).toEqual([]);
  });

  it("returns empty array when properties is missing", () => {
    expect(parseSchemaToRows({ required: [] } as Record<string, unknown>)).toEqual([]);
  });
});

// ── Component interaction ──────────────────────────────────────────────────────

function ControlledBuilder() {
  const [rows, setRows] = useState<ParamRow[]>([]);
  const schema = buildSchemaFromRows(rows);
  return (
    <div>
      <ParameterSchemaBuilder rows={rows} onChange={setRows} />
      <pre data-testid="schema-output">{JSON.stringify(schema)}</pre>
    </div>
  );
}

describe("ParameterSchemaBuilder component", () => {
  it("starts with no rows", () => {
    render(<ControlledBuilder />);
    expect(screen.queryAllByTestId("param-row")).toHaveLength(0);
    expect(screen.getByText(/No parameters defined/)).toBeInTheDocument();
  });

  it("adds a row when 'Add parameter' is clicked", async () => {
    render(<ControlledBuilder />);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /add parameter/i }));
    });
    expect(screen.getAllByTestId("param-row")).toHaveLength(1);
  });

  it("produces correct schema after filling in a row", async () => {
    render(<ControlledBuilder />);

    // Add a row
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /add parameter/i }));
    });

    // Fill in name
    const nameInput = screen.getByPlaceholderText("param_name");
    await act(async () => {
      fireEvent.change(nameInput, { target: { value: "topic" } });
    });

    // Fill in description
    const descInput = screen.getByPlaceholderText("Optional description");
    await act(async () => {
      fireEvent.change(descInput, { target: { value: "The topic" } });
    });

    // Toggle required checkbox
    const checkbox = screen.getByRole("checkbox");
    await act(async () => {
      fireEvent.click(checkbox);
    });

    const output = JSON.parse(
      screen.getByTestId("schema-output").textContent ?? "{}"
    ) as ParameterSchema;
    expect(output.required).toContain("topic");
    expect(output.properties.topic).toMatchObject({ type: "string", description: "The topic" });
  });

  it("removes a row when the trash button is clicked", async () => {
    render(<ControlledBuilder />);

    // Add two rows
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /add parameter/i }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /add parameter/i }));
    });
    expect(screen.getAllByTestId("param-row")).toHaveLength(2);

    // Remove first row
    const removeBtns = screen.getAllByRole("button", { name: "Remove parameter" });
    await act(async () => {
      fireEvent.click(removeBtns[0]);
    });
    expect(screen.getAllByTestId("param-row")).toHaveLength(1);
  });
});
