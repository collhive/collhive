# Time and time zones (MCP server)

An existing stdio MCP server, `mcp-server-time`, run by CollHive's bridge inside the service sandbox,
once per call. Its package is pinned in `launch.yaml` and installed when the image is built; nothing
is fetched at call time. It needs no network and no credential.
