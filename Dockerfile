# Bitbucket Server MCP - stdio server, started by VS Code with `docker run -i --rm`.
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

# The PAT and URL come from VS Code at run time (`docker run -e BITBUCKET_PAT -e BITBUCKET_URL`);
# neither is ever stored in the image.
ENTRYPOINT ["bitbucket-server-mcp"]
