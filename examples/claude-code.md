Claude Code has no password-prompt feature in its config, so the PAT comes from your environment
(or, if none is set, the server opens its own local login page in the browser).

Tutorial-style (uv):

    claude mcp add bitbucket-server -e BITBUCKET_URL=https://<your-bitbucket-server> -- uv --directory C:/tools/bitbucket-server-mcp run src/main.py

Docker:

    claude mcp add bitbucket-server -- docker run -i --rm -e BITBUCKET_PAT -e BITBUCKET_URL=https://<your-bitbucket-server> bitbucket-server-mcp:latest
