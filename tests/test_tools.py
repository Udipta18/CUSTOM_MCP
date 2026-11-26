import json

import httpx2

from mockapi import MockAPI
import pytest

from bitbucket_server_mcp import server as srv
from bitbucket_server_mcp.client import BitbucketClient, BitbucketError, Settings

BASE = "https://bb.example.com"
TOKEN = "SECRET-TOKEN-123"


def repo(project, slug, archived=False):
    return {
        "slug": slug,
        "name": slug.replace("-", " ").title(),
        "project": {"key": project, "name": project.title()},
        "public": False,
        "archived": archived,
        "state": "AVAILABLE",
        "links": {
            "self": [{"href": f"{BASE}/projects/{project}/repos/{slug}/browse"}],
            "clone": [
                {"name": "http", "href": f"{BASE}/scm/{project.lower()}/{slug}.git"},
                {"name": "ssh", "href": f"ssh://git@bb.example.com:7999/{project.lower()}/{slug}.git"},
            ],
        },
    }


@pytest.fixture
def mock():
    router = MockAPI(BASE)
    client = BitbucketClient(
        Settings(base_url=BASE, env_token=TOKEN, ca_bundle=None, timeout=5, max_file_chars=200_000),
        transport=httpx2.MockTransport(router.handler),
    )
    srv.set_client(client)
    yield router
    srv.set_client(None)


def test_token_fallback_env(monkeypatch):
    monkeypatch.delenv("BITBUCKET_PAT", raising=False)
    monkeypatch.setenv("BITBUCKET_TOKEN", "abc")
    s = Settings.from_env()
    assert s.env_token == "abc" and s.base_url == ""  # no built-in default URL


def test_windows_registry_fallback(monkeypatch):
    import sys
    import types
    from contextlib import contextmanager

    fake = types.ModuleType("winreg")
    fake.HKEY_CURRENT_USER = object()

    @contextmanager
    def open_key(root, sub):
        assert sub == "Environment"
        yield "key"

    def query(key, name):
        if name == "BITBUCKET_PAT":
            return ("from-registry", 1)
        raise OSError

    fake.OpenKey, fake.QueryValueEx = open_key, query
    monkeypatch.setitem(sys.modules, "winreg", fake)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("BITBUCKET_PAT", raising=False)
    monkeypatch.delenv("BITBUCKET_TOKEN", raising=False)
    assert Settings.from_env().env_token == "from-registry"


async def test_check_connection(mock):
    mock.get("/rest/api/1.0/application-properties").respond(
        json={"version": "8.19.1", "displayName": "Bitbucket"}
    )
    route = mock.get("/rest/api/1.0/projects").respond(
        json={"values": [{"key": "PROJ"}], "isLastPage": False, "nextPageStart": 1},
        headers={"X-AUSERNAME": "jdoe"},
    )
    out = await srv.bitbucket_check_connection()
    assert out["authenticated_as"] == "jdoe" and out["version"] == "8.19.1"
    assert out["token_source"] == "environment variable"
    assert route.calls[0].request.headers["Authorization"] == f"Bearer {TOKEN}"


async def test_anonymous_is_reported(mock):
    mock.get("/rest/api/1.0/application-properties").respond(json={"version": "8.0"})
    mock.get("/rest/api/1.0/projects").respond(json={"values": [], "isLastPage": True})
    with pytest.raises(BitbucketError, match="anonymous"):
        await srv.bitbucket_check_connection()


async def test_error_does_not_leak_token(mock):
    mock.get("/rest/api/1.0/projects").respond(
        401, json={"errors": [{"message": "Authentication failed. Please check your credentials."}]}
    )
    with pytest.raises(BitbucketError) as exc:
        await srv.bitbucket_list_projects()
    assert "Unauthorized" in str(exc.value) and "BITBUCKET_PAT" in str(exc.value) and TOKEN not in str(exc.value)


async def test_search_repositories_paginates(mock):
    def handler(request):
        start = int(request.url.params["start"])
        assert request.url.params["name"] == "api"
        assert request.url.params["archived"] == "ALL"
        if start == 0:
            return httpx2.Response(200, json={"values": [repo("A", "api-1"), repo("A", "api-2")], "isLastPage": False, "nextPageStart": 2})
        return httpx2.Response(200, json={"values": [repo("B", "api-3")], "isLastPage": True})

    mock.get("/rest/api/1.0/repos").mock(side_effect=handler)
    out = await srv.bitbucket_search_repositories(name="api", limit=10)
    assert [r["slug"] for r in out["values"]] == ["api-1", "api-2", "api-3"]
    assert out["values"][0]["clone_ssh"].startswith("ssh://")
    assert out["has_more"] is False


