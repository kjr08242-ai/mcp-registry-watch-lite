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


def main(argv=None):
    ap = argparse.ArgumentParser(description="Diff the Official MCP Registry between two runs.")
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

    state = load_state(args.state)
    known = dict(state["servers"]) if state else {}
    baseline = state is None

    if args.since:
        since = args.since
    elif state and not args.full:
        since = iso_hours_ago(OVERLAP_HOURS)
    else:
        since = None  # full crawl

    try:
        entries, stats = crawl(min(max(args.limit, 1), 100), args.max_pages, since, args.timeout, args.verbose)
    except RuntimeError as exc:
        print("mcpwatch: %s" % exc, file=sys.stderr)
        return 2

    current, by_key = {}, {}
    for entry in entries:
        key = server_key(entry)
        by_key[key] = entry
        current[key] = fingerprint(entry)

    new = [(k, by_key[k]) for k in current if k not in known]
    updated = [(k, by_key[k]) for k in current if k in known and known[k] != current[k]]
    removed = []
    # Only a complete crawl can prove a server is gone. A truncated one just did
    # not reach the end of the list, and calling that REMOVED would be wrong.
    if since is None and not stats["truncated"]:
        removed = [(key, None) for key in known if key not in current]

    generated_at = iso_now()
    payload = {
        "generatedAt": generated_at,
        "registry": REGISTRY,
        "baseline": baseline,
        "mode": "full" if since is None else "incremental",
        "window": since,
        "stats": dict(stats, read=len(current), known=len(known), stateFile=args.state),
        "new": [{"server": k, "detail": describe(e)} for k, e in new],
        "updated": [{"server": k, "detail": describe(e)} for k, e in updated],
        "removed": [{"server": k} for k, _ in removed],
    }

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        label = " (first run: baseline)" if baseline and since is None else ""
        print("mcpwatch — %s mode%s, %d record(s) from %d page(s) in %ss"
              % (payload["mode"], label, len(current), stats["pages"], stats["seconds"]))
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
        merged = dict(known)
        merged.update(current)
        if since is None:
            merged = current
        save_state(args.state, merged, generated_at)

    return 0 if not (new or updated or removed) else 1


if __name__ == "__main__":
    sys.exit(main())
