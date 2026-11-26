# bitbucket-server-mcp

A **read-only** MCP server for **Bitbucket Server / Data Center** (set `BITBUCKET_URL` to your server).
It follows the same pattern as the Confluence tutorial *"Build Your Own JIRA MCP Server"*: Python, the official MCP SDK v2
(`from mcp.server import MCPServer`), `httpx2`, `@mcp.tool()` functions wrapping a REST API, and a `src/main.py` entry point
that Copilot starts with `uv --directory … run src/main.py`.

What it adds on top of the tutorial:

- **VS Code asks each user for their own PAT** (masked input box) and keeps it in VS Code's secure storage. No token in any file.
- 17 read-only Bitbucket tools (below), with paging, readable errors for the agent, and no token ever logged.
- Uses the Windows certificate store, so the corporate root CA works without extra setup. Respects `HTTPS_PROXY`.
- Optional Docker image.

## Tools

| Tool | What it does |
|---|---|
| `bitbucket_check_connection` | Server version and who the token authenticates as. Run this first. |
| `bitbucket_list_projects` | Projects visible to the token (filter by name). |
| `bitbucket_search_repositories` | Find repos by partial name, across all projects or within one. |
| `bitbucket_get_repository` | Repo details, clone URLs, default branch. |
| `bitbucket_list_directory` | Immediate children of a folder at any branch/tag/commit. |
| `bitbucket_list_files` | Recursive file list (whole repo or a sub-path). |
| `bitbucket_read_file` | File contents, paged for big files. |
| `bitbucket_search_code` | Full-text code search across all repos (`project:KEY repo:slug ext:java lang:python path:src`). |
| `bitbucket_list_branches` / `bitbucket_list_tags` | Refs with latest commit info. |
| `bitbucket_list_commits` / `bitbucket_get_commit` | History (by ref / path / range) and changed files. |
| `bitbucket_list_pull_requests` | PRs in a repo by state, target branch, text. |
| `bitbucket_my_pull_requests` | Your PRs across all repos (author / reviewer). |
| `bitbucket_get_pull_request` | PR details, reviewers, changed files, comment threads (incl. inline file/line). |
| `bitbucket_get_pull_request_diff` | Unified diff of a PR (or one file in it). |
| `bitbucket_find_commits_for_jira_issue` | Commits that reference a Jira key (e.g. `ABC-123`) via the Jira app link. |

Also `bitbucket_login` / `bitbucket_logout`, used only by the browser-login fallback (see the end).
Nothing in this server can write to Bitbucket.

## Project layout

```
bitbucket-server-mcp/
├─ src/
│  ├─ main.py                      # entry point (tutorial Step 6/7): uv run src/main.py
│  └─ bitbucket_server_mcp/
│     ├─ server.py                 # MCPServer + all @mcp.tool() definitions
│     ├─ client.py                 # httpx2 client for /rest/api/1.0 (paging, errors)
│     └─ auth.py                   # where the PAT comes from (+ browser-login fallback)
├─ tests/                          # pytest + end-to-end MCP test over stdio
├─ examples/                       # mcp.json for other projects, Docker, Claude Code
├─ .vscode/mcp.json                # runs the server from this folder (for trying it out)
├─ Dockerfile
├─ pyproject.toml, uv.lock, .python-version
```

## Setup (same as the tutorial)

