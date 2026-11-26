"""Read-only MCP server for Bitbucket Server / Data Center.

Run with:  bitbucket-server-mcp            (stdio, for Claude Desktop / Claude Code / VS Code)
Env vars:  BITBUCKET_PAT or BITBUCKET_TOKEN  (required, never hardcode it)
           BITBUCKET_URL                     (required, e.g. https://bitbucket.your-company.com)
           BITBUCKET_CA_BUNDLE               (optional path to a corporate root CA .pem)
"""

from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from typing import Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.types import ToolAnnotations

from .client import API, BitbucketClient, BitbucketError, Settings, current_ctx, path_part, repo_path, seg

INSTRUCTIONS = """\
Read-only access to a self-hosted Bitbucket Server / Data Center instance.

Typical flow:
1. bitbucket_check_connection - confirms the token works and shows who you are.
2. bitbucket_search_repositories / bitbucket_list_projects - find repos (project key + repo slug).
3. bitbucket_get_repository, bitbucket_list_directory, bitbucket_read_file, bitbucket_list_files - inspect code.
4. bitbucket_search_code - full-text code search across all accessible repos. Query syntax supports
   modifiers such as  project:KEY  repo:slug  ext:java  lang:python  path:src/main  and AND/OR/NOT.
5. bitbucket_list_commits / bitbucket_get_commit / bitbucket_list_pull_requests /
   bitbucket_get_pull_request / bitbucket_get_pull_request_diff - history and reviews.
6. bitbucket_find_commits_for_jira_issue - cross-reference a Jira key (e.g. ABC-123) to commits.

Repos are identified by project_key (e.g. "PROJ", or "~username" for personal repos) and repo_slug.

Authentication: if no Personal Access Token is configured, the first tool call opens a secure local
login page in the user's browser where they paste their PAT (it never passes through the chat).
Never ask the user to type or paste their token into the chat. To switch account or re-enter an
expired token use bitbucket_login; bitbucket_logout removes the saved token.
If a tool reports "BLOCKED", report it and continue with other sources; do not fall back to curl.
"""

mcp = MCPServer("bitbucket-server", instructions=INSTRUCTIONS)
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)

_client: BitbucketClient | None = None


def get_client() -> BitbucketClient:
    global _client
    if _client is None:
        _client = BitbucketClient(Settings.from_env())
    return _client


def set_client(client: BitbucketClient | None) -> None:
    """Used by tests to inject a client with a mocked transport."""
    global _client
    _client = client


def use(ctx: Context | None) -> BitbucketClient:
    """Client for this tool call; remembers the MCP context so a login prompt can be shown."""
    current_ctx.set(ctx)
    return get_client()


# --------------------------------------------------------------- formatting


def _ts(ms: int | None) -> str | None:
    if not ms:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec="seconds")


def _self_link(obj: dict[str, Any]) -> str | None:
    links = (obj.get("links") or {}).get("self") or []
    return links[0].get("href") if links else None


def _user(u: dict[str, Any] | None) -> str | None:
    if not u:
        return None
    name = u.get("displayName") or u.get("name")
    slug = u.get("slug") or u.get("name")
    return f"{name} ({slug})" if slug and slug != name else name


def _trim(text: str | None, limit: int = 2000) -> str | None:
    if text is None or len(text) <= limit:
        return text
    return text[:limit] + f"... [truncated, {len(text) - limit} more chars]"


def fmt_project(p: dict[str, Any]) -> dict[str, Any]:
    return {
        "key": p.get("key"),
        "name": p.get("name"),
        "description": p.get("description"),
        "public": p.get("public"),
        "type": p.get("type"),
        "url": _self_link(p),
    }


def fmt_repo(r: dict[str, Any]) -> dict[str, Any]:
    clone = {c.get("name"): c.get("href") for c in (r.get("links") or {}).get("clone", [])}
    project = r.get("project") or {}
    return {
        "project_key": project.get("key"),
        "project_name": project.get("name"),
        "slug": r.get("slug"),
        "name": r.get("name"),
        "description": r.get("description"),
        "public": r.get("public"),
        "archived": r.get("archived"),
        "state": r.get("state"),
        "forked_from": ((r.get("origin") or {}).get("project") or {}).get("key"),
        "url": _self_link(r),
        "clone_http": clone.get("http"),
        "clone_ssh": clone.get("ssh"),
    }


