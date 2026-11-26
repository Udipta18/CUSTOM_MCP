"""Tests for the interactive PAT login (local page + credential store + URL elicitation)."""

import asyncio
import contextlib
import re
from types import SimpleNamespace

import httpx2

from mockapi import MockAPI
import pytest

from bitbucket_server_mcp import server as srv
from bitbucket_server_mcp.auth import STORE_NAME, AuthManager, BitbucketError, MemoryStore
from bitbucket_server_mcp.client import BitbucketClient, Settings

BASE = "https://bb.example.com"
GOOD, NEW = "good-token", "new-token"


def fake_validator(token):
    if token in (GOOD, NEW):
        return "jdoe"
    raise BitbucketError("Bitbucket rejected this token (expired, revoked or mistyped).")


class Browser:
    """Stands in for webbrowser.open and for the human filling in the page."""

    def __init__(self):
        self.opened = []

    def __call__(self, url):
        self.opened.append(url)


def submit(url, token, remember=True, host=None):
    """What the user's browser does when they paste the PAT and press Connect (sync, like a real browser)."""
    with httpx2.Client(trust_env=False) as c:
        page = c.get(url, headers={"Host": host} if host else None)
        nonce = re.search(r'name="nonce" value="([^"]+)"', page.text)
        data = {"nonce": nonce.group(1) if nonce else "x", "token": token}
        if remember:
            data["remember"] = "on"
        return c.post(url, data=data, headers={"Host": host} if host else None)


async def submit_async(url, token, remember=True):
    return await asyncio.to_thread(submit, url, token, remember)


def bitbucket_api():
    """A mocked Bitbucket used via MockTransport only. It is NOT patched globally, so the
    local login page in these tests is exercised over real HTTP."""
    return contextlib.nullcontext(MockAPI(BASE))


def make_auth(store=None, wait=5, env_token=None):
    browser = Browser()
    auth = AuthManager(BASE, env_token, fake_validator, store=store or MemoryStore(), wait_seconds=wait, open_browser=browser)
    return auth, browser


async def wait_for_open(browser, n=1):
    for _ in range(100):
        if len(browser.opened) >= n:
            return browser.opened[n - 1]
        await asyncio.sleep(0.02)
    raise AssertionError("login page was never opened")


async def test_prompts_and_remembers_token():
    store = MemoryStore()
    auth, browser = make_auth(store)
    task = asyncio.create_task(auth.ensure_token())
    url = await wait_for_open(browser)
    assert url.startswith("http://127.0.0.1:") and "/login/" in url

    bad = await submit_async(url, "wrong")
    assert bad.status_code == 400 and "rejected" in bad.text and not task.done()

    ok = await submit_async(url, GOOD)
    assert ok.status_code == 200 and "jdoe" in ok.text and STORE_NAME in ok.text
    assert GOOD not in ok.text  # token is never echoed back
    assert await task == GOOD
    assert store.token == GOOD and auth.source == "login page"

    # second connection: no prompt, token comes from the credential store
    auth2, browser2 = make_auth(store)
    assert await auth2.ensure_token() == GOOD and browser2.opened == []
    assert auth2.source == "OS credential store"


async def test_remember_unchecked_keeps_token_in_memory_only():
    store = MemoryStore()
    auth, browser = make_auth(store)
    task = asyncio.create_task(auth.ensure_token())
    ok = await submit_async(await wait_for_open(browser), GOOD, remember=False)
    assert "kept in memory" in ok.text
    assert await task == GOOD and store.token is None


async def test_timeout_reports_blocked_with_link():
    auth, browser = make_auth(wait=0.3)
    with pytest.raises(BitbucketError, match="BLOCKED") as exc:
        await auth.ensure_token()
    assert browser.opened[0] in str(exc.value)


async def test_page_rejects_wrong_host_and_nonce():
    auth, browser = make_auth(wait=0.3)
    url = auth.start_login()
    port = url.split(":")[2].split("/")[0]
    assert submit(url, GOOD, host=f"evil.example:{port}").status_code == 404
    with httpx2.Client(trust_env=False) as c:
        assert c.get(url.rsplit("/", 1)[0] + "/guess").status_code == 404
        assert c.post(url, data={"nonce": "forged", "token": GOOD}).status_code == 403
    assert auth.current_token() is None
    auth.login.stop()


