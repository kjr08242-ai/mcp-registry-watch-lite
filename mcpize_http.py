#!/usr/bin/env python3
"""mcpize_http.py — HTTP entry point for mcp-registry-watch-lite on MCPize.

MCPize hosts a server as a container reached over HTTP: it expects an MCP
endpoint (Streamable HTTP) and reads the port from $PORT. The repo's
mcpwatch.py is a *stdio* server (JSON-RPC on stdin/stdout), which MCPize can
only reach through its stdio bridge. This file serves the same read-only tool
over HTTP instead, with no dependency beyond the standard library.

  GET  /health, /   -> 200 {"status": "healthy"}
  POST /mcp         -> JSON-RPC 2.0 (initialize, ping, tools/list, tools/call)
  other methods     -> 405

Differences from the stdio tool, on purpose (hosted servers are stateless):
  * No `full` argument. It needs a saved snapshot that a stateless container
    does not have, so it would list the whole registry as "new".
  * The text reply says CHANGED (records whose registry entry was updated
    since `since`: new servers and new versions), instead of NEW / UPDATED /
    REMOVED which only make sense against a snapshot held on disk.
  * The crawl stops at MCPWATCH_MAX_PAGES (default 100 -> 10,000 records) so a
    single call stays inside a gateway timeout. The output says when it
    stopped early.

Place this file next to mcpwatch.py (same directory). Python 3.8+.

    PORT=8080 python3 mcpize_http.py
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import mcpwatch

MCP_PATH = "/mcp"
SERVER_INFO = {"name": "mcp-registry-watch", "version": "1.1.0"}
MAX_PAGES = int(os.environ.get("MCPWATCH_MAX_PAGES", "100"))
TIMEOUT = float(os.environ.get("MCPWATCH_TIMEOUT", "30"))

# Hosted tool schema: same name and meaning as the stdio `registry_changes`,
# minus `full` (see module docstring).
TOOL = {
    "name": "registry_changes",
    "title": "MCP Registry changes",
    "description": (
        "Lists servers in the Official MCP Registry (registry.modelcontextprotocol.io) "
        "whose record was updated since an ISO 8601 timestamp: new servers and new "
        "versions, each as name@version with its description and website. Reads the "
        "registry live and follows every page. Read-only; no account, key or install step."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "since": {
                "type": "string",
                "description": "ISO 8601 timestamp, e.g. 2026-12-25T00:00:00Z. Defaults to 24 hours ago.",
            },
            "limit": {
                "type": "integer",
                "description": "Rows printed (default 25, max 200).",
            },
        },
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True, "openWorldHint": True},
}


def hosted_text(scan, limit):
    """Plain-text reply for the hosted (stateless) tool."""
    payload = scan["payload"]
    stats = payload["stats"]
    rows = scan["new"]  # every record in the window; no snapshot to diff against
    lines = [
        "MCP Registry changes since %s — %d record(s) from %d page(s) in %ss"
        % (payload["window"], stats["read"], stats["pages"], stats["seconds"]),
        "(records whose registry entry was updated in this window: new servers and new versions)",
    ]
    if stats["truncated"]:
        lines.append(
            "! stopped at the page cap (%d pages): this list is partial — use a later `since`"
            % stats["pages"]
        )
    lines.append("")
    lines.append("CHANGED (%d)" % len(rows))
    for key, entry in rows[:limit]:
        lines.append("  %s — %s" % (key, mcpwatch.describe(entry)))
    if len(rows) > limit:
        lines.append("  … and %d more" % (len(rows) - limit))
    return "\n".join(lines)


def handle_message(msg, state_path):
    """One JSON-RPC message -> reply dict, or None for notifications."""
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    method = msg.get("method") or ""
    if method.startswith("notifications/") or method == "initialized":
        return None
    msg_id = msg.get("id")
    if method == "initialize":
        params = msg.get("params") or {}
        wanted = params.get("protocolVersion")
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": wanted if isinstance(wanted, str) else mcpwatch.MCP_PROTOCOL,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": [TOOL]}}
    if method == "tools/call":
        params = msg.get("params") or {}
        if params.get("name") != TOOL["name"]:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32602, "message": "unknown tool: %s" % params.get("name")},
            }
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}
        since = args.get("since")
        if not since:
            since = mcpwatch.iso_hours_ago(24)
        if not isinstance(since, str):
            since = str(since)
        try:
            limit = max(1, min(int(args.get("limit", 25)), 200))
        except (TypeError, ValueError):
            limit = 25
        try:
            scan = mcpwatch.diff_scan(
                state_path, since=since, full=False, page_size=100,
                max_pages=MAX_PAGES, timeout=TIMEOUT,
            )
            text = hosted_text(scan, limit)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"content": [{"type": "text", "text": text}], "isError": False},
            }
        except (RuntimeError, ValueError) as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": "registry read failed: %s" % exc}],
                    "isError": True,
                },
            }
    return {"jsonrpc": "2.0", "id": msg_id,
            "error": {"code": -32601, "message": "method not found: %s" % method}}


class Handler(BaseHTTPRequestHandler):
    server_version = "mcp-registry-watch-http/1.1"
    protocol_version = "HTTP/1.1"
    state_path = mcpwatch.DEFAULT_STATE  # never written in this mode

    def _send_json(self, status, obj, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/health", "/"):
            self._send_json(200, {"status": "healthy"})
            return
        if path == MCP_PATH:
            # Stateless server: no server-initiated SSE stream on GET.
            self.send_response(405)
            self.send_header("Allow", "POST")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send_json(404, {"error": "not found"})

    def do_DELETE(self):
        if self.path.split("?", 1)[0] == MCP_PATH:
            self.send_response(405)
            self.send_header("Allow", "POST")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path != MCP_PATH:
            self._send_json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            msg = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"jsonrpc": "2.0", "id": None,
                                  "error": {"code": -32700, "message": "parse error"}})
            return
        if isinstance(msg, list):
            replies = [r for r in (handle_message(m, self.state_path) for m in msg) if r is not None]
            out = replies or None
        else:
            out = handle_message(msg, self.state_path)
        if out is None:
            # Notification / response: accepted, no body.
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send_json(200, out)

    def log_message(self, fmt, *args):  # stderr only, no request bodies
        sys.stderr.write("[http] %s - %s\n" % (self.address_string(), fmt % args))


def main():
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    state_path = os.environ.get("MCPWATCH_STATE", mcpwatch.DEFAULT_STATE)
    Handler.state_path = state_path
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    sys.stderr.write("mcpize_http: listening on http://%s:%d%s (health /health)\n" % (host, port, MCP_PATH))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