1. Install [uv](https://docs.astral.sh/uv/) if you don't have it: `winget install --id=astral-sh.uv -e`
2. Unzip this folder somewhere permanent, e.g. `C:\tools\bitbucket-server-mcp`, and install the dependencies:

   ```powershell
   cd C:\tools\bitbucket-server-mcp
   uv sync
   ```

3. **Import the MCP into another project (tutorial Step 7).** In the project where you want to use it, create
   `.vscode/mcp.json` (copy of [`examples/vscode-mcp.json`](examples/vscode-mcp.json)):

   ```json
   {
     "inputs": [
       {
         "type": "promptString",
         "id": "bitbucket-pat",
         "description": "Bitbucket Personal Access Token for https://<your-bitbucket-server> (Manage account > HTTP access tokens, Project read + Repository read)",
         "password": true
       }
     ],
     "servers": {
       "bitbucket-server": {
         "command": "uv",
         "args": ["--directory", "C:/tools/bitbucket-server-mcp", "run", "src/main.py"],
         "env": {
           "BITBUCKET_URL": "https://<your-bitbucket-server>",
           "BITBUCKET_PAT": "${input:bitbucket-pat}"
         }
       }
     }
   }
   ```

   Compared with the tutorial, only `inputs` and `env` are new. Change the path in `--directory` to where you unzipped it.
   Forward slashes work on Windows, or escape backslashes (`C:\\tools\\…`).

4. **Start it.** Use the **Start** link above `"bitbucket-server"` in `mcp.json`, or just use Copilot in **Agent** mode.
   VS Code shows a masked box: **"Bitbucket Personal Access Token…"**. Paste your PAT and press Enter.
5. **Test it (tutorial Step 8):** in Copilot Agent mode ask *"Check my Bitbucket connection"* or
   *"Find repositories with 'api' in the name on Bitbucket"*.

**Creating a PAT:** Bitbucket → your avatar → **Manage account → HTTP access tokens → Create token**, with
**Project read** and **Repository read**. Set an expiry.

**Each teammate is asked for their own PAT**, even with a shared `.vscode/mcp.json` committed to the repo.
VS Code reuses the stored value afterwards. If the token is wrong or expired, tools answer
*"Unauthorized - Bitbucket rejected the PAT…"*. Re-enter the `bitbucket-pat` input in `mcp.json` (or change
its `id`, e.g. `bitbucket-pat-2`, in both places to force a new prompt), then restart the server.

### Debugging with the MCP Inspector

`mcp[cli]` (as in the tutorial) includes the inspector. It needs Node.js:

```powershell
uv run mcp dev src/main.py --with-editable .
```

In the Inspector, add `BITBUCKET_PAT` under **Environment Variables**, then **Connect** and try the tools.

## Run with plain Python + pip (no uv)

Needs Python 3.10+. In the project folder:

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt     # macOS/Linux: .venv/bin/python -m pip ...
```

Then use [`examples/vscode-mcp.pip.json`](examples/vscode-mcp.pip.json) as `.vscode/mcp.json`. Same `inputs`/`env`,
but `command` is the venv's Python and `args` is `src/main.py` (both absolute paths; on macOS/Linux the Python is
`.venv/bin/python`). Running `src/main.py` puts `src/` on the import path, so the project itself needs no install.

## Run with Docker (alternative to uv)

Needs Docker Desktop running.

```powershell
docker build -t bitbucket-server-mcp:latest .
```

Then use [`examples/vscode-mcp.docker.json`](examples/vscode-mcp.docker.json) as `.vscode/mcp.json`. Same `inputs`
block, but the server line is:

```json
"command": "docker",
"args": ["run", "-i", "--rm", "-e", "BITBUCKET_PAT", "-e", "BITBUCKET_URL", "bitbucket-server-mcp:latest"],
"env": { "BITBUCKET_PAT": "${input:bitbucket-pat}", "BITBUCKET_URL": "https://<your-bitbucket-server>" }
```

- `-e BITBUCKET_PAT` with no value copies the PAT from VS Code's environment, so it never shows in the command line or the image.
- `-i` is required (stdio). Don't add `-d` or `-t`.
- `CERTIFICATE_VERIFY_FAILED` → put the company root CA as a `.crt` in `certs\` (see `certs\README.txt`) and rebuild.
- Behind an HTTP proxy add `"-e", "HTTPS_PROXY"` to `args` and set it in `env`.
- Network/VPN check (should print `{"state":"RUNNING"}`):
  `docker run --rm --entrypoint python bitbucket-server-mcp:latest -c "import truststore,urllib.request;truststore.inject_into_ssl();print(urllib.request.urlopen('https://<your-bitbucket-server>/status').read().decode())"`
- Share it by pushing the image to your internal registry and using that image name in `mcp.json`.

## Configuration (environment variables)

| Variable | Default | Notes |
|---|---|---|
| `BITBUCKET_PAT` / `BITBUCKET_TOKEN` | (none) | In VS Code comes from the `bitbucket-pat` input. |
| `BITBUCKET_URL` | (none, required) | Base URL of your Bitbucket server, no trailing `/rest`. |
| `BITBUCKET_CA_BUNDLE` | (system store) | Path to a `.pem` if TLS fails behind an inspecting proxy. |
| `BITBUCKET_TIMEOUT` | `30` | Seconds per request. |
| `BITBUCKET_MAX_FILE_CHARS` | `200000` | Cap on characters returned by `bitbucket_read_file`. |
| `BITBUCKET_LOGIN_PAGE` | `true` (`false` in Docker) | Browser-login fallback when no PAT is given (see below). |
| `BITBUCKET_PROMPT_ON_START` | `true` | Fallback only: open the login page as soon as the server starts. |
| `BITBUCKET_LOGIN_WAIT_SECONDS` | `180` | Fallback only: how long a tool call waits for the login page. |

## How this differs from the tutorial code

| | Tutorial | This server | Why |
|---|---|---|---|
| Server | `MCPServer("jira-test")` in one `main.py` | `MCPServer("bitbucket-server")` in `server.py`, `src/main.py` starts it | 17 tools are easier to maintain in a package. Launched the same way. |
| Credentials | `os.environ["JIRA_EMAIL"/"JIRA_PWD"]`, Basic auth | `BITBUCKET_PAT` from a VS Code password input, Bearer auth | Bitbucket Server PATs are Bearer tokens. The input box means nothing is set by hand or stored in files. |
| HTTP client | new `httpx2.AsyncClient()` per call | one shared `httpx2.AsyncClient` with timeouts, system CA store, paging | Faster, and works behind the corporate CA. |
| Errors | `return None` → "Unable to fetch…" | raises `ToolError` with the real reason (Unauthorized / Forbidden / Not found / BLOCKED) | The agent can tell the user what to fix. In SDK v2 only `ToolError` messages reach the model; other exceptions become "Error executing tool". |
| Tool metadata | docstring | docstring + `ToolAnnotations(read_only_hint=True, …)` | Copilot can see the tools are safe and read-only. |

## Troubleshooting

| Message | Fix |
|---|---|
| VS Code never asks for the PAT | `"BITBUCKET_PAT": "${input:bitbucket-pat}"` must match the input `id` exactly. |
| `Unauthorized - Bitbucket rejected the PAT` | Re-enter the `bitbucket-pat` input (or rename its id) and restart the server. |
| `Forbidden` | Your PAT lacks read access to that project/repo. |
| `Could not connect` / certificate errors | Check VPN. Set `BITBUCKET_CA_BUNDLE` to the corporate root CA (Docker: `certs\`). |
| `bitbucket_search_code` → Not found | Code search is disabled on the Bitbucket instance. |
| `find_commits_for_jira_issue` → Not found | No Bitbucket↔Jira application link on the instance. |
| Server fails to start from VS Code | Run `uv --directory C:/tools/bitbucket-server-mcp run src/main.py` in a terminal to see the error (Ctrl+C to stop). |

## Other clients (Claude Desktop / Claude Code)

They have no password-prompt feature in their config. If no PAT reaches the server, it opens its own small
**Connect to Bitbucket** page in the browser (127.0.0.1 only). The token is verified and saved in Windows Credential
Manager. `bitbucket_login` / `bitbucket_logout` re-enter or forget it. See [`examples/claude-code.md`](examples/claude-code.md).
This never appears in VS Code when the `inputs` config above is used.

## Development

```bash
uv sync --extra dev
uv run pytest                    # unit tests (mocked Bitbucket API)
uv run python tests/e2e_stdio.py # real MCP client <-> server over stdio, incl. `uv --directory … run src/main.py`
```

Adding a tool: an `async def` in `src/bitbucket_server_mcp/server.py` with `@mcp.tool(annotations=READ_ONLY)` and a
docstring. Call `use(ctx).get_json(...)` / `.paged(...)` and `raise BitbucketError("…")` for expected failures.
Bitbucket Server REST reference: https://developer.atlassian.com/server/bitbucket/rest/
