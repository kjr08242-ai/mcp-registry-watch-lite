#!/usr/bin/env python3
"""mcpwatch — keep a diff of the Official MCP Registry in one file.

Reads https://registry.modelcontextprotocol.io, compares it with the snapshot
saved on the previous run, and prints what is new, what was edited and (on a
full run) what disappeared. Designed to sit in a cron job or a GitHub Actions
schedule and print nothing when nothing changed.

    python3 mcpwatch.py                 # incremental diff, saves the new snapshot
    python3 mcpwatch.py --full          # crawl everything (also detects REMOVED)
    python3 mcpwatch.py --json          # machine-readable
    python3 mcpwatch.py --dry-run       # report only, leave the snapshot alone
    python3 mcpwatch.py --state s.json  # keep the snapshot somewhere else

Exit codes: 0 nothing changed, 1 changes found, 2 the registry could not be read.

Python 3.8+, standard library only. No account, no API key, no dependency.
"""

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

REGISTRY = "https://registry.modelcontextprotocol.io"
PATH = "/v0.1/servers"
USER_AGENT = "mcpwatch/1.0 (+https://github.com/kjr08242-ai/mcp-registry-watch-lite)"
DEFAULT_STATE = os.path.join(
    os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state")), "mcpwatch", "state.json"
)
OVERLAP_HOURS = 6  # re-read a window before the last run so a slow publish cannot slip through


def official_meta(entry):
    """The registry keeps its own bookkeeping under _meta, not in server."""
    meta = entry.get("_meta") or {}
    return meta.get("io.modelcontextprotocol.registry/official") or {}


def server_key(entry):
    """name@version identifies exactly one published version of one server."""
    server = entry.get("server") or {}
    return "%s@%s" % (server.get("name", "?"), server.get("version", "?"))


def fingerprint(entry):
    """Hash the fields a reader would notice, so an edit without a version bump still counts."""
    server = entry.get("server") or {}
    material = {
        "description": server.get("description"),
        "title": server.get("title"),
        "websiteUrl": server.get("websiteUrl"),
        "repository": (server.get("repository") or {}).get("url"),
        "remotes": sorted(r.get("url", "") for r in (server.get("remotes") or []) if isinstance(r, dict)),
        "packages": sorted(
            "%s:%s" % (p.get("registryType", ""), p.get("identifier", ""))
            for p in (server.get("packages") or [])
            if isinstance(p, dict)
        ),
        "updatedAt": official_meta(entry).get("updatedAt"),
        "status": official_meta(entry).get("status"),
    }
    blob = json.dumps(material, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def describe(entry):
    server = entry.get("server") or {}
    meta = official_meta(entry)
    bits = [server.get("description") or ""]
    if server.get("websiteUrl"):
        bits.append(server["websiteUrl"])
    if meta.get("status") and meta["status"] != "active":
        bits.append("status=%s" % meta["status"])
    return " · ".join(b for b in bits if b)


def request_page(params, timeout, retries=3):
    url = "%s%s?%s" % (REGISTRY, PATH, urllib.parse.urlencode(params))
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    last = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError) as exc:
            last = exc
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("registry request failed (%s): %s" % (url, last))


def crawl(page_size, max_pages, updated_since, timeout, verbose):
    """Follow nextCursor to the end. Returns (entries, stats)."""
    entries, cursor, pages, seen = [], None, 0, set()
    started = time.time()
    while pages < max_pages:
        params = {"limit": str(page_size), "version": "latest"}
        if updated_since:
            params["updated_since"] = updated_since
        if cursor:
            params["cursor"] = cursor
        data = request_page(params, timeout)
        page = data.get("servers") or []
        entries.extend(page)
        pages += 1
        if verbose:
            print("  page %d: %d items (total %d)" % (pages, len(page), len(entries)), file=sys.stderr)
        cursor = (data.get("metadata") or {}).get("nextCursor")
        if not cursor or cursor in seen:
            break
        seen.add(cursor)
    return entries, {
        "pages": pages,
        "seconds": round(time.time() - started, 1),
        "truncated": bool(cursor) and pages >= max_pages,
    }


def load_state(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise SystemExit("could not read state file %s: %s" % (path, exc))
    state.setdefault("servers", {})
    return state


def save_state(path, servers, generated_at):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"generatedAt": generated_at, "servers": servers}, fh,
                  ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def iso_now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def iso_hours_ago(hours):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hours * 3600))


