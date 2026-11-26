# Bitbucket Server MCP - stdio server, started by VS Code / Claude with `docker run -i --rm`.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Optional corporate root CA(s): put PEM files named *.crt in ./certs before building.
# They are trusted by both pip (during the build) and the MCP server (at runtime).
COPY certs/ /usr/local/share/ca-certificates/corp/
RUN update-ca-certificates >/dev/null 2>&1 || true
ENV PIP_CERT=/etc/ssl/certs/ca-certificates.crt

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install . \
 && useradd --create-home --uid 10001 mcp

USER mcp

# In a container there is no browser or credential store: the PAT must come from the
# MCP client (VS Code's `bitbucket-pat` input -> `docker run -e BITBUCKET_PAT`).
# BITBUCKET_URL has no default: pass it with `docker run -e BITBUCKET_URL=...`.
ENV BITBUCKET_LOGIN_PAGE=false \
    PYTHON_KEYRING_BACKEND=keyring.backends.null.Keyring

ENTRYPOINT ["bitbucket-server-mcp"]
