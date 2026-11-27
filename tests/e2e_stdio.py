"""End-to-end smoke test over real MCP stdio, the way VS Code runs the server.

VS Code asks for the PAT itself (mcp.json `inputs`) and starts the server with BITBUCKET_PAT in
its environment, either directly (`python src/main.py`) or in Docker, whose entrypoint is the
same `main()` (here started as `python -m bitbucket_server_mcp`). A fake Bitbucket runs locally.

Run: python tests/e2e_stdio.py
"""

import asyncio
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

TOKEN = "e2e-token"
PROJECT_ROOT = Path(__file__).resolve().parents[1]


class FakeBitbucket(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, body, headers=None):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            return self._send(401, {"errors": [{"message": "Authentication failed"}]})
        path = self.path.split("?")[0]
        if path == "/rest/api/1.0/application-properties":
            return self._send(200, {"version": "8.19.1", "displayName": "Bitbucket"})
        if path == "/rest/api/1.0/projects":
            return self._send(200, {"values": [{"key": "PROJ"}], "isLastPage": True}, {"X-AUSERNAME": "e2e-user"})
        return self._send(404, {"errors": [{"message": f"No route {path}"}]})


def server_env(port: int, pat: str | None) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("BITBUCKET_PAT", "BITBUCKET_TOKEN")}
    env.update(
        BITBUCKET_URL=f"http://127.0.0.1:{port}",
        PYTHONPATH=str(PROJECT_ROOT / "src"),
        NO_PROXY="127.0.0.1,localhost",
        no_proxy="127.0.0.1,localhost",
    )
    if pat is not None:
        env["BITBUCKET_PAT"] = pat  # the value of ${input:bitbucket-pat}
    return env


async def run(args: list[str], port: int, pat: str | None) -> tuple[int, str]:
    params = StdioServerParameters(command=sys.executable, args=args, env=server_env(port, pat))
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            res = await session.call_tool("bitbucket_check_connection", {})
            text = res.content[0].text.replace("\n", " ")
            if pat:
                assert pat not in text, "the token must never appear in a result"
            return len(tools), ("ERROR: " if res.is_error else "") + text


async def main() -> int:
    httpd = HTTPServer(("127.0.0.1", 0), FakeBitbucket)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_port
    venv_style = [str(PROJECT_ROOT / "src" / "main.py")]  # python src/main.py
    docker_style = ["-m", "bitbucket_server_mcp"]  # same main() as the Docker entrypoint

    for label, args in (("python src/main.py", venv_style), ("docker entrypoint", docker_style)):
        n, out = await run(args, port, TOKEN)
        print(f"{label} (good PAT) -> {n} tools, {out}")
        assert n == 17 and not out.startswith("ERROR") and "e2e-user" in out

    n, out = await run(venv_style, port, "typo-token")
    print("wrong PAT ->", out)
    assert out.startswith("ERROR") and "re-enter the 'bitbucket-pat' input" in out

    n, out = await run(venv_style, port, None)
    print("no PAT ->", out)
    assert out.startswith("ERROR") and "BLOCKED: no Bitbucket Personal Access Token" in out

    httpd.shutdown()
    print("E2E OK")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