def diff_scan(state_path, since=None, full=False, page_size=100, max_pages=600,
              timeout=30.0, verbose=False):
    """Crawl the registry and compare it with the saved snapshot. Never writes."""
    state = load_state(state_path)
    known = dict(state["servers"]) if state else {}
    baseline = state is None
    if since:
        window = since
    elif state and not full:
        window = iso_hours_ago(OVERLAP_HOURS)
    else:
        window = None  # full crawl

    entries, stats = crawl(min(max(page_size, 1), 100), max_pages, window, timeout, verbose)

    current, by_key = {}, {}
    for entry in entries:
        key = server_key(entry)
        by_key[key] = entry
        current[key] = fingerprint(entry)

    added = [(k, by_key[k]) for k in current if k not in known]
    changed = [(k, by_key[k]) for k in current if k in known and known[k] != current[k]]
    gone = []
    # Only a complete crawl can prove a server is gone. A truncated one just did
    # not reach the end of the list, and calling that REMOVED would be wrong.
    if window is None and not stats["truncated"]:
        gone = [(key, None) for key in known if key not in current]

    payload = {
        "generatedAt": iso_now(),
        "registry": REGISTRY,
        "baseline": baseline,
        "mode": "full" if window is None else "incremental",
        "window": window,
        "stats": dict(stats, read=len(current), known=len(known), stateFile=state_path),
        "new": [{"server": k, "detail": describe(e)} for k, e in added],
        "updated": [{"server": k, "detail": describe(e)} for k, e in changed],
        "removed": [{"server": k} for k, _ in gone],
    }
    return {"payload": payload, "new": added, "updated": changed, "removed": gone,
            "baseline": baseline, "current": current, "known": known}


# --- MCP server mode -------------------------------------------------------
# A stdio MCP server (JSON-RPC 2.0 over stdin/stdout) so an MCP client can ask
# what changed instead of running the CLI itself. Nothing is written to stdout
# except protocol messages.

MCP_PROTOCOL = "2025-06-18"
SERVER_INFO = {"name": "mcp-registry-watch", "version": "1.1.0"}
TOOL = {
    "name": "registry_changes",
    "title": "MCP Registry changes",
    "description": (
        "What changed in the Official MCP Registry (registry.modelcontextprotocol.io): "
        "servers that are NEW, UPDATED or REMOVED since a point in time. "
        "Read-only; needs no account, key or install step."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "since": {
                "type": "string",
                "description": "ISO 8601 timestamp, e.g. 2026-12-10T00:00:00Z. Defaults to 24 hours ago.",
            },
            "full": {
                "type": "boolean",
                "description": "Crawl the whole registry so REMOVED can be detected. Slower (minutes).",
            },
            "limit": {
                "type": "integer",
                "description": "Rows printed per section (default 25, max 200).",
            },
        },
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True, "openWorldHint": True},
}


def tool_text(payload, added, changed, gone, limit):
    stats = payload["stats"]
    lines = ["MCP Registry diff — %s mode, %d record(s) from %d page(s) in %ss"
             % (payload["mode"], stats["read"], stats["pages"], stats["seconds"])]
    if payload["window"]:
        lines.append("window: servers updated since %s (+%dh overlap)" % (payload["window"], OVERLAP_HOURS))
    if payload["baseline"] and payload["mode"] == "full":
        lines.append("first run against this state file: every record counts as NEW")
    if stats["truncated"]:
        lines.append("! stopped at the page cap: this snapshot is partial and REMOVED is not computed")
    for label, rows in (("NEW", added), ("UPDATED", changed), ("REMOVED", gone)):
        lines.append("")
        lines.append("%s (%d)" % (label, len(rows)))
        for key, entry in rows[:limit]:
            lines.append("  %s — %s" % (key, describe(entry) if entry else "no longer in the registry"))
        if len(rows) > limit:
            lines.append("  … and %d more" % (len(rows) - limit))
    return "\n".join(lines)