async def test_env_token_wins_and_skips_prompt():
    auth, browser = make_auth(env_token="env-tok")
    assert await auth.ensure_token() == "env-tok" and browser.opened == []
    assert auth.source == "environment variable"


async def test_url_elicitation_used_when_client_supports_it():
    auth, browser = make_auth()
    calls = {}

    async def elicit_url(message, url, elicitation_id):
        calls["url"], calls["message"] = url, message
        asyncio.get_running_loop().create_task(submit_async(url, GOOD))  # user opens link, pastes PAT
        return SimpleNamespace(action="accept")

    async def send_elicit_complete(eid):
        calls["completed"] = eid

    caps = SimpleNamespace(elicitation=SimpleNamespace(url=object()))
    ctx = SimpleNamespace(  # shape of mcp.server.mcpserver.Context (SDK v2)
        elicit_url=elicit_url,
        client_capabilities=caps,
        session=SimpleNamespace(send_elicit_complete=send_elicit_complete),
    )
    assert await auth.ensure_token(ctx) == GOOD
    assert browser.opened == []  # the client showed the link, we didn't pop a browser
    assert calls["completed"] and "/login/" in calls["url"] and "not be shared with the chat" in calls["message"]


async def test_declined_elicitation_is_blocked():
    auth, _ = make_auth()

    async def elicit_url(**kw):
        return SimpleNamespace(action="decline")

    caps = SimpleNamespace(elicitation=SimpleNamespace(url=object()))
    ctx = SimpleNamespace(elicit_url=elicit_url, client_capabilities=caps)
    with pytest.raises(BitbucketError, match="declined"):
        await auth.ensure_token(ctx)
    auth.login.stop()


async def test_expired_stored_token_reprompts_and_retries():
    store = MemoryStore()
    store.set("expired-token")
    auth, browser = make_auth(store)
    with bitbucket_api() as router:

        def handler(request):
            if request.headers["Authorization"] == f"Bearer {NEW}":
                return httpx2.Response(200, json={"values": [{"key": "P"}], "isLastPage": True}, headers={"X-AUSERNAME": "jdoe"})
            return httpx2.Response(401, json={"errors": [{"message": "expired"}]})

        router.get("/rest/api/1.0/projects").mock(side_effect=handler)
        client = BitbucketClient(
            Settings(base_url=BASE, env_token=None, ca_bundle=None, timeout=5, max_file_chars=1000),
            auth=auth,
            transport=httpx2.MockTransport(router.handler),
        )
        srv.set_client(client)
        try:
            task = asyncio.create_task(srv.bitbucket_list_projects())
            await submit_async(await wait_for_open(browser), NEW)
            out = await task
        finally:
            srv.set_client(None)
    assert out["values"][0]["key"] == "P"
    assert store.token == NEW  # the expired token was replaced


async def test_login_and_logout_tools():
    store = MemoryStore()
    store.set(GOOD)
    auth, browser = make_auth(store)
    with bitbucket_api() as router:
        router.get("/rest/api/1.0/projects").respond(json={"values": [], "isLastPage": True}, headers={"X-AUSERNAME": "other"})
        client = BitbucketClient(
            Settings(base_url=BASE, env_token=None, ca_bundle=None, timeout=5, max_file_chars=1000),
            auth=auth,
            transport=httpx2.MockTransport(router.handler),
        )
        srv.set_client(client)
        try:
            out = await srv.bitbucket_logout()
            assert out["logged_out"] and store.token is None
            task = asyncio.create_task(srv.bitbucket_login())
            await submit_async(await wait_for_open(browser), NEW)
            out = await task
            assert out["authenticated_as"] == "other" and store.token == NEW
        finally:
            srv.set_client(None)


async def test_login_page_disabled_fails_fast_with_instructions():
    browser = Browser()
    auth = AuthManager(BASE, None, fake_validator, store=MemoryStore(), open_browser=browser, login_page=False)
    with pytest.raises(BitbucketError, match="docker run -e BITBUCKET_PAT"):
        await auth.ensure_token()
    assert browser.opened == []
