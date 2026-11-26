# main.py
# Entry point, same pattern as the "Build Your Own JIRA MCP Server" tutorial (Step 6/7):
#
#   uv --directory <ABSOLUTE PATH TO THIS PROJECT> run src/main.py
#
# The tools live in src/bitbucket_server_mcp/server.py (an `MCPServer` from `mcp.server`,
# with `@mcp.tool()` functions wrapping the Bitbucket Server REST API via httpx2).
from bitbucket_server_mcp.server import main, mcp  # noqa: F401  (mcp exported for `mcp dev`)

if __name__ == "__main__":
    main()  # runs mcp.run(transport="stdio")
