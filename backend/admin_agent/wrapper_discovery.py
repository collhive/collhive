"""AI-assisted operation discovery for API wrappers.

Fetches documentation pages (or CLI help output) and runs an LLM extraction
pass to produce a structured list of operations suitable for pre-filling the
manual wrapper form. Crawl is bounded: same-origin only, max 1 level deep,
hard cap of 20 pages per run.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Literal
from urllib.parse import urljoin, urlparse
from uuid import UUID

import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel
from pydantic_ai import Agent

from backend.agents.backups import require_admin_agent_models
from backend.agents.llm import release_session_during_retry_waits, run_agent_with_retry_fallback
from backend.providers.registry import resolve_model

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

MAX_PAGES = 20
MAX_TEXT_CHARS = 50_000
REQUEST_TIMEOUT = 15.0


class DiscoveredOperation(BaseModel):
    name: str
    description: str = ""
    method: str | None = None
    path: str | None = None
    subcommand: str | None = None
    args_template: str | None = None
    parameters: list[dict] = []
    response_shape: dict | None = None
    enabled: bool = True


class DiscoveryResult(BaseModel):
    operations: list[DiscoveredOperation]
    notes: list[str] = []


async def discover_from_url(
    url: str,
    transport: Literal["http", "cli_subprocess"],
    follow_links: bool,
    db: AsyncSession,
    *,
    audit_event_id: UUID | None = None,
    seq: list[int] | None = None,
    usage_out: list[dict] | None = None,
) -> DiscoveryResult:
    pages = await _fetch_and_extract(url, follow_links=follow_links)
    if not pages:
        return DiscoveryResult(operations=[], notes=["Could not fetch any content from the URL."])

    combined = "\n\n---\n\n".join(f"[{p['url']}]\n{p['text']}" for p in pages)
    if len(combined) > MAX_TEXT_CHARS:
        combined = combined[:MAX_TEXT_CHARS] + "\n\n[... truncated ...]"

    notes: list[str] = []
    if len(pages) == MAX_PAGES:
        notes.append(f"Page cap ({MAX_PAGES}) reached — some docs may not have been scanned.")

    result = await _llm_extract(
        combined,
        transport,
        db,
        audit_event_id=audit_event_id,
        seq=seq,
        usage_out=usage_out,
    )
    result.notes = notes + result.notes
    return result


async def discover_from_cli_help(
    help_output: str,
    db: AsyncSession,
    *,
    audit_event_id: UUID | None = None,
    seq: list[int] | None = None,
    usage_out: list[dict] | None = None,
) -> DiscoveryResult:
    try:
        parsed = json.loads(help_output)
        ops = _structured_cli_help_to_operations(parsed)
        if ops:
            return DiscoveryResult(operations=ops)
    except (json.JSONDecodeError, TypeError):
        pass

    if len(help_output) > MAX_TEXT_CHARS:
        help_output = help_output[:MAX_TEXT_CHARS] + "\n\n[... truncated ...]"

    return await _llm_extract(
        help_output,
        "cli_subprocess",
        db,
        audit_event_id=audit_event_id,
        seq=seq,
        usage_out=usage_out,
    )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


async def _fetch_and_extract(url: str, *, follow_links: bool) -> list[dict]:
    pages: list[dict] = []
    visited: set[str] = set()
    queue: list[tuple[str, int]] = [(url, 0)]
    base_host = urlparse(url).netloc

    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT, follow_redirects=True) as client:
        while queue and len(pages) < MAX_PAGES:
            current_url, depth = queue.pop(0)
            if current_url in visited:
                continue
            visited.add(current_url)

            try:
                resp = await client.get(current_url)
                resp.raise_for_status()
            except Exception as exc:
                logger.debug("Skipping %s: %s", current_url, exc)
                continue

            content_type = resp.headers.get("content-type", "")
            if "html" not in content_type and "text" not in content_type:
                continue

            soup = BeautifulSoup(resp.text, "html.parser")
            for tag in soup(["script", "style", "nav", "footer", "aside", "header"]):
                tag.decompose()
            text = soup.get_text(separator="\n", strip=True)
            pages.append({"url": current_url, "text": text})

            if follow_links and depth < 1:
                for a in soup.find_all("a", href=True):
                    next_url = urljoin(current_url, a["href"]).split("#")[0]
                    if urlparse(next_url).netloc == base_host and next_url not in visited:
                        queue.append((next_url, depth + 1))

    return pages


async def _llm_extract(
    text: str,
    transport: Literal["http", "cli_subprocess"],
    db: AsyncSession,
    *,
    audit_event_id: UUID | None = None,
    seq: list[int] | None = None,
    usage_out: list[dict] | None = None,
) -> DiscoveryResult:
    resolved = await require_admin_agent_models(db, resolve=resolve_model)
    model, backups = resolved.model, resolved.backups

    if transport == "http":
        op_fields = (
            "- name: kebab-case identifier (e.g., 'list-pages', 'create-issue')\n"
            "- description: one-sentence summary\n"
            "- method: HTTP method (GET/POST/PUT/PATCH/DELETE)\n"
            "- path: URL path relative to the base URL (e.g., /users/{id})\n"
            "- parameters: list of {name, param_in (path/query/header/body), "
            "type (string/integer/number/boolean/object/array), description, required}\n"
            "- response_shape: representative JSON response object (optional)"
        )
    else:
        op_fields = (
            "- name: kebab-case identifier (e.g., 'list-drives', 'upload-file')\n"
            "- description: one-sentence summary\n"
            "- subcommand: the CLI subcommand (e.g., 'drive list')\n"
            "- args_template: argument template using {param} substitution "
            "(e.g., '--max-results {limit} --query {q}')\n"
            "- parameters: list of {name, param_in (path/query), "
            "type (string/integer/number/boolean/object/array), description, required}\n"
            "- response_shape: representative JSON response object (optional)"
        )

    prompt = (
        f"Extract all API operations from the following documentation for a "
        f"{'REST HTTP' if transport == 'http' else 'CLI'} integration.\n\n"
        f"For each distinct operation produce:\n{op_fields}\n\n"
        f"Return an empty operations list if no operations are clearly described. "
        f"Add a note for anything ambiguous or incomplete.\n\n"
        f"Documentation:\n{text}"
    )

    agent: Agent[None, DiscoveryResult] = Agent(model, output_type=DiscoveryResult)
    # A model retry's wait commits *db* first (the
    # caller's open session), so it is never held "idle in transaction".
    with release_session_during_retry_waits(db):
        result = await run_agent_with_retry_fallback(
            agent,
            prompt,
            backups=backups,
            audit_event_id=audit_event_id,
            seq=seq,
            actor="admin_agent",
            agent_purpose="wrapper_discovery",
            usage_out=usage_out,
        )
    return result.output


async def discover_single_operation(
    *,
    operation_name: str,
    base_url: str,
    transport: str,
    api_name: str | None,
    hint: str | None,
    url: str | None = None,
    db: AsyncSession,
    audit_event_id: UUID | None = None,
    seq: list[int] | None = None,
    usage_out: list[dict] | None = None,
) -> DiscoveredOperation:
    """Produce a single complete operation definition from the operation name and wrapper context.

    Uses the admin agent model (requires the Admin Assistant's model list).
    Raises ``ValueError`` if the model is not configured.
    """
    resolved = await require_admin_agent_models(db, resolve=resolve_model)
    model, backups = resolved.model, resolved.backups

    api_label = api_name or base_url or "the API"

    if transport == "http":
        op_fields = (
            "- name: exactly the name given (do not change it)\n"
            "- description: concise one-sentence summary of what the operation does\n"
            "- method: HTTP method (GET/POST/PUT/PATCH/DELETE)\n"
            "- path: URL path RELATIVE to base_url, using {paramName} placeholders for path "
            "parameters (e.g. /calendars/{calendarId}/events)\n"
            "- parameters: list of {name, param_in (path/query/header/body), "
            "type (string/integer/number/boolean/object/array), description, required} "
            "— use RFC3339 strings for date/time fields, note it in description\n"
            "- response_shape: representative JSON response object (optional)"
        )
        transport_context = "REST HTTP"
    else:
        op_fields = (
            "- name: exactly the name given (do not change it)\n"
            "- description: concise one-sentence summary of what the operation does\n"
            "- subcommand: the CLI subcommand (e.g. 'drive list')\n"
            "- args_template: argument template using {param} substitution "
            "(e.g. '--max-results {limit} --query {q}')\n"
            "- parameters: list of {name, param_in (path/query), "
            "type (string/integer/number/boolean/object/array), description, required}\n"
            "- response_shape: representative JSON response object (optional)"
        )
        transport_context = "CLI subprocess"

    hint_section = f"\n\nAdditional hint from the user: {hint}" if hint else ""

    grounding_section = ""
    if url:
        pages = await _fetch_and_extract(url, follow_links=False)
        if pages:
            doc_text = "\n\n".join(p["text"] for p in pages)
            if len(doc_text) > MAX_TEXT_CHARS:
                doc_text = doc_text[:MAX_TEXT_CHARS] + "\n\n[... truncated ...]"
            grounding_section = (
                "Reference documentation for this operation (treat as the source of truth; "
                "extract the method, path, parameters, and descriptions from it):\n\n"
                f"{doc_text}\n\n"
            )

    prompt = (
        f"{grounding_section}"
        f"You are an API expert. Produce the definition of ONE operation named "
        f"'{operation_name}' for the API '{api_label}' "
        f"(base URL: {base_url}, transport: {transport_context}).\n\n"
        f"For this operation produce:\n{op_fields}\n\n"
        f"Set name = '{operation_name}' exactly (do not alter it). "
        f"Use your knowledge of well-known APIs where applicable. "
        f"Fill in realistic defaults for any field you cannot determine precisely."
        f"{hint_section}"
    )

    agent: Agent[None, DiscoveredOperation] = Agent(model, output_type=DiscoveredOperation)
    # A model retry's wait commits *db* first (the
    # caller's open session), so it is never held "idle in transaction".
    with release_session_during_retry_waits(db):
        result = await run_agent_with_retry_fallback(
            agent,
            prompt,
            backups=backups,
            audit_event_id=audit_event_id,
            seq=seq,
            actor="admin_agent",
            agent_purpose="operation_autofill",
            usage_out=usage_out,
        )
    # Force the name to match what was requested regardless of model output.
    op = result.output
    op.name = operation_name
    return op


def _structured_cli_help_to_operations(data: object) -> list[DiscoveredOperation]:
    """Best-effort parse of a JSON CLI help structure into operations."""
    ops: list[DiscoveredOperation] = []

    commands: list = []
    if isinstance(data, list):
        commands = data
    elif isinstance(data, dict):
        commands = data.get("commands", data.get("subcommands", []))

    for cmd in commands:
        if not isinstance(cmd, dict):
            continue
        name = cmd.get("name", "")
        if not name:
            continue
        name_slug = name.lower().replace(" ", "-").replace("_", "-")
        params: list[dict] = []
        for flag in cmd.get("flags", cmd.get("options", [])):
            if isinstance(flag, dict) and flag.get("name"):
                params.append(
                    {
                        "name": flag["name"].lstrip("-").replace("-", "_"),
                        "param_in": "query",
                        "type": "string",
                        "description": flag.get("description", flag.get("help", "")),
                        "required": flag.get("required", False),
                    }
                )
        ops.append(
            DiscoveredOperation(
                name=name_slug,
                description=cmd.get("description", cmd.get("help", "")),
                subcommand=name,
                args_template=cmd.get("args_template", ""),
                parameters=params,
            )
        )
    return ops
