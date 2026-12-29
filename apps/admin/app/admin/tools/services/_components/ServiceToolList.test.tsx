/**
 * The service tool list marks an input that takes a secret (`x-collhive-secret`), by name.
 * No seams: a pure presentational component.
 */
import type { ServiceToolResponse } from "@collhive/types";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { ServiceToolList } from "./ServiceToolList";

const tool = (over: Partial<ServiceToolResponse>): ServiceToolResponse =>
  ({
    name: "sign_in",
    description: "Sign in",
    input_schema: { type: "object", properties: {} },
    read_only: false,
    destructive: false,
    enabled: true,
    ...over,
  }) as ServiceToolResponse;

describe("ServiceToolList — Takes a secret", () => {
  it("marks each secret input of a tool", () => {
    render(
      <ServiceToolList
        tools={[
          tool({
            input_schema: {
              type: "object",
              properties: {
                user: { type: "string" },
                password: { type: "string", "x-collhive-secret": true },
                code: { type: "string", "x-collhive-secret": true },
              },
            },
          }),
          tool({ name: "search" }),
        ]}
      />
    );
    expect(screen.getByText("Takes a secret: password")).toBeInTheDocument();
    expect(screen.getByText("Takes a secret: code")).toBeInTheDocument();
    expect(screen.getAllByText(/Takes a secret/)).toHaveLength(2);
  });
});
