# mcp-registry-watch-lite

One file. No dependencies. Tells you **what changed in the Official MCP Registry** since your last run —
so you stop re-reading 40,000 records to find the three that matter this morning.

Glama listing: <https://glama.ai/mcp/servers/kjr08242-ai/mcp-registry-watch-lite>

```bash
curl -O https://raw.githubusercontent.com/kjr08242-ai/mcp-registry-watch-lite/main/mcpwatch.py
python3 mcpwatch.py            # first run: baseline snapshot
python3 mcpwatch.py            # later runs: only what changed
```

Real output (2026-12-17, incremental run over a 24-hour window):

```
$ python3 mcpwatch.py --since 2026-12-16T12:00:00Z
mcpwatch — incremental mode, 2,259 record(s) from 23 page(s) in 5.8s
  window: updated since 2026-12-16T12:00:00Z (+6h overlap)

NEW (1)
  com.thecharterdesk/yacht-charter@1.0.1064   Live prices, availability and deals on 11,900+ charter yachts worldwide.
UPDATED (0)
REMOVED (0)
```

Exit codes: `0` nothing changed · `1` something changed · `2` the registry could not be read.
That makes it usable as a cron job or a CI step with no wrapper.

## Why a diff instead of a query

The registry exposes `GET /v0.1/servers` with cursor pagination
(`metadata.nextCursor`) and an `updated_since` filter. Four things go wrong when
you call it the obvious way:

| Trap | What happens | What this tool does |
|---|---|---|
| One page only | `?limit=100` returns the **first** 100 records; the registry has tens of thousands | follows `nextCursor` to the end, with a `--max-pages` safety stop |
| Full crawl every run | ~600 pages, ~2.5 minutes, every time | incremental mode reads only `updated_since`, with a 6-hour overlap so a slow publish cannot slip between runs |
| Truncated crawl reported as removals | servers you simply did not reach look "closed" | REMOVED is only computed on a **complete** crawl |
| `updatedAt` is not on the server | the timestamps live under `_meta["io.modelcontextprotocol.registry/official"]`, next to a status and `isLatest` flag | reads that block and includes it in the fingerprint |

The fingerprint is a hash of the fields a reader would notice — description, title,
website, repository, remote URLs, package identifiers, `updatedAt`, `status` — so an
edit that keeps the same version still shows up as `UPDATED`.

## Usage

```bash
python3 mcpwatch.py                          # incremental diff, saves the snapshot
python3 mcpwatch.py --full                   # whole registry, also detects REMOVED
python3 mcpwatch.py --json                   # machine-readable, for a bot or a sheet
python3 mcpwatch.py --dry-run                # report only, leave the snapshot alone
python3 mcpwatch.py --since 2026-12-10T00:00:00Z   # first run over a known window
python3 mcpwatch.py --state ./state.json     # keep the snapshot in your repo
python3 mcpwatch.py -v                       # page progress on stderr
```

The snapshot defaults to `$XDG_STATE_HOME/mcpwatch/state.json` (`~/.local/state/mcpwatch/state.json`).
It is a plain JSON file — copy it, commit it, throw it away and rebuild it.

### In GitHub Actions, once a day

```yaml
name: mcp-registry-diff
on:
  schedule: [{cron: "0 7 * * *"}]
  workflow_dispatch:
permissions:
  contents: write
jobs:
  diff:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v4
      - run: python3 mcpwatch.py --state state.json --json > changes.json || true
      - run: |
          if [ -s changes.json ]; then
            echo "### MCP registry changes" >> $GITHUB_STEP_SUMMARY
            python3 -c "import json;d=json.load(open('changes.json'));print(len(d['new']),'new,',len(d['updated']),'updated')" >> $GITHUB_STEP_SUMMARY
          fi
      - run: git add -A state.json && git commit -m "mcpwatch: $(date -u +%F)" && git push || true
```

`examples/mcpwatch.yml` is the same file, ready to copy.

## Use it as an MCP server

The same file is also a stdio MCP server, so an agent can ask *"what changed in the MCP
registry since yesterday?"* instead of you running the CLI and pasting the output:

```bash
python3 mcpwatch.py --mcp
```

One read-only tool, `registry_changes`:

| argument | meaning |
|---|---|
| `since` | ISO 8601 timestamp (default: 24 hours ago) |
| `full` | crawl the whole registry so REMOVED can be detected (slower) |
| `limit` | rows printed per section (default 25, max 200) |

Register it in Claude Desktop, Claude Code, or any MCP client:

```json
{
  "mcpServers": {
    "mcp-registry-watch": {
      "command": "python3",
      "args": ["/absolute/path/to/mcpwatch.py", "--mcp"]
    }
  }
}
```

Nothing but JSON-RPC goes to stdout, so the transport stays clean. Handshake checked
end to end (`initialize` → `tools/list` → `tools/call`): 3,190 NEW records over a
24-hour window, 32 pages, 8.2 s. The server reads the registry live; it keeps no
history and writes nothing to disk.

## On Glama

This server is listed in the [Glama MCP server directory](https://glama.ai/mcp/servers/kjr08242-ai/mcp-registry-watch-lite).

From that listing you can browse the server's tools and check its quality score, and test
the server online with [MCP Inspector](https://glama.ai/mcp/inspector) before installing
anything.

## What this lite version does not do

It prints a diff. It does not keep history, score a server, tell you whether a
server is *good*, notify you anywhere, or watch more than the MCP registry.
If you want those, use the hosted version instead of extending this file:

- **MCP Registry Change Monitor (Apify Actor)** — same idea, run on a schedule with
  per-run state, NEW / UPDATED / CLOSED with signals, JSON/CSV output, webhooks and an
  MCP endpoint: <https://apify.com/lumi-company/mcp-registry-change-monitor>
  · free plan covers 2,500 results a month.
- **Deep dive on the registry's shape** (14,017 changes in one week, the four failure
  modes, the output schema): <https://shipnotes-dev.hashnode.dev/the-mcp-registry-changed-14-017-times-in-a-week-a-stateful-diff-on-the-official-mcp-registry-api>
- **Hiring signals from company career sites** (Greenhouse, Lever, Ashby, Recruitee, NEW and
  CLOSED roles): <https://apify.com/lumi-company/ats-hiring-signals-monitor>

Two things that usually come next, if you are shipping the thing rather than watching it:

- **EnvGuard** — 45 checks that stop a `.env` leak before you commit it ($19, one-off):
  <https://9497976945977.gumroad.com/l/envguard>
- **LaunchLint** — 45 checks on a live URL before you announce it ($19):
  <https://9497976945977.gumroad.com/l/launchlint>
- Or both plus four more in the **ShipReady 6-in-1 bundle** ($49 instead of $124):
  <https://9497976945977.gumroad.com/l/shipready-bundle>

All of them run offline, take no account, and refund for 30 days. This file stays free.

## License

MIT. Do what you want with it.