def fmt_branch(b: dict[str, Any]) -> dict[str, Any]:
    out = {
        "name": b.get("displayId"),
        "ref": b.get("id"),
        "latest_commit": b.get("latestCommit"),
        "is_default": b.get("isDefault"),
    }
    meta = b.get("metadata") or {}
    for key, value in meta.items():
        if key.endswith(":latest-commit-metadata") and isinstance(value, dict):
            out["latest_commit_author"] = _user(value.get("author"))
            out["latest_commit_date"] = _ts(value.get("authorTimestamp"))
            out["latest_commit_message"] = _trim(value.get("message"), 200)
        elif key.endswith(":ahead-behind-metadata-provider") and isinstance(value, dict):
            out["ahead"] = value.get("ahead")
            out["behind"] = value.get("behind")
    return out


def fmt_commit(c: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": c.get("id"),
        "short_id": c.get("displayId"),
        "author": _user(c.get("author")),
        "author_email": (c.get("author") or {}).get("emailAddress"),
        "authored": _ts(c.get("authorTimestamp")),
        "committed": _ts(c.get("committerTimestamp")),
        "message": _trim(c.get("message"), 1000),
        "parents": [p.get("displayId") for p in c.get("parents", [])],
        "jira_keys": ((c.get("properties") or {}).get("jira-key")) or None,
    }


def fmt_pr(pr: dict[str, Any], full: bool = False) -> dict[str, Any]:
    from_ref = pr.get("fromRef") or {}
    to_ref = pr.get("toRef") or {}
    repo = to_ref.get("repository") or {}
    out = {
        "id": pr.get("id"),
        "title": pr.get("title"),
        "state": pr.get("state"),
        "draft": pr.get("draft"),
        "author": _user((pr.get("author") or {}).get("user")),
        "from_branch": from_ref.get("displayId"),
        "from_repo": ((from_ref.get("repository") or {}).get("slug")),
        "to_branch": to_ref.get("displayId"),
        "project_key": (repo.get("project") or {}).get("key"),
        "repo_slug": repo.get("slug"),
        "reviewers": [
            {"user": _user(r.get("user")), "status": r.get("status")} for r in pr.get("reviewers", [])
        ],
        "created": _ts(pr.get("createdDate")),
        "updated": _ts(pr.get("updatedDate")),
        "closed": _ts(pr.get("closedDate")),
        "url": _self_link(pr),
    }
    props = pr.get("properties") or {}
    if "commentCount" in props:
        out["comment_count"] = props.get("commentCount")
    if "openTaskCount" in props:
        out["open_tasks"] = props.get("openTaskCount")
    out["description"] = _trim(pr.get("description"), 5000 if full else 300)
    return out


_EM = re.compile(r"</?em>")


def _strip_highlight(text: str) -> str:
    return html.unescape(_EM.sub("", text or ""))


def diff_to_text(diff_json: dict[str, Any]) -> str:
    """Render Bitbucket's JSON diff format as a unified diff."""
    out: list[str] = []
    for d in diff_json.get("diffs", []):
        src = (d.get("source") or {}).get("toString")
        dst = (d.get("destination") or {}).get("toString")
        out.append(f"diff --git a/{src or dst} b/{dst or src}")
        out.append(f"--- {'a/' + src if src else '/dev/null'}")
        out.append(f"+++ {'b/' + dst if dst else '/dev/null'}")
        if d.get("binary"):
            out.append("Binary file changed")
            continue
        for h in d.get("hunks", []):
            out.append(
                f"@@ -{h.get('sourceLine', 0)},{h.get('sourceSpan', 0)} "
                f"+{h.get('destinationLine', 0)},{h.get('destinationSpan', 0)} @@"
            )
            for s in h.get("segments", []):
                prefix = {"ADDED": "+", "REMOVED": "-"}.get(s.get("type"), " ")
                for line in s.get("lines", []):
                    out.append(prefix + line.get("line", ""))
            if h.get("truncated"):
                out.append("... [hunk truncated by Bitbucket]")
        if d.get("truncated"):
            out.append("... [file diff truncated by Bitbucket]")
    if diff_json.get("truncated"):
        out.append("... [diff truncated by Bitbucket]")
    return "\n".join(out)


def _web_browse_url(base: str, project_key: str, repo_slug: str, path: str, ref: str | None) -> str:
    url = f"{base}/projects/{seg(project_key)}/repos/{seg(repo_slug)}/browse/{path_part(path)}"
    return url + (f"?at={ref}" if ref else "")


# ------------------------------------------------------------------- tools


