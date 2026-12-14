"""Built-in tools: the code-defined tool library (decision 2026-10-20).

A built-in tool ships with the product and runs in-process — no MCP
transport, no OAuth, no identity proxy. The library is the ``BuiltinTool``
enum (``backend/db/constants.py``) plus the registry in ``registry.py``;
tool names, input schemas and handlers live in code. It is exposed as ONE
``mcp_servers`` row of kind ``builtin`` (seeded at boot,
``backend.services.builtin_tools.ensure_builtin_server``) whose manifest is
synthesised from the registry (``registry.builtin_manifest``), so personas
attach it through the unchanged ``persona_servers`` and the access gate,
security profiles, audit and the mutating classification all work as for any
server. A call still goes through the chokepoint
(``backend/agents/groups/base.py``); only the transport at its end differs
(``dispatch.dispatch_builtin_tool``).

Adding a tool: one ``BuiltinTool`` member, one registry entry (and a settings
model if it has settings), and a migration widening
``ck_builtin_tool_settings_tool``.
"""