async def test_search_repositories_in_project(mock):
    mock.get("/rest/api/1.0/projects/PROJ/repos").respond(
        json={"values": [repo("PROJ", "billing-api"), repo("PROJ", "frontend"), repo("PROJ", "API-gateway")], "isLastPage": True}
    )
    out = await srv.bitbucket_search_repositories(name="api", project_key="PROJ")
    assert [r["slug"] for r in out["values"]] == ["billing-api", "API-gateway"]


async def test_personal_project_and_path_encoding(mock):
    route = mock.get("/rest/api/1.0/projects/~jdoe/repos/my-repo/browse/docs/My%20File.md").respond(
        json={"lines": [{"text": "# Hi"}], "isLastPage": True}
    )
    out = await srv.bitbucket_read_file("~jdoe", "my-repo", "docs/My File.md", ref="develop")
    assert out["content"] == "# Hi"
    assert route.calls[0].request.url.params["at"] == "develop"


async def test_read_file_multi_page(mock):
    def handler(request):
        start = int(request.url.params["start"])
        if start == 0:
            return httpx2.Response(200, json={"lines": [{"text": "a"}, {"text": "b"}], "isLastPage": False, "nextPageStart": 2})
        return httpx2.Response(200, json={"lines": [{"text": "c"}], "isLastPage": True})

    mock.get("/rest/api/1.0/projects/P/repos/r/browse/x.txt").mock(side_effect=handler)
    out = await srv.bitbucket_read_file("P", "r", "x.txt")
    assert out["content"] == "a\nb\nc" and out["more_lines_available"] is False


async def test_read_file_on_directory_errors(mock):
    mock.get("/rest/api/1.0/projects/P/repos/r/browse/src").respond(json={"children": {"values": []}})
    with pytest.raises(BitbucketError, match="directory"):
        await srv.bitbucket_read_file("P", "r", "src")


async def test_list_directory_root(mock):
    mock.get("/rest/api/1.0/projects/P/repos/r/browse").respond(
        json={
            "path": {"toString": ""},
            "children": {
                "values": [
                    {"path": {"toString": "src"}, "type": "DIRECTORY"},
                    {"path": {"toString": "README.md"}, "type": "FILE", "size": 120},
                ],
                "isLastPage": True,
            },
        }
    )
    out = await srv.bitbucket_list_directory("P", "r")
    assert out["entries"][1] == {"name": "README.md", "type": "FILE", "size": 120}


async def test_get_repository_default_branch_fallback(mock):
    mock.get("/rest/api/1.0/projects/P/repos/r").respond(json=repo("P", "r"))
    mock.get("/rest/api/1.0/projects/P/repos/r/default-branch").respond(404, json={"errors": []})
    mock.get("/rest/api/1.0/projects/P/repos/r/branches/default").respond(json={"displayId": "master"})
    out = await srv.bitbucket_get_repository("P", "r")
    assert out["default_branch"] == "master"


async def test_pull_request_with_comments(mock):
    base = "/rest/api/1.0/projects/P/repos/r/pull-requests/7"
    mock.get(base).respond(
        json={
            "id": 7, "title": "Add feature", "state": "OPEN", "description": "Long text",
            "author": {"user": {"displayName": "Jane", "slug": "jane"}},
            "fromRef": {"displayId": "feature/x", "repository": {"slug": "r"}},
            "toRef": {"displayId": "master", "repository": {"slug": "r", "project": {"key": "P"}}},
            "reviewers": [{"user": {"displayName": "Bob", "slug": "bob"}, "status": "APPROVED"}],
            "createdDate": 1700000000000,
        }
    )
    mock.get(f"{base}/changes").respond(json={"values": [{"path": {"toString": "a.py"}, "type": "MODIFY"}], "isLastPage": True})
    mock.get(f"{base}/activities").respond(
        json={
            "values": [
                {"action": "APPROVED", "user": {"displayName": "Bob", "slug": "bob"}, "createdDate": 1700000100000},
                {
                    "action": "COMMENTED", "commentAction": "ADDED",
                    "commentAnchor": {"path": "a.py", "line": 12},
                    "comment": {
                        "id": 1, "text": "Why?", "author": {"displayName": "Bob", "slug": "bob"},
                        "comments": [{"id": 2, "text": "Because.", "author": {"displayName": "Jane", "slug": "jane"}}],
                    },
                },
            ],
            "isLastPage": True,
        }
    )
    out = await srv.bitbucket_get_pull_request("P", "r", 7)
    assert out["reviewers"] == [{"user": "Bob (bob)", "status": "APPROVED"}]
    assert [c["text"] for c in out["comments"]] == ["Why?", "Because."]
    assert out["comments"][1]["reply_depth"] == 1 and out["comments"][0]["line"] == 12
    assert out["changed_files"] == [{"path": "a.py", "type": "MODIFY"}]
    assert out["events"][0]["action"] == "APPROVED"


