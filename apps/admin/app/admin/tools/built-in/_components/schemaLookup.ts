import type { ToolOut } from "@collhive/types";

/** The built-in server's synthesised manifest as the page loaded it. */
export interface SchemaLookup {
  /** null while loading (or after a failure). */
  manifest: ToolOut[] | null;
  error: boolean;
}

/** What a card's "Input schema" disclosure shows for `name`: the schema, or why there is none. */
export function toolSchemaView(
  { manifest, error }: SchemaLookup,
  name: string
): { schema?: Record<string, unknown> | null; note?: string } {
  if (error) return { note: "The input schema could not be loaded." };
  if (manifest === null) return { note: "Loading the input schema…" };
  const found = manifest.find((t) => t.name === name);
  if (!found)
    return { note: "This tool is not in the server's manifest, so it has no input schema here." };
  return { schema: found.input_schema };
}
