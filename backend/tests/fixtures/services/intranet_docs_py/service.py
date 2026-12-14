"""Intranet documents, read as the employee who asks (Python, per-user sign-in).

Each employee stores their own username and password under Connected
Integrations; the platform sends them in on stdin for every call, and the
service signs in to the intranet with HTTP Basic as that employee. Nothing is
shared and nothing is kept between calls.
"""

import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from base64 import b64encode

from collhive import CredentialRejected, ToolError, tool

# The intranet's address. It must also be in the service's network allowlist.
BASE_URL = "https://intranet.example.com:8443"
TIMEOUT_SECONDS = 20


def _get(context, path: str) -> dict:
    username, password = context.credential.basic()
    token = b64encode(f"{username}:{password}".encode()).decode()
    request = urllib.request.Request(BASE_URL + path, headers={"Accept": "application/json"})
    # Unredirected: urllib copies ordinary headers onto a redirect, to another host
    # too, which would hand this employee's password to wherever the intranet
    # points. An unredirected header is sent to the first URL only.
    request.add_unredirected_header("Authorization", f"Basic {token}")
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 401:
            # The intranet refused this employee's credential: say so, so the
            # platform stops retrying it and asks them to replace it.
            raise CredentialRejected(
                "The intranet refused the stored username and password."
            ) from error
        if error.code == 404:
            raise ToolError("There is no such document.") from error
        raise ToolError(f"The intranet answered HTTP {error.code}.") from error
    except (urllib.error.URLError, TimeoutError, http.client.HTTPException) as error:
        # HTTPException covers a connection closed mid-answer (RemoteDisconnected).
        raise ToolError(f"The intranet could not be reached: {error}") from error
    except ValueError as error:  # json.JSONDecodeError: not the JSON this service expects
        raise ToolError("The intranet answered with something that is not JSON.") from error


@tool(read_only=True)
def whoami(context):
    """Say which employee the intranet signs this call in as."""
    return _get(context, "/whoami")


@tool(read_only=True)
def get_document(context, name: str):
    """Read one intranet document by name.

    Args:
        name: The document's name, for example "handbook".
    """
    return _get(context, "/documents/" + urllib.parse.quote(name, safe=""))
