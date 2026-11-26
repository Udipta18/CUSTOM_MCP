"""Thin async client for the Bitbucket Server / Data Center REST API (1.0).

Authentication is a Personal Access Token sent as ``Authorization: Bearer``. The token comes
from the AuthManager (env var, OS credential store, or the interactive login page) and is
never logged or included in error messages.
"""

from __future__ import annotations

import contextvars
import os
import ssl
import sys
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx2

from .auth import AuthManager, BitbucketError, make_validator

__all__ = ["BitbucketClient", "BitbucketError", "Settings", "API", "current_ctx"]

DEFAULT_BASE_URL = ""  # no default: set BITBUCKET_URL, e.g. https://bitbucket.your-company.com
TOKEN_ENV_VARS = ("BITBUCKET_PAT", "BITBUCKET_TOKEN")
API = "/rest/api/1.0"

# The MCP request context of the tool call currently running; used to prompt for login.
current_ctx: contextvars.ContextVar[Any] = contextvars.ContextVar("current_ctx", default=None)


def _env_flag(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    return default if value is None else value.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    base_url: str
    env_token: str | None
    ca_bundle: str | None
    timeout: float
    max_file_chars: int
    prompt_on_start: bool = True
    login_wait_seconds: float = 180
    login_page: bool = True

    @classmethod
    def from_env(cls) -> "Settings":
        token = None
        for name in TOKEN_ENV_VARS:
            value = os.environ.get(name, "").strip() or _windows_user_env(name)
            if value:
                token = value
                break
        return cls(
            base_url=os.environ.get("BITBUCKET_URL", DEFAULT_BASE_URL).strip().rstrip("/"),
            env_token=token,
            ca_bundle=os.environ.get("BITBUCKET_CA_BUNDLE", "").strip() or None,
            timeout=float(os.environ.get("BITBUCKET_TIMEOUT", "30")),
            max_file_chars=int(os.environ.get("BITBUCKET_MAX_FILE_CHARS", "200000")),
            prompt_on_start=_env_flag("BITBUCKET_PROMPT_ON_START", True),
            login_wait_seconds=float(os.environ.get("BITBUCKET_LOGIN_WAIT_SECONDS", "180")),
            login_page=_env_flag("BITBUCKET_LOGIN_PAGE", True),
        )


def _windows_user_env(name: str) -> str:
    """Read a persistent *user* environment variable (set with `setx`) on Windows.

    Some MCP clients (e.g. Claude Desktop) start servers with only a minimal whitelist of
    environment variables, so a token set in the user profile never reaches the process.
    """
    if sys.platform != "win32":
        return ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
            return str(value).strip()
    except OSError:
        return ""


def seg(value: str | int) -> str:
    """URL-encode a single path segment (project key, repo slug, id)."""
    return quote(str(value), safe="~")


def path_part(value: str) -> str:
    """URL-encode a repository file path, keeping the slashes."""
    return quote(value.strip("/"), safe="/~")


def repo_path(project_key: str, repo_slug: str) -> str:
    return f"{API}/projects/{seg(project_key)}/repos/{seg(repo_slug)}"


def ssl_context(ca_bundle: str | None) -> ssl.SSLContext:
    """Prefer the OS trust store, so corporate root CAs on Windows/macOS just work."""
    if ca_bundle:
        return ssl.create_default_context(cafile=ca_bundle)
    try:
        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:  # pragma: no cover - truststore missing or unsupported OS
        return ssl.create_default_context()


class BitbucketClient:
    def __init__(
        self,
        settings: Settings,
        auth: AuthManager | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
    ):
        self.settings = settings
        self.base_url = settings.base_url
        verify: Any = ssl_context(settings.ca_bundle) if transport is None else True
        self.auth = auth or AuthManager(
            settings.base_url,
            settings.env_token,
            make_validator(settings.base_url, verify, settings.timeout),
            wait_seconds=settings.login_wait_seconds,
            login_page=settings.login_page,
        )
        self._http = httpx2.AsyncClient(
            base_url=settings.base_url,
            headers={"Accept": "application/json", "User-Agent": "bitbucket-server-mcp/0.3"},
            timeout=settings.timeout,
            verify=verify,
            transport=transport,
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ core

    async def _send(self, method: str, path: str, token: str, **kwargs: Any) -> httpx2.Response:
        headers = {"Authorization": f"Bearer {token}"}
        try:
            return await self._http.request(method, path, headers=headers, **kwargs)
        except httpx2.TimeoutException as exc:
            raise BitbucketError(f"Timed out talking to {self.base_url}: {exc}") from None
        except httpx2.ConnectError as exc:
            raise BitbucketError(
                f"Could not connect to {self.base_url} ({exc}). Check VPN/proxy and, if TLS "
                "fails, set BITBUCKET_CA_BUNDLE to your corporate root CA file."
            ) from None
        except httpx2.HTTPError as exc:
            raise BitbucketError(f"HTTP error talking to {self.base_url}: {exc}") from None

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx2.Response:
        ctx = current_ctx.get()
        token = await self.auth.ensure_token(ctx)
        resp = await self._send(method, path, token, **kwargs)

        if resp.status_code == 401:
            if self.auth.source == "environment variable":
                raise BitbucketError(
                    "Unauthorized - Bitbucket rejected the PAT (expired, revoked or mistyped). "
                    "In VS Code: open mcp.json, re-enter the 'bitbucket-pat' input (or rename its id to "
                    "force a new prompt), then restart the bitbucket-server MCP server. Otherwise update "
                    "the BITBUCKET_PAT / BITBUCKET_TOKEN environment variable."
                )
            # Stored/session token expired or was revoked: forget it and ask again once.
            self.auth.forget()
            token = await self.auth.ensure_token(ctx)
            resp = await self._send(method, path, token, **kwargs)

        if resp.is_success:
            return resp
        raise BitbucketError(self._describe_error(resp))

    def _describe_error(self, resp: httpx2.Response) -> str:
        detail = ""
        try:
            body = resp.json()
            errors = body.get("errors") or []
            detail = "; ".join(e.get("message", "") for e in errors if e.get("message"))
        except Exception:
            detail = resp.text[:300].strip()
        status = resp.status_code
        if status in (301, 302, 303, 307, 308):
            hint = "Redirected (usually to a login page) - the token was not accepted or the URL is wrong."
        elif status == 401:
            hint = "Unauthorized - the PAT is missing, expired or revoked."
        elif status == 403:
            hint = "Forbidden - the PAT lacks permission for this project/repository."
        elif status == 404:
            hint = "Not found - check project key, repo slug, ref or path (or the feature is not enabled)."
        else:
            hint = f"Bitbucket returned HTTP {status}."
        return f"{hint} {detail}".strip()

    async def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        resp = await self._request("GET", path, params=_clean(params))
        return resp.json()

    async def post_json(self, path: str, body: Any) -> Any:
        resp = await self._request("POST", path, json=body)
        return resp.json()

    async def get_with_user(self, path: str, params: dict[str, Any] | None = None) -> tuple[Any, str | None]:
        resp = await self._request("GET", path, params=_clean(params))
        return resp.json(), resp.headers.get("X-AUSERNAME")

    async def paged(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        limit: int = 50,
        start: int = 0,
        page_size: int = 500,
    ) -> dict[str, Any]:
        """Collect up to ``limit`` items from a paged Bitbucket endpoint."""
        limit = max(1, int(limit))
        values: list[Any] = []
        next_start: int | None = start
        is_last = False
        while next_start is not None and len(values) < limit:
            page_params = dict(params or {})
            page_params["start"] = next_start
            page_params["limit"] = min(page_size, limit - len(values))
            page = await self.get_json(path, page_params)
            values.extend(page.get("values", []))
            is_last = bool(page.get("isLastPage", True))
            next_start = None if is_last else page.get("nextPageStart")
        return {
            "values": values[:limit],
            "has_more": not is_last,
            "next_start": next_start if not is_last else None,
        }


def _clean(params: dict[str, Any] | None) -> dict[str, Any] | None:
    if not params:
        return None
    out: dict[str, Any] = {}
    for key, value in params.items():
        if value is None or value == "":
            continue
        out[key] = str(value).lower() if isinstance(value, bool) else value
    return out
