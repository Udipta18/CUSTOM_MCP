"""Tests for how the PAT is found and used: BITBUCKET_PAT from VS Code / Docker, nothing else."""

import httpx2
import pytest

from mockapi import MockAPI
from bitbucket_server_mcp import server as srv
from bitbucket_server_mcp.auth import BitbucketError, require_token, token_from_env
from bitbucket_server_mcp.client import BitbucketClient, Settings

BASE = "https://bb.example.com"
TOKEN = "SECRET-TOKEN-123"


def make_client(router, token=TOKEN, base=BASE):
    client = BitbucketClient(
        Settings(base_url=base, env_token=token, ca_bundle=None, timeout=5, max_file_chars=200_000),
        transport=httpx2.MockTransport(router.handler),
    )
    srv.set_client(client)
    return client


@pytest.fixture(autouse=True)
def reset_client():
    yield
    srv.set_client(None)


# ------------------------------------------------------------------ reading the token


def test_pat_from_env():
    assert token_from_env({"BITBUCKET_PAT": "  abc  "}) == "abc"


def test_bitbucket_token_is_an_alternative_name():
    assert token_from_env({"BITBUCKET_TOKEN": "xyz"}) == "xyz"
    assert token_from_env({"BITBUCKET_PAT": "pat", "BITBUCKET_TOKEN": "xyz"}) == "pat"


def test_no_token():
    assert token_from_env({}) is None
    assert token_from_env({"BITBUCKET_PAT": "   "}) is None


def test_settings_read_token_and_url_from_env(monkeypatch):
    monkeypatch.setenv("BITBUCKET_PAT", "abc")
    monkeypatch.setenv("BITBUCKET_URL", "https://bb.example.com/")
    s = Settings.from_env()
    assert s.env_token == "abc" and s.base_url == "https://bb.example.com"


def test_require_token_explains_what_is_missing():
    assert require_token(BASE, "t") == "t"
    with pytest.raises(BitbucketError, match="BLOCKED: BITBUCKET_URL is not set"):
        require_token("", "t")
    with pytest.raises(BitbucketError, match="BLOCKED: no Bitbucket Personal Access Token"):
        require_token(BASE, None)


# ------------------------------------------------------------------ using the token


async def test_pat_sent_as_bearer_header():
    router = MockAPI(BASE)
    route = router.get("/rest/api/1.0/projects").respond(json={"values": [], "isLastPage": True})
    make_client(router)
    await srv.bitbucket_list_projects()
    assert route.calls[0].request.headers["Authorization"] == f"Bearer {TOKEN}"


async def test_missing_pat_blocks_without_calling_bitbucket():
    make_client(MockAPI(BASE), token=None)  # no routes: any request would fail the test
    with pytest.raises(BitbucketError, match="BLOCKED: no Bitbucket Personal Access Token"):
        await srv.bitbucket_list_projects()


async def test_missing_url_blocks_without_calling_bitbucket():
    make_client(MockAPI(BASE), base="")
    with pytest.raises(BitbucketError, match="BLOCKED: BITBUCKET_URL is not set"):
        await srv.bitbucket_list_projects()


async def test_rejected_pat_is_not_retried_and_not_leaked():
    router = MockAPI(BASE)
    route = router.get("/rest/api/1.0/projects").respond(401, json={"errors": [{"message": "Authentication failed"}]})
    make_client(router)
    with pytest.raises(BitbucketError) as exc:
        await srv.bitbucket_list_projects()
    assert "Unauthorized" in str(exc.value) and "bitbucket-pat" in str(exc.value)
    assert TOKEN not in str(exc.value)
    assert len(route.calls) == 1  # no retry: only the user can change the token, in VS Code


async def test_redirect_is_not_followed():
    """A redirect (e.g. to a login page) must not carry the token to another URL."""
    router = MockAPI(BASE)
    router.get("/rest/api/1.0/projects").mock(
        lambda request: httpx2.Response(302, headers={"Location": "https://elsewhere.example.com/login"})
    )
    make_client(router)
    with pytest.raises(BitbucketError, match="Redirected"):
        await srv.bitbucket_list_projects()


def test_only_bitbucket_tools_remain():
    """No login/logout tools: the token is managed in VS Code only."""
    import asyncio

    names = {t.name for t in asyncio.run(srv.mcp.list_tools())}
    assert len(names) == 17 and all(n.startswith("bitbucket_") for n in names)
    assert "bitbucket_login" not in names and "bitbucket_logout" not in names
