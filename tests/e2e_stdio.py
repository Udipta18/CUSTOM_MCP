"""End-to-end smoke test over real MCP stdio, with NO token configured.

Scenario A - client without elicitation support (e.g. Claude Desktop today):
    server starts -> opens the login page in the "browser" -> user pastes PAT -> tool call succeeds.
Scenario B - client with URL elicitation support:
    tool call -> client is asked to show the login link -> user pastes PAT -> tool call succeeds.

The "browser" is a script set via $BROWSER that records the URL; the "user" posts the form.
Run: python tests/e2e_stdio.py
"""

import asyncio
import json
import os
import re
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx2
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

TOKEN = "e2e-token"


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


def user_pastes_token(url: str, token: str) -> str:
    with httpx2.Client(trust_env=False) as c:
        page = c.get(url)
        nonce = re.search(r'name="nonce" value="([^"]+)"', page.text).group(1)
        return c.post(url, data={"nonce": nonce, "token": token, "remember": "on"}).text


def server_env(bitbucket_port: int, browser_log: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("BITBUCKET_PAT", "BITBUCKET_TOKEN")}
    env.update(
        BITBUCKET_URL=f"http://127.0.0.1:{bitbucket_port}",
        BROWSER=f"{sys.executable} -c \"import sys; open(r'{browser_log}', 'a').write(sys.argv[1] + chr(10))\" %s",
        PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring",  # never touch a real credential store
        BITBUCKET_LOGIN_WAIT_SECONDS="30",
        NO_PROXY="127.0.0.1,localhost",
        no_proxy="127.0.0.1,localhost",
    )
    return env


def wait_for_url(log: Path, timeout: float = 10) -> str:
    end = time.time() + timeout
    while time.time() < end:
        if log.exists() and log.read_text().strip():
            return log.read_text().strip().splitlines()[-1]
        time.sleep(0.1)
    raise AssertionError("server never opened the login page")


async def scenario_a(port: int, tmp: Path) -> None:
    log = tmp / "browser_a.txt"
    params = StdioServerParameters(command=sys.executable, args=["-m", "bitbucket_server_mcp"], env=server_env(port, log))
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            url = await asyncio.to_thread(wait_for_url, log)  # opened on connect, before any tool call
            print("A: login page opened on connect ->", url.split("/login/")[0] + "/login/<nonce>")
            call = asyncio.create_task(session.call_tool("bitbucket_check_connection", {}))
            await asyncio.sleep(0.5)
            assert not call.done(), "tool should be waiting for the PAT"
            page = await asyncio.to_thread(user_pastes_token, url, "wrong-token")
            assert "rejected" in page
            page = await asyncio.to_thread(user_pastes_token, url, TOKEN)
            assert "e2e-user" in page and TOKEN not in page
            res = await call
            print("A: check_connection ->", res.content[0].text.replace("\n", " "))
            assert not res.is_error and '"token_source": "login page"' in res.content[0].text
            assert TOKEN not in res.content[0].text


async def scenario_b(port: int, tmp: Path) -> None:
    log = tmp / "browser_b.txt"
    env = server_env(port, log)
    env["BITBUCKET_PROMPT_ON_START"] = "false"
    seen = {}

    async def on_elicit(ctx, params):
        assert isinstance(params, types.ElicitRequestURLParams), "must use URL mode for secrets"
        seen["url"], seen["message"] = params.url, params.message
        asyncio.get_running_loop().run_in_executor(None, user_pastes_token, params.url, TOKEN)
        return types.ElicitResult(action="accept")

    params = StdioServerParameters(command=sys.executable, args=["-m", "bitbucket_server_mcp"], env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, elicitation_callback=on_elicit) as session:
            await session.initialize()
            res = await session.call_tool("bitbucket_list_projects", {})
            print("B: elicitation message ->", seen["message"])
            assert not res.is_error and "PROJ" in res.content[0].text
            assert not log.exists(), "server should not pop a browser when the client shows the link"
            print("B: list_projects -> ok (via URL elicitation)")


PROJECT_ROOT = str(Path(__file__).resolve().parents[1])


async def scenario_vscode(port: int, tmp: Path, pat: str) -> str:
    """What VS Code does with mcp.json `inputs`: it prompts for the PAT itself, then starts the
    server - here with the exact command from the tutorial's Step 7:
        uv --directory <ABSOLUTE PATH TO MCP PROJECT ROOT> run src/main.py"""
    log = tmp / f"browser_vscode_{pat}.txt"
    env = server_env(port, log)
    env["BITBUCKET_PAT"] = pat  # value of ${input:bitbucket-pat}
    params = StdioServerParameters(command="uv", args=["--directory", PROJECT_ROOT, "run", "src/main.py"], env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            res = await session.call_tool("bitbucket_check_connection", {})
            await asyncio.sleep(0.3)
            assert not log.exists(), "no browser page when VS Code supplied the PAT"
            assert pat not in res.content[0].text
            return ("ERROR: " if res.is_error else "") + res.content[0].text.replace("\n", " ")


async def main() -> int:
    httpd = HTTPServer(("127.0.0.1", 0), FakeBitbucket)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory() as d:
        out = await scenario_vscode(httpd.server_port, Path(d), TOKEN)
        print("VS Code (good PAT) ->", out)
        assert '"token_source": "environment variable"' in out and "e2e-user" in out
        out = await scenario_vscode(httpd.server_port, Path(d), "typo-token")
        print("VS Code (wrong PAT) ->", out)
        assert out.startswith("ERROR") and "re-enter the 'bitbucket-pat' input" in out
        await scenario_a(httpd.server_port, Path(d))
        await scenario_b(httpd.server_port, Path(d))
    httpd.shutdown()
    print("E2E OK")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
