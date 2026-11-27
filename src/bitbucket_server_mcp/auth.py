"""Where the Bitbucket Personal Access Token comes from: the BITBUCKET_PAT environment variable.

* VS Code fills it from the masked ``bitbucket-pat`` input in ``.vscode/mcp.json`` and keeps the
  value in its own secure storage.
* Docker receives it with ``docker run -e BITBUCKET_PAT`` (no value after ``-e``, so it is copied
  from VS Code's environment and never appears on a command line or in the image).

The token is read once at start-up, held in memory, sent only as ``Authorization: Bearer`` and
never logged or included in an error message. To change it, re-enter the input in VS Code and
restart the server.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

from mcp.server.mcpserver.exceptions import ToolError

TOKEN_ENV_VARS = ("BITBUCKET_PAT", "BITBUCKET_TOKEN")

NO_URL_MESSAGE = (
    "BLOCKED: BITBUCKET_URL is not set. Add it to the MCP server's env in .vscode/mcp.json "
    '(e.g. "BITBUCKET_URL": "https://bitbucket.your-company.com"), then restart the server.'
)
NO_TOKEN_MESSAGE = (
    "BLOCKED: no Bitbucket Personal Access Token. In .vscode/mcp.json set "
    '"BITBUCKET_PAT": "${input:bitbucket-pat}" in the server\'s env (with Docker also pass '
    '"-e", "BITBUCKET_PAT" in args), then restart the server.'
)
UNAUTHORIZED_MESSAGE = (
    "Unauthorized - Bitbucket rejected the PAT (expired, revoked or mistyped). In VS Code: open "
    "mcp.json, re-enter the 'bitbucket-pat' input (or rename its id to force a new prompt), then "
    "restart the bitbucket-server MCP server."
)


class BitbucketError(ToolError):
    """An expected failure whose message is safe to show to the model / user (never contains the token).

    Subclasses the SDK v2 `ToolError`, so MCPServer returns our message (BLOCKED, Unauthorized,
    Not found, ...) to the agent instead of a generic "Error executing tool"."""


def token_from_env(env: Mapping[str, str] = os.environ) -> str | None:
    """BITBUCKET_PAT, or BITBUCKET_TOKEN as an alternative name. None if neither is set."""
    for name in TOKEN_ENV_VARS:
        value = env.get(name, "").strip()
        if value:
            return value
    return None


def require_token(base_url: str, token: str | None) -> str:
    """Return the token, or raise a BLOCKED error that says exactly what to fix."""
    if not base_url:
        raise BitbucketError(NO_URL_MESSAGE)
    if not token:
        raise BitbucketError(NO_TOKEN_MESSAGE)
    return token
