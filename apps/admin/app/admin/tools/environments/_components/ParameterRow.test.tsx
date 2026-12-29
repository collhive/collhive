/**
 * A workspace tool's parameter row marks an input that takes a secret (`x-collhive-secret`).
 * No seams: a pure presentational component.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { newParam } from "@/lib/executionEnvironments";
import { ParameterRow } from "./ParameterRow";

describe("ParameterRow — Takes a secret", () => {
  it("shows the badge only for a secret input", () => {
    const secret = { ...newParam(), name: "password", extra: { "x-collhive-secret": true } };
    const { rerender } = render(
      <ParameterRow toolIndex={0} index={0} param={secret} errors={{}} onChange={vi.fn()} />
    );
    expect(screen.getByText("Takes a secret")).toBeInTheDocument();
    rerender(
      <ParameterRow
        toolIndex={0}
        index={0}
        param={{ ...newParam(), name: "path" }}
        errors={{}}
        onChange={vi.fn()}
      />
    );
    expect(screen.queryByText("Takes a secret")).toBeNull();
  });
});
