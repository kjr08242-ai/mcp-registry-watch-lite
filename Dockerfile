# syntax=docker/dockerfile:1
#
# mcp-registry-watch-lite — one Python file, standard library only.
#
# The same file is both a CLI and a stdio MCP server. The image below runs it as
# the MCP server (`--mcp`), so a client that launches the container gets
# `registry_changes` without installing anything:
#
#   docker build -t mcp-registry-watch-lite .
#   docker run -i --rm mcp-registry-watch-lite
#
FROM python:3.12-slim

LABEL org.opencontainers.image.title="mcp-registry-watch-lite" \
      org.opencontainers.image.description="Tells an agent what changed in the Official MCP Registry (stdio MCP server, no dependencies)." \
      org.opencontainers.image.url="https://github.com/kjr08242-ai/mcp-registry-watch-lite" \
      org.opencontainers.image.source="https://github.com/kjr08242-ai/mcp-registry-watch-lite" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8

WORKDIR /app

# No pip install: the server imports only the standard library.
COPY mcpwatch.py README.md LICENSE /app/

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin mcpwatch

USER mcpwatch

# stdio MCP server: JSON-RPC on stdin, responses on stdout, progress on stderr.
ENTRYPOINT ["python3", "/app/mcpwatch.py", "--mcp"]
