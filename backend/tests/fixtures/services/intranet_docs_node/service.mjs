// Intranet documents, read as the employee who asks (Node, per-user bearer token).
//
// Each employee stores their own API token under Connected Integrations; the
// platform sends it in on stdin for every call, and the service presents it to
// the intranet as a bearer token. Nothing is shared and nothing is kept between
// calls.
import { tool, ToolError, CredentialRejected } from "collhive";

// The intranet's address. It must also be in the service's network allowlist.
const BASE_URL = "https://intranet.example.com:8443";
const TIMEOUT_MS = 20000;

async function get(context, path) {
  let response;
  try {
    response = await fetch(BASE_URL + path, {
      headers: {
        Authorization: `Bearer ${context.credential.value}`,
        Accept: "application/json",
      },
      // Node's fetch drops the Authorization header on a redirect to another
      // origin; "error" refuses redirects altogether, which is safer still.
      redirect: "error",
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  } catch (error) {
    throw new ToolError(`The intranet could not be reached: ${error.cause?.code ?? error.name}`);
  }
  if (response.status === 401) {
    // The intranet refused this employee's token: say so, so the platform stops
    // retrying it and asks them to replace it.
    throw new CredentialRejected("The intranet refused the stored token.");
  }
  if (response.status === 404) throw new ToolError("There is no such document.");
  if (!response.ok) throw new ToolError(`The intranet answered HTTP ${response.status}.`);
  try {
    return await response.json();
  } catch (error) {
    throw new ToolError("The intranet answered with something that is not JSON.");
  }
}

export const whoami = tool(
  {
    description: "Say which employee the intranet signs this call in as.",
    readOnly: true,
    parameters: {},
  },
  async (context) => get(context, "/whoami"),
);

export const get_document = tool(
  {
    description: "Read one intranet document by name.",
    readOnly: true,
    parameters: {
      name: { type: "string", description: 'The document\'s name, for example "handbook".' },
    },
  },
  async (context, args) => get(context, "/documents/" + encodeURIComponent(args.name)),
);