def serve_mcp(state_path, page_size, max_pages, timeout):
    """Speak MCP over stdio until stdin closes."""

    def handle(msg):
        if not isinstance(msg, dict):
            return None
        method = msg.get("method") or ""
        if method.startswith("notifications/") or method == "initialized":
            return None
        msg_id = msg.get("id")
        if method == "initialize":
            params = msg.get("params") or {}
            wanted = params.get("protocolVersion")
            return {"jsonrpc": "2.0", "id": msg_id, "result": {
                "protocolVersion": wanted if isinstance(wanted, str) else MCP_PROTOCOL,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            }}
        if method == "ping":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": [TOOL]}}
        if method == "tools/call":
            params = msg.get("params") or {}
            if params.get("name") != TOOL["name"]:
                return {"jsonrpc": "2.0", "id": msg_id,
                        "error": {"code": -32602, "message": "unknown tool: %s" % params.get("name")}}
            args = params.get("arguments") or {}
            try:
                full = bool(args.get("full"))
                since = None if full else (args.get("since") or iso_hours_ago(24))
                try:
                    limit = max(1, min(int(args.get("limit", 25)), 200))
                except (TypeError, ValueError):
                    limit = 25
                scan = diff_scan(state_path, since=since, full=full, page_size=page_size,
                                 max_pages=max_pages, timeout=timeout)
                text = tool_text(scan["payload"], scan["new"], scan["updated"],
                                 scan["removed"], limit)
                return {"jsonrpc": "2.0", "id": msg_id,
                        "result": {"content": [{"type": "text", "text": text}], "isError": False}}
            except (RuntimeError, ValueError) as exc:
                return {"jsonrpc": "2.0", "id": msg_id,
                        "result": {"content": [{"type": "text", "text": "registry read failed: %s" % exc}],
                                   "isError": True}}
        return {"jsonrpc": "2.0", "id": msg_id,
                "error": {"code": -32601, "message": "method not found: %s" % method}}

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, list):
            replies = [r for r in (handle(m) for m in msg) if r]
            out = replies or None
        else:
            out = handle(msg)
        if out is None:
            continue
        sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Diff the Official MCP Registry between two runs.")
    ap.add_argument("--mcp", action="store_true", help="run as a stdio MCP server for MCP clients")
    ap.add_argument("--state", default=DEFAULT_STATE, help="snapshot file (default: %s)" % DEFAULT_STATE)
    ap.add_argument("--full", action="store_true", help="crawl the whole registry and detect REMOVED servers")
    ap.add_argument("--since", metavar="ISO8601", help="only read servers updated after this time")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    ap.add_argument("--dry-run", action="store_true", help="report only, keep the snapshot untouched")
    ap.add_argument("--limit", type=int, default=100, help="page size, 1-100 (default 100)")
    ap.add_argument("--max-pages", type=int, default=600, help="stop after this many pages (default 600)")
    ap.add_argument("--timeout", type=float, default=30.0, help="per-request timeout, seconds (default 30)")
    ap.add_argument("--verbose", "-v", action="store_true", help="page progress on stderr")
    args = ap.parse_args(argv)

    if args.mcp:
        return serve_mcp(args.state, args.limit, args.max_pages, args.timeout)

    try:
        scan = diff_scan(args.state, since=args.since, full=args.full, page_size=args.limit,
                         max_pages=args.max_pages, timeout=args.timeout, verbose=args.verbose)
    except RuntimeError as exc:
        print("mcpwatch: %s" % exc, file=sys.stderr)
        return 2

    payload, new, updated, removed = scan["payload"], scan["new"], scan["updated"], scan["removed"]
    baseline, stats = scan["baseline"], payload["stats"]
    since = payload["window"]

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        label = " (first run: baseline)" if baseline and since is None else ""
        print("mcpwatch — %s mode%s, %d record(s) from %d page(s) in %ss"
              % (payload["mode"], label, stats["read"], stats["pages"], stats["seconds"]))
        if since:
            print("  window: updated since %s (+%dh overlap)" % (since, OVERLAP_HOURS))
        if stats["truncated"]:
            print("  ! stopped at --max-pages, this snapshot is partial (no REMOVED computed)")
        for label, rows in (("NEW", new), ("UPDATED", updated), ("REMOVED", removed)):
            print("\n%s (%d)" % (label, len(rows)))
            for key, entry in rows:
                print("  %-52s %s" % (key, describe(entry) if entry else "no longer in the registry"))
        if payload["mode"] == "incremental":
            print("\n(REMOVED needs --full: an incremental run only reads what changed.)")

    if not args.dry_run:
        merged = dict(scan["known"])
        merged.update(scan["current"])
        if since is None:
            merged = scan["current"]
        save_state(args.state, merged, payload["generatedAt"])

    return 0 if not (new or updated or removed) else 1


if __name__ == "__main__":
    sys.exit(main())
