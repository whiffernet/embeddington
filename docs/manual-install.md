# Manual install (the long way)

> _"Hey, careful, man, there's a beverage here!"_

The [one-line installer](../README.md#takin-er-easy-install) does all of this for you and
checks each step as it goes. Prefer to run each step yourself instead of piping the
one-liner? Here's what it does, broken out.

## First, know where you're standing

Almost every confusing moment with this repo comes from running a command in the wrong
directory. There are only **two** that matter, and each owns a different job:

| Directory       | What lives there                 | What you run there               |
| --------------- | -------------------------------- | -------------------------------- |
| **repo root**   | `pyproject.toml`, `src/`, `mcp/` | `pip install -e .`, `pytest`     |
| **`consumer/`** | `docker-compose.yml`, `.env`     | every `docker compose …` command |

Two rules that follow from the table, and cover ~all of it:

- **`docker compose` only works inside `consumer/`.** That's where the compose file is. Run
  it from the root and it will tell you it can't find a configuration file.
- **`embeddington-consume` works from anywhere**, once installed. It's a real command on
  your `PATH`, and it keeps its bookkeeping in one per-user state directory
  (`~/.local/share/embeddington/`, or `$EMBEDDINGTON_HOME` if you set it) — not in whatever
  folder you happen to be standing in. You never need to `cd` into `consumer/` to use it.

Every code block below starts with a `# run from:` comment. When in doubt, that's the
answer. `~/embeddington` is used as the example clone location — substitute your own.

## The steps

**1. Clone.**

```bash
# run from: anywhere you keep code (e.g. ~)
git clone https://github.com/whiffernet/embeddington.git
cd embeddington          # <- you are now at the REPO ROOT
```

**2. Start the local stack** (Qdrant + ArangoDB + the embedder). This is the one step that
must happen inside `consumer/`, because that's where `docker-compose.yml` lives:

```bash
# run from: repo root
cd consumer

cp .env.example .env      # then open .env and set ARANGO_ROOT_PASSWORD to anything you like
                          # (it also says who can connect, and where Qdrant's key goes)
docker compose up -d      # <- must be run from consumer/

cd ..                     # <- back to the REPO ROOT for step 3
```

Check it came up before moving on:

```bash
# run from: consumer/
docker compose ps   # all services should read "running" — the embed service keeps building/downloading for a while after
```

The `embed` service builds on first run and downloads the `bge-m3` model (~2 GB) the first
time it starts — that one-time pull is what powers semantic search.

> _"Sometimes you eat the bar, and sometimes, well, the bar eats you."_ That first build
> also compiles a CPU embedder, which pulls ~150 MB of PyTorch and takes **10–20 minutes**
> — Qdrant and ArangoDB are quick pre-built pulls, but the embedder is built locally so it
> runs on both Intel and Apple Silicon. **If the build times out** on a slow connection,
> just re-run `docker compose up -d --build` — a failed layer isn't cached, so the
> retry picks up cleanly. The Dude doesn't sweat a dropped download.

**3. Install the consumer CLI.** This one needs the **repo root** (where `pyproject.toml`
lives) — the `cd ..` in step 2 already put you there:

```bash
# run from: repo root
python -m venv .venv && . .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -e .
```

Confirm it landed. From here on, `embeddington-consume` is a normal command on your `PATH`:

```bash
# run from: anywhere
embeddington-consume --help
```

> _"Obviously you're not a golfer."_ If that says `command not found`, you almost certainly
> ran `pip install -e .` from `consumer/` instead of the repo root, or you opened a new
> shell and forgot to re-activate the venv (`. .venv/bin/activate` from the repo root).

**4. Load the knowledge graph.** The updater reads the database password from
`ARANGO_ROOT_PASSWORD`, so load `consumer/.env` into the environment first:

```bash
# run from: repo root
set -a && . consumer/.env && set +a
embeddington-consume update
```

The first run restores the whole published graph and prints what it loaded;
[updates.md](updates.md#what-it-prints) shows that receipt and everything about later
runs. This loads the single-release feed, which stops updating on 2027-03-10. The one-line
installer adds per-release feeds instead; to move an install made this way, see
[moving off the single-release feed](updates.md#moving-off-the-single-release-feed).

**5. Give the MCP server its own environment.** The server runs from `.mcp-venv`, apart
from the installer's `.venv`:

```bash
# run from: repo root
.venv/bin/python -m venv .mcp-venv
.mcp-venv/bin/python -m pip install -r mcp/requirements.txt
```

Use the server's own `.mcp-venv`, not a bare `pip` and not `.venv`: the server is launched
with `.mcp-venv/bin/python`, and dependencies installed anywhere else are invisible to it.
Re-run the second line whenever `mcp/requirements.txt` changes.

**6. Connect Claude Code.** Inside the clone there's nothing to do: Claude Code finds the
shipped `.mcp.json`, which starts `mcp/run-server` (a small launcher that runs the server
with `.mcp-venv`, or the older `.venv` while its packages aren't in `.mcp-venv`). Approve
**embeddington** when Claude asks.

To have it in every directory, register it at user scope, exactly as the installer does:

```bash
# run from: repo root
claude mcp add embeddington-local --scope user -e EMBEDDINGTON_LIMITED_MODE=1 -- "$PWD/.mcp-venv/bin/python" "$PWD/mcp/server.py"
```

Absolute paths are not optional there — a relative command under user scope is never
started at all from another directory. If you keep your state somewhere other than
`~/.local/share/embeddington` (`EMBEDDINGTON_HOME` or `XDG_DATA_HOME`), add
`-e EMBEDDINGTON_HOME=<that dir>` before the `--`; the installer does this for you.

**7. Connect Claude Desktop, on a Mac.** Add one entry inside `mcpServers` in
`~/Library/Application Support/Claude/claude_desktop_config.json`, leaving everything
else in the file as it is. Use your own clone's absolute path:

```json
"embeddington-local": {
  "command": "/Users/you/embeddington/.mcp-venv/bin/python",
  "args": ["/Users/you/embeddington/mcp/server.py"],
  "env": { "EMBEDDINGTON_LIMITED_MODE": "1" }
}
```

If your state dir isn't the default, add `"EMBEDDINGTON_HOME": "<that dir>"` to `env`:
Claude Desktop started from the Dock doesn't see your shell's variables. Then quit Claude
Desktop (Cmd+Q) and open it again. (`embeddington-setup --desktop` does this for you, through
Claude Desktop's own install window first.)

**On a PC with WSL2,** Claude on Windows can't start a Linux path by itself: `wsl.exe` has to do it. In
Command Prompt, with your own system (`wsl --list` shows it), Linux user and folder:

```bat
claude mcp add embeddington-local --scope user -- wsl.exe -d Ubuntu -u you --cd / --exec /usr/bin/env EMBEDDINGTON_LIMITED_MODE=1 EMBEDDINGTON_STARTUP_DEADLINE=5 /home/you/embeddington/.mcp-venv/bin/python /home/you/embeddington/mcp/server.py
```

`EMBEDDINGTON_STARTUP_DEADLINE=5` makes the server greet Claude soon after a break, when WSL2
and the databases still have to start. Without it, a slow PC can miss the time Claude Code gives a
server.

For Claude Desktop on Windows, `"command"` is `"wsl.exe"`, and `"args"` has every word after it as a
text of its own. The file is `%APPDATA%\Claude\claude_desktop_config.json`. A state dir that isn't the
default goes in the same way, as `EMBEDDINGTON_HOME=<that dir>` after `/usr/bin/env`; an `env` block
doesn't reach Linux. ([The installer does all of this for you](claude.md#claude-on-windows).)

## What the long way leaves out

The installer also puts the `embeddington` command in `~/.local/bin`, offers the nightly
update, and records where it installed, so re-running the one-liner finds it. These steps
do none of that. Both the command and the nightly job need the installer's own packages, so
first run `pip install -e '.[setup]'` with the venv from step 3 active. On Linux,
[the daily job](updates.md#the-daily-job) has the crontab line to write by hand. On a Mac or
WSL2, run `embeddington settings set updates.enabled on` with the venv from step 3 active.
