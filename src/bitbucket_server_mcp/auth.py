"""Interactive PAT login for the Bitbucket MCP server.

When no token is available the server opens a small login page on 127.0.0.1 in the user's
browser. The user pastes their Personal Access Token there; it is verified against Bitbucket
and stored in the OS credential store (Windows Credential Manager / macOS Keychain / Secret
Service) so the next connection needs no prompt.

The token never travels through the MCP client or the chat / model context. Clients that
support MCP *URL elicitation* show a native "open this link" prompt; for other clients the
page is opened in the default browser automatically and the link is also returned in the
tool result.
"""

from __future__ import annotations

import asyncio
import html
import logging
import secrets
import sys
import threading
import time
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Protocol
from urllib.parse import parse_qs

import httpx2
from mcp.server.mcpserver.exceptions import ToolError

log = logging.getLogger(__name__)

KEYRING_SERVICE = "bitbucket-server-mcp"
STORE_NAME = {"win32": "Windows Credential Manager", "darwin": "macOS Keychain"}.get(sys.platform, "OS credential store")


class BitbucketError(ToolError):
    """An expected failure whose message is safe to show to the model / user (never contains the token).

    Subclasses the SDK v2 `ToolError`, so MCPServer returns our message (BLOCKED, Unauthorized,
    Not found, ...) to the agent instead of a generic "Error executing tool"."""


# --------------------------------------------------------------------------- storage


class TokenStore(Protocol):
    def get(self) -> str | None: ...
    def set(self, token: str) -> bool: ...
    def delete(self) -> None: ...


class KeyringStore:
    """Stores the PAT in the OS credential store, keyed by Bitbucket URL."""

    def __init__(self, base_url: str):
        self.account = base_url

    def _keyring(self):
        try:
            import keyring

            return keyring
        except Exception:  # pragma: no cover - keyring not installed
            return None

    def get(self) -> str | None:
        kr = self._keyring()
        if not kr:
            return None
        try:
            return kr.get_password(KEYRING_SERVICE, self.account) or None
        except Exception as exc:  # no backend available, locked keychain, ...
            log.warning("Could not read OS credential store: %s", type(exc).__name__)
            return None

    def set(self, token: str) -> bool:
        kr = self._keyring()
        if not kr:
            return False
        try:
            kr.set_password(KEYRING_SERVICE, self.account, token)
            return True
        except Exception as exc:
            log.warning("Could not write OS credential store: %s", type(exc).__name__)
            return False

    def delete(self) -> None:
        kr = self._keyring()
        if not kr:
            return
        try:
            kr.delete_password(KEYRING_SERVICE, self.account)
        except Exception:
            pass


class MemoryStore:
    def __init__(self) -> None:
        self.token: str | None = None

    def get(self) -> str | None:
        return self.token

    def set(self, token: str) -> bool:
        self.token = token
        return True

    def delete(self) -> None:
        self.token = None