async def test_list_prs_target_branch(mock):
    route = mock.get("/rest/api/1.0/projects/P/repos/r/pull-requests").respond(json={"values": [], "isLastPage": True})
    await srv.bitbucket_list_pull_requests("P", "r", state="MERGED", target_branch="master")
    params = route.calls[0].request.url.params
    assert params["at"] == "refs/heads/master" and params["direction"] == "INCOMING" and params["state"] == "MERGED"


async def test_pr_diff_rendering(mock):
    mock.get("/rest/api/1.0/projects/P/repos/r/pull-requests/7/diff").respond(
        json={
            "diffs": [
                {
                    "source": {"toString": "a.py"}, "destination": {"toString": "a.py"},
                    "hunks": [{
                        "sourceLine": 1, "sourceSpan": 2, "destinationLine": 1, "destinationSpan": 2,
                        "segments": [
                            {"type": "CONTEXT", "lines": [{"line": "import os"}]},
                            {"type": "REMOVED", "lines": [{"line": "x = 1"}]},
                            {"type": "ADDED", "lines": [{"line": "x = 2"}]},
                        ],
                    }],
                },
                {"source": None, "destination": {"toString": "new.txt"}, "hunks": [
                    {"sourceLine": 0, "sourceSpan": 0, "destinationLine": 1, "destinationSpan": 1,
                     "segments": [{"type": "ADDED", "lines": [{"line": "hello"}]}]}]},
            ]
        }
    )
    out = await srv.bitbucket_get_pull_request_diff("P", "r", 7)
    assert "@@ -1,2 +1,2 @@\n import os\n-x = 1\n+x = 2" in out["diff"]
    assert "--- /dev/null\n+++ b/new.txt" in out["diff"]


async def test_search_code(mock):
    route = mock.post("/rest/search/latest/search").respond(
        json={
            "code": {
                "count": 1, "isLastPage": True,
                "values": [{
                    "repository": {"slug": "r", "project": {"key": "P"}},
                    "file": "src/Config.java", "hitCount": 1,
                    "hitContexts": [[{"line": 10, "text": "class <em>ServiceConfig</em> &amp; more"}]],
                }],
            }
        }
    )
    out = await srv.bitbucket_search_code("ServiceConfig ext:java")
    assert out["results"][0]["matches"] == [{"line": 10, "text": "class ServiceConfig & more"}]
    body = json.loads(route.calls[0].request.content)
    assert body["query"] == "ServiceConfig ext:java"


async def test_jira_commits(mock):
    mock.get("/rest/jira/1.0/issues/ABC-12/commits").respond(
        json={"values": [{
            "repository": {"slug": "r", "project": {"key": "P"}},
            "toCommit": {"id": "abc123", "displayId": "abc", "message": "ABC-12 fix", "author": {"name": "jane"}, "authorTimestamp": 1700000000000},
        }], "isLastPage": True}
    )
    out = await srv.bitbucket_find_commits_for_jira_issue("abc-12")
    assert out["issue_key"] == "ABC-12"
    assert out["values"][0]["repo_slug"] == "r" and out["values"][0]["short_id"] == "abc"


async def test_commits_and_branches(mock):
    mock.get("/rest/api/1.0/projects/P/repos/r/commits").respond(json={"values": [
        {"id": "f" * 40, "displayId": "fffffff", "message": "m", "author": {"displayName": "J", "name": "j"},
         "authorTimestamp": 1700000000000, "parents": [{"displayId": "eeeeeee"}]}], "isLastPage": True})
    mock.get("/rest/api/1.0/projects/P/repos/r/branches").respond(json={"values": [
        {"displayId": "main", "id": "refs/heads/main", "latestCommit": "f" * 40, "isDefault": True,
         "metadata": {"com.atlassian.bitbucket.server.bitbucket-branch:latest-commit-metadata": {"author": {"name": "j"}, "authorTimestamp": 1700000000000, "message": "m"},
                      "com.atlassian.bitbucket.server.bitbucket-branch:ahead-behind-metadata-provider": {"ahead": 0, "behind": 0}}}],
        "isLastPage": True})
    commits = await srv.bitbucket_list_commits("P", "r", ref="main")
    assert commits["values"][0]["parents"] == ["eeeeeee"] and commits["values"][0]["authored"].startswith("2023-11-14")
    branches = await srv.bitbucket_list_branches("P", "r")
    assert branches["values"][0]["is_default"] and branches["values"][0]["ahead"] == 0


async def test_errors_reach_the_agent_through_mcpserver(mock):
    """SDK v2 hides the text of unexpected exceptions; BitbucketError must stay visible."""
    from mcp.server.mcpserver.exceptions import ToolError

    mock.get("/rest/api/1.0/projects/NOPE/repos/x").respond(404, json={"errors": [{"message": "Project NOPE does not exist."}]})
    with pytest.raises(ToolError, match="Not found .*Project NOPE does not exist"):
        await srv.mcp.call_tool("bitbucket_get_repository", {"project_key": "NOPE", "repo_slug": "x"})