@mcp.tool(annotations=READ_ONLY)
async def bitbucket_check_connection(ctx: Context | None = None) -> dict[str, Any]:
    """Check that the Bitbucket server is reachable and the token works (prompts for a PAT via a
    secure browser page if none is set). Returns the server version, the authenticated username
    and where the token came from."""
    client = use(ctx)
    props = await client.get_json(f"{API}/application-properties")
    page, user = await client.get_with_user(f"{API}/projects", {"limit": 1})
    if not user:
        raise BitbucketError(
            "Reached the server but the request was anonymous - the token was not accepted."
        )
    return {
        "server": client.base_url,
        "product": props.get("displayName"),
        "version": props.get("version"),
        "authenticated_as": user,
        "token_source": client.auth.source,
        "can_see_projects": bool(page.get("values")),
    }


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True))
async def bitbucket_login(ctx: Context | None = None) -> dict[str, Any]:
    """Ask the user for a (new) Bitbucket Personal Access Token via a secure local browser page,
    e.g. to switch account or replace an expired token. The token never passes through the chat."""
    client = use(ctx)
    if client.auth.source == "environment variable":
        raise BitbucketError(
            "The PAT is supplied by the MCP client configuration (e.g. VS Code's 'bitbucket-pat' input "
            "in mcp.json) or the BITBUCKET_PAT environment variable. Change it there and restart the server."
        )
    client.auth.forget()
    await client.auth.ensure_token(ctx)
    _, user = await client.get_with_user(f"{API}/projects", {"limit": 1})
    return {"server": client.base_url, "authenticated_as": user, "token_source": client.auth.source}


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False))
async def bitbucket_logout(ctx: Context | None = None) -> dict[str, Any]:
    """Forget the saved Bitbucket token on this computer (removes it from the OS credential store).
    The next Bitbucket tool call will ask for a token again."""
    client = use(ctx)
    if client.auth.source == "environment variable":
        return {"logged_out": False, "reason": "Token is set by the BITBUCKET_PAT/BITBUCKET_TOKEN environment variable."}
    client.auth.forget()
    return {"logged_out": True, "server": client.base_url}


@mcp.tool(annotations=READ_ONLY)
async def bitbucket_list_projects(name_filter: str | None = None, limit: int = 100, start: int = 0, ctx: Context | None = None) -> dict[str, Any]:
    """List projects the token can access, optionally filtered by (partial) project name."""
    res = await use(ctx).paged(f"{API}/projects", {"name": name_filter}, limit=limit, start=start)
    return {**res, "values": [fmt_project(p) for p in res["values"]]}