# ----------------------------------------------------------------------- login page

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect Bitbucket MCP</title>
<style>
  body{{font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:#f4f5f7;margin:0;
       display:flex;min-height:100vh;align-items:center;justify-content:center;color:#172b4d}}
  .card{{background:#fff;border-radius:8px;box-shadow:0 1px 4px rgba(9,30,66,.2);padding:32px;
        width:min(440px,90vw)}}
  h1{{font-size:20px;margin:0 0 4px}} .sub{{color:#5e6c84;font-size:14px;margin:0 0 20px}}
  label{{font-weight:600;font-size:14px;display:block;margin-bottom:6px}}
  input[type=password]{{width:100%;box-sizing:border-box;padding:10px;border:2px solid #dfe1e6;
        border-radius:4px;font-size:14px}} input[type=password]:focus{{border-color:#4c9aff;outline:none}}
  .row{{display:flex;gap:8px;align-items:center;margin:14px 0 20px;font-size:14px}}
  button{{background:#0052cc;color:#fff;border:0;border-radius:4px;padding:10px 16px;font-size:14px;
         font-weight:600;cursor:pointer;width:100%}} button:hover{{background:#0065ff}}
  .err{{background:#ffebe6;color:#bf2600;padding:10px;border-radius:4px;font-size:14px;margin-bottom:16px}}
  .ok{{background:#e3fcef;color:#006644;padding:12px;border-radius:4px;font-size:15px}}
  .hint{{color:#5e6c84;font-size:12px;margin-top:18px;line-height:1.5}} code{{font-size:12px}}
</style></head><body><div class="card">{body}</div></body></html>"""

FORM = """
<h1>Connect to Bitbucket</h1>
<p class="sub">{base_url}</p>
{error}
<form method="post" autocomplete="off">
  <input type="hidden" name="nonce" value="{nonce}">
  <label for="pat">Personal Access Token</label>
  <input id="pat" name="token" type="password" required autofocus spellcheck="false">
  <div class="row"><input id="remember" name="remember" type="checkbox" checked>
    <label for="remember" style="margin:0;font-weight:400">Remember on this computer ({store_name})</label></div>
  <button type="submit">Connect</button>
</form>
<p class="hint">Create one in Bitbucket: your avatar &rarr; <b>Manage account</b> &rarr; <b>HTTP access tokens</b>
&rarr; <b>Create token</b> with <b>Project read</b> and <b>Repository read</b>.<br>
The token is sent only to this local MCP server (127.0.0.1) and to {base_url}. It never goes through the chat.</p>
"""

DONE = """<h1>Connected</h1><p class="sub">{base_url}</p>
<div class="ok">Signed in as <b>{user}</b>. {stored}<br>You can close this tab and go back to your assistant.</div>"""


@dataclass
class _Pending:
    nonce: str
    url: str
    done: threading.Event


Validator = Callable[[str], str]  # token -> username, raises BitbucketError


class LoginServer:
    """One-shot local web page that collects and verifies a PAT."""

    def __init__(self, base_url: str, validator: Validator, on_token: Callable[[str, bool], bool]):
        self.base_url = base_url
        self.validator = validator
        self.on_token = on_token
        self._lock = threading.Lock()
        self._httpd: ThreadingHTTPServer | None = None
        self.pending: _Pending | None = None

    def start(self) -> _Pending:
        """Start (or reuse) the login page and return its URL."""
        with self._lock:
            if self.pending and not self.pending.done.is_set():
                return self.pending
            nonce = secrets.token_urlsafe(24)
            outer = self

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args: Any) -> None:  # keep stdout/stderr clean
                    pass

                def _host_ok(self) -> bool:  # blocks DNS-rebinding style access
                    port = self.server.server_address[1]
                    return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

                def _send(self, status: int, body: str) -> None:
                    data = PAGE.format(body=body).encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("X-Frame-Options", "DENY")
                    self.send_header(
                        "Content-Security-Policy",
                        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
                    )
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

                def _form(self, error: str = "") -> str:
                    err = f'<div class="err">{html.escape(error)}</div>' if error else ""
                    return FORM.format(base_url=html.escape(outer.base_url), nonce=nonce, error=err, store_name=STORE_NAME)

                def do_GET(self) -> None:
                    if not self._host_ok() or self.path != f"/login/{nonce}":
                        return self._send(404, "<h1>Not found</h1>")
                    self._send(200, self._form())

                def do_POST(self) -> None:
                    if not self._host_ok() or self.path != f"/login/{nonce}":
                        return self._send(404, "<h1>Not found</h1>")
                    length = min(int(self.headers.get("Content-Length") or 0), 8192)
                    fields = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
                    if not secrets.compare_digest(fields.get("nonce", [""])[0], nonce):
                        return self._send(403, "<h1>Invalid request</h1>")
                    token = fields.get("token", [""])[0].strip()
                    remember = "remember" in fields
                    if not token:
                        return self._send(400, self._form("Please paste a token."))
                    try:
                        user = outer.validator(token)
                    except BitbucketError as exc:
                        return self._send(400, self._form(str(exc)))
                    stored = outer.on_token(token, remember)
                    note = (
                        f"Your token is saved in {STORE_NAME}."
                        if remember and stored
                        else "The token is kept in memory until the MCP server stops."
                    )
                    self._send(200, DONE.format(base_url=html.escape(outer.base_url), user=html.escape(user), stored=note))
                    outer._finish()

            self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            port = self._httpd.server_address[1]
            self.pending = _Pending(nonce=nonce, url=f"http://127.0.0.1:{port}/login/{nonce}", done=threading.Event())
            threading.Thread(target=self._httpd.serve_forever, name="bitbucket-login", daemon=True).start()
            return self.pending

    def _finish(self) -> None:
        pending, httpd = self.pending, self._httpd
        if pending:
            pending.done.set()
        if httpd:
            # shut down from another thread; shutdown() blocks until serve_forever exits
            threading.Thread(target=lambda: (httpd.shutdown(), httpd.server_close()), daemon=True).start()

    def stop(self) -> None:
        with self._lock:
            if self._httpd:
                self._finish()
            self.pending = None
            self._httpd = None


# ---------------------------------------------------------------------- orchestration


class AuthManager:
    """Decides where the token comes from and prompts the user when there is none.

    Order: BITBUCKET_PAT / BITBUCKET_TOKEN env var  ->  token entered this session  ->
    OS credential store  ->  interactive login page.
    """

    def __init__(
        self,
        base_url: str,
        env_token: str | None,
        validator: Validator,
        store: TokenStore | None = None,
        wait_seconds: float = 180,
        open_browser: Callable[[str], Any] = webbrowser.open,
        login_page: bool = True,
    ):
        self.base_url = base_url
        self.env_token = env_token
        self.store = store if store is not None else KeyringStore(base_url)
        self.session_token: str | None = None
        self.wait_seconds = wait_seconds
        self.login_page = login_page
        self.open_browser = open_browser
        self.login = LoginServer(base_url, validator, self._accept_token)
        self._opened_for: str | None = None
        self._opened_at = 0.0
        self._source = "OS credential store"

    # -- token sources
    @property
    def source(self) -> str | None:
        return "environment variable" if self.env_token else (self._source if self.current_token() else None)

    def current_token(self) -> str | None:
        if self.env_token:
            return self.env_token
        if not self.session_token:
            stored = self.store.get()  # read the credential store once, then cache in memory
            if stored:
                self.session_token, self._source = stored, "OS credential store"
        return self.session_token

    def _accept_token(self, token: str, remember: bool) -> bool:
        self.session_token, self._source = token, "login page"
        if remember:
            return self.store.set(token)
        self.store.delete()
        return False

    def forget(self) -> None:
        """Drop the stored/session token (e.g. after a 401). Env tokens cannot be forgotten."""
        self.session_token = None
        self.store.delete()

    # -- prompting
    def start_login(self, open_browser: bool = True, reopen_after: float | None = None) -> str:
        """Start the login page; open it in the browser once per login (or again after
        ``reopen_after`` seconds, in case the user closed the earlier tab)."""
        pending = self.login.start()
        now = time.monotonic()
        first_time = self._opened_for != pending.nonce
        stale = reopen_after is not None and now - self._opened_at >= reopen_after
        if open_browser and (first_time or stale):
            self._opened_for, self._opened_at = pending.nonce, now
            try:
                self.open_browser(pending.url)
            except Exception:
                pass
        return pending.url

    async def ensure_token(self, ctx: Any | None = None) -> str:
        if not self.base_url:
            raise BitbucketError(
                "BLOCKED: BITBUCKET_URL is not set. Add it to the MCP server's env in the client config "
                "(e.g. \"BITBUCKET_URL\": \"https://bitbucket.your-company.com\"), then restart the server."
            )
        token = self.current_token()
        if token:
            return token
        if not self.login_page:  # e.g. running in Docker: no browser / localhost page possible
            raise BitbucketError(
                "BLOCKED: no Bitbucket Personal Access Token. Pass it to the server as BITBUCKET_PAT "
                "(in VS Code: the 'bitbucket-pat' input in mcp.json, forwarded with "
                "`docker run -e BITBUCKET_PAT ...`), then restart the MCP server."
            )

        pending = self.login.start()
        used_elicitation = False
        if ctx is not None and _supports_url_elicitation(ctx):
            try:
                result = await ctx.elicit_url(
                    message=f"Bitbucket ({self.base_url}) needs your Personal Access Token. "
                    "Open the secure local page to paste it - it will not be shared with the chat.",
                    url=pending.url,
                    elicitation_id=pending.nonce,
                )
                if result.action in ("decline", "cancel"):
                    raise BitbucketError(
                        "BLOCKED: Bitbucket login was declined. Run bitbucket_login when you want to connect."
                    )
                used_elicitation = True
            except BitbucketError:
                raise
            except Exception:
                used_elicitation = False
        if not used_elicitation:
            self.start_login(open_browser=True, reopen_after=20)

        done = await asyncio.to_thread(pending.done.wait, self.wait_seconds)
        token = self.current_token()
        if not done or not token:
            raise BitbucketError(
                "BLOCKED: waiting for a Bitbucket Personal Access Token. A login page was opened in "
                f"your browser - if you don't see it, open {pending.url} , paste your PAT, "
                "then ask again."
            )
        if used_elicitation:
            try:
                await ctx.session.send_elicit_complete(pending.nonce)
            except Exception:
                pass
        return token


def _supports_url_elicitation(ctx: Any) -> bool:
    """True if the connected MCP client can show a URL-mode elicitation (MCP spec 2025-11-25)."""
    try:
        caps = ctx.client_capabilities
        return bool(caps and caps.elicitation and caps.elicitation.url is not None)
    except Exception:
        return False


def make_validator(base_url: str, verify: Any, timeout: float = 20) -> Validator:
    """Returns a function that checks a token against Bitbucket and returns the username."""

    def validate(token: str) -> str:
        try:
            with httpx2.Client(base_url=base_url, verify=verify, timeout=timeout, follow_redirects=False) as c:
                r = c.get(
                    "/rest/api/1.0/projects",
                    params={"limit": 1},
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                )
        except httpx2.HTTPError as exc:
            raise BitbucketError(f"Could not reach {base_url}: {type(exc).__name__}. Check VPN/proxy.") from None
        if r.status_code == 401:
            raise BitbucketError("Bitbucket rejected this token (expired, revoked or mistyped).")
        if r.status_code in (301, 302, 303, 307, 308):
            raise BitbucketError("Bitbucket redirected to a login page - the token was not accepted.")
        if not r.is_success:
            raise BitbucketError(f"Bitbucket returned HTTP {r.status_code} while checking the token.")
        user = r.headers.get("X-AUSERNAME")
        if not user:
            raise BitbucketError("The token was not recognised (request was anonymous).")
        return user

    return validate