@mcp.tool(annotations=READ_ONLY)
async def bitbucket_search_repositories(
    name: str | None = None,
    project_key: str | None = None,
    project_name: str | None = None,
    include_archived: bool = True,
    limit: int = 50,
    start: int = 0,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Find repositories across all accessible projects by (partial, case-insensitive) repo name.
    Narrow by project_key (exact, e.g. "PROJ") or project_name (partial). With no arguments,
    lists every accessible repository (paged)."""
    client = use(ctx)
    if project_key:
        res = await client.paged(
            f"{API}/projects/{seg(project_key)}/repos", limit=10_000 if name else limit, start=start
        )
        values = res["values"]
        if name:
            needle = name.lower()
            values = [r for r in values if needle in r.get("name", "").lower() or needle in r.get("slug", "")]
            res = {"values": values[:limit], "has_more": len(values) > limit or res["has_more"], "next_start": None}
    else:
        res = await client.paged(
            f"{API}/repos",
            # "archived" exists on 8.x+ (default ACTIVE); older versions ignore it.
            {"name": name, "projectname": project_name, "archived": "ALL" if include_archived else "ACTIVE"},
            limit=limit,
            start=start,
        )
    repos = [fmt_repo(r) for r in res["values"]]
    if not include_archived:
        repos = [r for r in repos if not r.get("archived")]
    return {**res, "values": repos}


@mcp.tool(annotations=READ_ONLY)
async def bitbucket_get_repository(project_key: str, repo_slug: str, ctx: Context | None = None) -> dict[str, Any]:
    """Get repository details, including its default branch."""
    client = use(ctx)
    base = repo_path(project_key, repo_slug)
    repo = fmt_repo(await client.get_json(base))
    default_branch = None
    for suffix in ("/default-branch", "/branches/default"):  # 8.x+, then older versions
        try:
            default_branch = (await client.get_json(base + suffix)).get("displayId")
            break
        except BitbucketError:
            continue
    repo["default_branch"] = default_branch
    return repo


@mcp.tool(annotations=READ_ONLY)
async def bitbucket_list_directory(
    project_key: str, repo_slug: str, path: str = "", ref: str | None = None, limit: int = 500,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """List the immediate children (files and folders) of a directory. ref may be a branch,
    tag or commit id; defaults to the default branch."""
    client = use(ctx)
    url = f"{repo_path(project_key, repo_slug)}/browse/{path_part(path)}" if path.strip("/") else f"{repo_path(project_key, repo_slug)}/browse"
    data = await client.get_json(url, {"at": ref, "limit": min(limit, 1000)})
    if "children" not in data:
        raise BitbucketError(f"'{path}' is a file, not a directory - use bitbucket_read_file.")
    children = data["children"]
    entries = []
    for c in children.get("values", []):
        entries.append(
            {
                "name": (c.get("path") or {}).get("toString"),
                "type": c.get("type"),  # FILE, DIRECTORY, SUBMODULE
                "size": c.get("size"),
            }
        )
    return {
        "path": (data.get("path") or {}).get("toString") or "/",
        "ref": ref,
        "entries": entries,
        "has_more": not children.get("isLastPage", True),
    }


@mcp.tool(annotations=READ_ONLY)
async def bitbucket_read_file(
    project_key: str,
    repo_slug: str,
    path: str,
    ref: str | None = None,
    start_line: int = 1,
    max_lines: int = 2000,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Read a text file from a repository. ref may be a branch, tag or commit id (default branch
    if omitted). Use start_line/max_lines to page through large files."""
    client = use(ctx)
    url = f"{repo_path(project_key, repo_slug)}/browse/{path_part(path)}"
    lines: list[str] = []
    start = max(0, start_line - 1)
    is_last = False
    while len(lines) < max_lines:
        page = await client.get_json(url, {"at": ref, "start": start, "limit": min(1000, max_lines - len(lines))})
        if "children" in page:
            raise BitbucketError(f"'{path}' is a directory - use bitbucket_list_directory.")
        if page.get("binary"):
            raise BitbucketError(f"'{path}' is a binary file and cannot be shown as text.")
        chunk = [ln.get("text", "") for ln in page.get("lines", [])]
        lines.extend(chunk)
        is_last = page.get("isLastPage", True)
        if is_last or not chunk:
            break
        start = page.get("nextPageStart", start + len(chunk))
    content = "\n".join(lines)
    max_chars = client.settings.max_file_chars
    truncated = len(content) > max_chars
    return {
        "path": path,
        "ref": ref,
        "first_line": start_line,
        "line_count": len(lines),
        "more_lines_available": not is_last,
        "next_start_line": None if is_last else start_line + len(lines),
        "truncated_chars": truncated,
        "web_url": _web_browse_url(client.base_url, project_key, repo_slug, path, ref),
        "content": content[:max_chars] if truncated else content,
    }


@mcp.tool(annotations=READ_ONLY)
async def bitbucket_list_files(
    project_key: str, repo_slug: str, path: str = "", ref: str | None = None, limit: int = 1000,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Recursively list file paths in a repository (or under a sub-path). Good for getting an
    overview of a repo's layout or finding files by name."""
    base = f"{repo_path(project_key, repo_slug)}/files"
    url = f"{base}/{path_part(path)}" if path.strip("/") else base
    res = await use(ctx).paged(url, {"at": ref}, limit=limit, page_size=1000)
    return res


@mcp.tool(annotations=READ_ONLY)
async def bitbucket_list_branches(
    project_key: str, repo_slug: str, filter_text: str | None = None, limit: int = 50,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """List branches (most recently modified first), with the latest commit author/date/message."""
    res = await use(ctx).paged(
        f"{repo_path(project_key, repo_slug)}/branches",
        {"filterText": filter_text, "details": True, "orderBy": "MODIFICATION"},
        limit=limit,
    )
    return {**res, "values": [fmt_branch(b) for b in res["values"]]}


@mcp.tool(annotations=READ_ONLY)
async def bitbucket_list_tags(
    project_key: str, repo_slug: str, filter_text: str | None = None, limit: int = 50,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """List tags, newest first."""
    res = await use(ctx).paged(
        f"{repo_path(project_key, repo_slug)}/tags",
        {"filterText": filter_text, "orderBy": "MODIFICATION"},
        limit=limit,
    )
    return {
        **res,
        "values": [{"name": t.get("displayId"), "commit": t.get("latestCommit")} for t in res["values"]],
    }


@mcp.tool(annotations=READ_ONLY)
async def bitbucket_list_commits(
    project_key: str,
    repo_slug: str,
    ref: str | None = None,
    path: str | None = None,
    since: str | None = None,
    limit: int = 25,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """List commits, newest first. ref = branch/tag/commit to start from (default branch if
    omitted); path = only commits touching this file/folder; since = exclude commits reachable
    from this ref (e.g. ref="feature/x", since="master" shows what the branch adds)."""
    res = await use(ctx).paged(
        f"{repo_path(project_key, repo_slug)}/commits",
        {"until": ref, "path": path, "since": since},
        limit=limit,
        page_size=100,
    )
    return {**res, "values": [fmt_commit(c) for c in res["values"]]}


@mcp.tool(annotations=READ_ONLY)
async def bitbucket_get_commit(project_key: str, repo_slug: str, commit_id: str, max_changes: int = 200, ctx: Context | None = None) -> dict[str, Any]:
    """Get one commit with the list of files it changed."""
    client = use(ctx)
    base = f"{repo_path(project_key, repo_slug)}/commits/{seg(commit_id)}"
    commit = fmt_commit(await client.get_json(base))
    changes = await client.paged(f"{base}/changes", limit=max_changes)
    commit["changes"] = [
        {"path": (c.get("path") or {}).get("toString"), "type": c.get("type")} for c in changes["values"]
    ]
    commit["more_changes"] = changes["has_more"]
    return commit


@mcp.tool(annotations=READ_ONLY)
async def bitbucket_list_pull_requests(
    project_key: str,
    repo_slug: str,
    state: Literal["OPEN", "MERGED", "DECLINED", "ALL"] = "OPEN",
    target_branch: str | None = None,
    text: str | None = None,
    limit: int = 25,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """List pull requests in a repository. text filters on title/description; target_branch
    filters on the destination branch name (e.g. "master")."""
    params: dict[str, Any] = {"state": state, "order": "NEWEST", "filterText": text}
    if target_branch:
        params["at"] = target_branch if target_branch.startswith("refs/") else f"refs/heads/{target_branch}"
        params["direction"] = "INCOMING"
    res = await use(ctx).paged(
        f"{repo_path(project_key, repo_slug)}/pull-requests", params, limit=limit, page_size=100
    )
    return {**res, "values": [fmt_pr(p) for p in res["values"]]}


@mcp.tool(annotations=READ_ONLY)
async def bitbucket_my_pull_requests(
    role: Literal["AUTHOR", "REVIEWER", "PARTICIPANT", "ANY"] = "ANY",
    state: Literal["OPEN", "MERGED", "DECLINED"] = "OPEN",
    limit: int = 25,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Pull requests across all repos where the token owner is author/reviewer/participant."""
    res = await use(ctx).paged(
        f"{API}/dashboard/pull-requests",
        {"role": None if role == "ANY" else role, "state": state, "order": "NEWEST"},
        limit=limit,
        page_size=100,
    )
    return {**res, "values": [fmt_pr(p) for p in res["values"]]}


@mcp.tool(annotations=READ_ONLY)
async def bitbucket_get_pull_request(
    project_key: str, repo_slug: str, pr_id: int, include_comments: bool = True, max_comments: int = 100,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Get a pull request with full description, reviewers, changed files and (optionally)
    the comment threads including inline comment locations."""
    client = use(ctx)
    base = f"{repo_path(project_key, repo_slug)}/pull-requests/{seg(pr_id)}"
    pr = fmt_pr(await client.get_json(base), full=True)

    changes = await client.paged(f"{base}/changes", limit=300)
    pr["changed_files"] = [
        {"path": (c.get("path") or {}).get("toString"), "type": c.get("type")} for c in changes["values"]
    ]

    if include_comments:
        acts = await client.paged(f"{base}/activities", limit=max_comments * 3, page_size=100)
        comments: list[dict[str, Any]] = []

        def walk(comment: dict[str, Any], anchor: dict[str, Any] | None, depth: int) -> None:
            comments.append(
                {
                    "id": comment.get("id"),
                    "author": _user(comment.get("author")),
                    "created": _ts(comment.get("createdDate")),
                    "file": (anchor or {}).get("path"),
                    "line": (anchor or {}).get("line"),
                    "reply_depth": depth,
                    "severity": comment.get("severity"),
                    "state": comment.get("state"),
                    "text": _trim(comment.get("text"), 2000),
                }
            )
            for reply in comment.get("comments", []):
                walk(reply, anchor, depth + 1)

        for act in acts["values"]:
            if act.get("action") == "COMMENTED" and act.get("comment") and act.get("commentAction") == "ADDED":
                walk(act["comment"], act.get("commentAnchor"), 0)
            if len(comments) >= max_comments:
                break
        pr["comments"] = comments[:max_comments]
        pr["events"] = [
            {"action": a.get("action"), "user": _user(a.get("user")), "when": _ts(a.get("createdDate"))}
            for a in acts["values"]
            if a.get("action") in {"APPROVED", "UNAPPROVED", "REVIEWED", "MERGED", "DECLINED", "REOPENED", "OPENED"}
        ]
    return pr


@mcp.tool(annotations=READ_ONLY)
async def bitbucket_get_pull_request_diff(
    project_key: str,
    repo_slug: str,
    pr_id: int,
    path: str | None = None,
    context_lines: int = 3,
    max_chars: int = 60000,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Get the unified diff of a pull request (optionally for a single file path)."""
    base = f"{repo_path(project_key, repo_slug)}/pull-requests/{seg(pr_id)}/diff"
    url = f"{base}/{path_part(path)}" if path else base
    data = await use(ctx).get_json(url, {"contextLines": context_lines, "whitespace": "ignore-all"})
    text = diff_to_text(data)
    return {
        "pr_id": pr_id,
        "path": path,
        "truncated": len(text) > max_chars,
        "diff": text[:max_chars],
    }


@mcp.tool(annotations=READ_ONLY)
async def bitbucket_search_code(query: str, limit: int = 25, start: int = 0, ctx: Context | None = None) -> dict[str, Any]:
    """Full-text code search across every repository the token can read (requires Bitbucket's
    search index, which is on by default). Supports modifiers such as  project:KEY  repo:slug
    ext:yaml  lang:java  path:src/main  plus AND / OR / NOT and "exact phrases".
    Example: 'ServiceConfig project:PROJ ext:java'."""
    body = {
        "query": query,
        "entities": {"code": {"start": start, "limit": min(limit, 100)}},
        "limits": {"primary": min(limit, 100), "secondary": 0},
    }
    data = await use(ctx).post_json("/rest/search/latest/search", body)
    code = data.get("code") or {}
    hits = []
    for v in code.get("values", []):
        repo = v.get("repository") or {}
        hits.append(
            {
                "project_key": (repo.get("project") or {}).get("key"),
                "repo_slug": repo.get("slug"),
                "file": v.get("file"),
                "hit_count": v.get("hitCount"),
                "matches": [
                    {"line": ln.get("line"), "text": _strip_highlight(ln.get("text", ""))}
                    for ctx in v.get("hitContexts", [])
                    for ln in ctx
                ][:20],
            }
        )
    return {
        "query": query,
        "total": code.get("count"),
        "has_more": not code.get("isLastPage", True),
        "next_start": code.get("nextStart"),
        "results": hits,
    }


@mcp.tool(annotations=READ_ONLY)
async def bitbucket_find_commits_for_jira_issue(issue_key: str, limit: int = 50, ctx: Context | None = None) -> dict[str, Any]:
    """Find commits (across all repos) that reference a Jira issue key such as ABC-123.
    Requires the Bitbucket-Jira application link, which most corporate instances have."""
    res = await use(ctx).paged(
        f"/rest/jira/1.0/issues/{seg(issue_key.upper())}/commits", {"maxChanges": 0}, limit=limit, page_size=100
    )
    values = []
    for v in res["values"]:
        commit = v.get("toCommit") or v
        repo = v.get("repository") or {}
        values.append(
            {
                "project_key": (repo.get("project") or {}).get("key"),
                "repo_slug": repo.get("slug"),
                **fmt_commit(commit),
            }
        )
    return {**res, "issue_key": issue_key.upper(), "values": values}


def main() -> None:
    import logging

    for name in ("httpx2", "httpx", "httpcore2", "httpcore"):  # keep stderr quiet (URLs only, never the token)
        logging.getLogger(name).setLevel(logging.WARNING)
    client = get_client()
    # "Ask on connect": when the client starts this server and no token is known yet, open the
    # login page right away. Tool calls also prompt (and wait) if the user ignores it.
    if not client.settings.base_url:
        logging.getLogger(__name__).warning("BITBUCKET_URL is not set - every tool will report BLOCKED until it is.")
    elif client.settings.login_page and client.settings.prompt_on_start and not client.auth.current_token():
        client.auth.start_login(open_browser=True)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
