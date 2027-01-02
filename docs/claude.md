# Using it with Claude

> _"Let's go bowling."_

Claude Code and Claude Desktop in depth, the tools, the slash commands, and more example
prompts. The short version is in the
[README](../README.md#in-the-parlance-of-our-times-query-with-claude).

## Asking Claude to install or upgrade

Claude Code can do the whole install for you. Open it in any folder and say:

> Install embeddington on this computer. Follow
> https://raw.githubusercontent.com/whiffernet/embeddington/main/docs/agents.md

To upgrade, say "Upgrade embeddington" with the same address. In a clone of the repo you don't
need the address: `/embeddington-install` and `/embeddington-update` do the same. What to expect:

1. **It looks first.** It makes a plan, which changes nothing, and tells you what it found.
2. **It asks you.** Which container runtime to use, which releases to hold (with what each one
   downloads and takes on disk), whether to connect Claude Code, and whether to update every
   night. The recommended answer comes first, with the reason. If your container runtime is
   closed, it asks you to start it.
3. **It starts the install and leaves it running.** It goes on when Claude is done talking or you
   close the terminal. A first install takes half an hour or so; Claude looks now and then and
   tells you how it is going. So does `embeddington status`, once the install has set up the
   command.
4. **It checks the result,** and says where to find embeddington in Claude.

**What stays yours to approve:** installing a container runtime, trusting your company's
certificate, turning on nightly updates, a line in your shell profile, and changes to Claude
Desktop's config. Claude can only put those in Pending. Look at them in the app, under Pending, or
run the command it gives you, in your own terminal; you see what will change before you say yes,
and afterwards what is left to do, such as opening OrbStack once.
([It's a guardrail, not a security boundary](commands.md#the-change-levels).)

What Claude is told to do, and never to do, is one short page: [agents.md](agents.md).

## How it's wired

In a new Claude Code session, `/mcp` lists the server as `embeddington-local`, and its tools
are named `mcp__embeddington-local__…`. It isn't a plugin, so `/plugin` never lists it.
`embeddington status` shows which settings file Claude Code has it in (and whether it
connects, when Claude Code will say), Claude Desktop as connected or not wired, and when a
client last connected. A connection to another embeddington on the same computer doesn't count.
An older one, or a server still running from before an update, doesn't say which it is: status then
says that it can't tell to which embeddington Claude Desktop connected.
`embeddington-setup --uninstall` removes the registration along with everything else.

The in-clone `.mcp.json` starts `mcp/run-server`, a small launcher that runs the server with
the clone's `.mcp-venv` (or the older `.venv` while the server's packages aren't in
`.mcp-venv`). The registration and Claude Desktop's entry name `.mcp-venv/bin/python` by absolute path. The
password needs no wiring at all: the server reads `ARANGO_ROOT_PASSWORD` straight from
`consumer/.env`, so the credential stays in the one 0600 file that already held it rather
than being copied into a second one. Nothing depends on the environment you launch from —
no exported password, no activated venv.

The server runs from its own environment, `.mcp-venv`, which the installer builds and
re-syncs whenever an update changes `mcp/requirements.txt`. If the server won't start,
`embeddington check` names the reason, and **EMB-52** in
[troubleshooting.md](troubleshooting.md#emb-52) walks through it.

Said no to Claude during install? Re-run the one-liner and choose **Repair** to be asked
again. Rather wire it by hand? [manual-install.md](manual-install.md) has the exact
commands, the same ones the installer runs.

Don't see embeddington in Claude at all?
[troubleshooting.md](troubleshooting.md#i-installed-it-but-i-dont-see-embeddington-in-claude)
goes through where to look, for Claude Code and for Claude Desktop.

## Claude Desktop

This is how it goes on a Mac. For a PC, see [Claude on Windows](#claude-on-windows).

When the installer adds embeddington to Claude Desktop, it opens Desktop's own install
window for a small extension; if that can't work, it shows the exact change to
`claude_desktop_config.json`, saves a backup, and adds one `embeddington-local` entry (it
asks first: "Add embeddington to Claude Desktop's config? (backup first)"). If your
organization blocks extensions (Install is greyed out), press Enter in the installer and
answer no: it uses the config file. Said no, or installed Desktop later? Run
`embeddington-setup --desktop`. `embeddington status` suggests it while Desktop isn't
wired. An `embeddington-local` entry that runs another folder, such as a second embeddington or
the place this one was moved from, counts as not wired; the same command shows the change and
points it here. If your state dir isn't the default, the entry carries `EMBEDDINGTON_HOME`,
because Desktop started from the Dock doesn't see your shell's variables.

On a Mac, uninstall doesn't change Claude Desktop's settings. When Claude Desktop still has
this embeddington, or one whose folder is gone (as after a move), it prints the steps to remove
it there (Settings > Extensions, and the `embeddington-local` entry in its config file if there
is one).

## Claude on Windows

embeddington itself runs in WSL2, and you start the installer there. It also looks for Claude Code
and Claude Desktop on the Windows side, and asks about each one it finds:

- **Claude Code** gets the entry right after your yes.
- **Claude Desktop** has no install window for this. You see the change to
  `claude_desktop_config.json` first, and your yes makes it, with a backup beside the file. Quit
  Claude Desktop completely before that, also its icon next to the clock, and open it again after.

Said no, or installed one of them later? In your Linux terminal, `embeddington-setup --repair` asks
about both again, and `embeddington-setup --desktop` only about Claude Desktop, as does **Review
connecting Claude Desktop** on the app's Claude tab. An update doesn't offer it. With `--yes`
nothing is connected in Windows: the installer only says how to connect them.

The entry is named `embeddington-local` here too. It starts the server with `wsl.exe`, and names
your Linux system and your Linux user, so it goes on working when you make another system the
default. An entry of another embeddington or another program stays, unless you choose to replace
it. An update, or **Repair** in the app, repairs this install's entry in Claude Code when it is out
of date. For Claude Desktop you only get the command, because that file changes only with your yes.

After a break, the first question takes longer, or Claude says that the stack isn't answering yet:
Windows has stopped WSL2 meanwhile, and it has to start again. Ask again after about half a minute
(on a test machine the answer was there after about 37 seconds, yours may take longer). If it still
says so after a few minutes, run `embeddington status` in your Linux terminal. Docker Desktop or
Rancher Desktop has to be open, if you use one.
[Why, and how to keep it running](configuration.md#wsl2-stops-when-nothing-uses-it).

**Tried** on a test machine with Windows, with Docker Engine inside Linux: install, update, move and
uninstall with both entries. Claude Code connected, also after WSL2 had stopped, and a test program
that starts the server with the same entry got real answers.

**Not tried yet:**

- A person's own PC.
- A question in Claude Desktop on Windows. Its entry is written and checked, but nobody has seen
  Claude Desktop use it yet.
- The Claude Desktop from the Microsoft Store.
- A Claude Desktop that stays open while its settings file changes.
- Claude on Windows with Docker Desktop or Rancher Desktop.
- A second Linux user with an embeddington of their own.

## The tools

Both query styles work out of the box: graph traversal (`kg_find_entities`, `kg_neighbors`,
`kg_path`, `kg_schema`, `kg_get_entity`) runs against your local ArangoDB, and
`vector_search` / `enrich` use the local `embed` service — the same `bge-m3` model the
collection was built with, so a query lands in the exact vector space of the data. No
outside embedding API. The server's default `EMBED_URL` already points at it.

**Start with `enrich`** — it's the fullest, most robust tool in the box. One call runs
vector search **and** graph traversal (entity match + neighbors) in parallel and hands Claude
both, so it has the documents _and_ the connected structure to reason over. The other `kg_*`
tools are there for when you want to drill into one specific entity or trace a single path.

Vector retrieval is hybrid: a dense (cosine) lane is fused with a lexical lane for
identifier-style tokens (`cmdb_rel_ci`, `com.snc.discovery`), so table/field/plugin names
hit their exact chunks instead of getting buried in prose matches. Weak dense matches are
dropped rather than padded in, so `vector_search` and `enrich` can honestly return fewer
results than you asked for when nothing clears the relevance floor — see `mcp/README.md`
and `mcp/RESPONSE_SHAPES.md` for the details.

`enrich` also tells you when it didn't actually find what you asked about: a `grounding`
signal on the response distinguishes a solid answer from one that's thin or empty, so
Claude can say what wasn't found instead of guessing — see `mcp/RESPONSE_SHAPES.md`.

### Releases

An install holds one or more ServiceNow releases (Zurich, Australia, Brazil). `enrich`,
`vector_search`, `kg_find_entities`, `kg_neighbors` and `kg_path` take an optional
`release`, and Claude fills it in from your question:

- **No release named** (an unfiltered search) searches one release, the install's default,
  not all of them. The default is the current release (Brazil today); if you don't hold
  that one, it's the next release on the list that you do hold.
  `embeddington releases default NAME` picks another, and `embeddington releases default
  current` goes back. Each response's `release_applied` names the release it searched, and
  when the install doesn't hold the newest release, its `warnings` say so: "This install
  doesn't hold brazil, the newest release; searched australia."
- **A release named** (`release="zurich"`) searches only that one. A release you don't
  hold returns no results, with a warning listing the releases that are there.
- **`release="all"`** searches everything in your stores at once.

A release whose add stopped part way is never searched by name: naming it matches nothing,
as for a release you don't hold, until `embeddington releases add NAME` finishes it.
`release="all"` still reaches whatever part of it is in the stores.

`embeddington_status` reports the same: `releases` gives `present` (the releases in your
stores, less any half-added one), `default`, `newest`, `available` (the ones on offer you
don't hold) and `partial` (the half-added ones). On a single-release install the installer
manages, `legacy_feed_retires_on` gives the day its feed stops updating, and every tool
response carries this warning
([moving off the single-release feed](updates.md#moving-off-the-single-release-feed)):

> This install follows the single-release feed, which stops updating on 2027-03-10. Run
> `embeddington releases migrate` to move to per-release feeds.

From that day on it says "stopped" in place of "stops". The update receipt says the same.

None of this needs a restart. The tools read the release files in your
[state directory](configuration.md#the-state-directory) on every call, so a new default
counts on the next search, and a release you add can be searched by name within a minute
(the list of releases in the stores is kept for up to 60 seconds). On a single-release
install, graph searches also take in the older shared graph data tagged Zurich. Once an
install holds releases, the installer sets `EMBEDDINGTON_LEGACY_RELEASES=` (empty) in
`mcp/.env` and Zurich is a release of its own; the tools pick that change up on their next
call too.

## Slash commands

Launch Claude Code from the clone and ten commands come with it. Seven are thin wrappers over
the MCP tools that carry the caveats you would otherwise have to remember; three look after the
install:

| Command                          | What it does                                                                                                  |
| -------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| `/embeddington-ask <question>`   | The main path. Answers from the graph and refuses to fill gaps from memory when the retrieval came back thin. |
| `/embeddington-search <terms>`   | Raw semantic hits with scores — the evidence, not a synthesis.                                                |
| `/embeddington-find <name>`      | What something is actually called in here, with the ids the other commands need.                              |
| `/embeddington-entity <name>`    | Resolves a name to an entity and shows what it connects to.                                                   |
| `/embeddington-neighbors <name>` | Deeper exploration, with depth and predicate filters chosen deliberately.                                     |
| `/embeddington-path <a> <b>`     | How two things connect, with the hub caveat applied (see below).                                              |
| `/embeddington-schema`           | The entity types and predicate vocabulary — what you can actually ask for.                                    |
| `/embeddington-doctor`           | Runs the health check and translates the rows.                                                                |
| `/embeddington-update`           | Starts the update in the background, follows it and reads the receipt back.                                   |
| `/embeddington-install`          | Installs from this clone: asks you the questions, starts the install and follows it.                          |

Three of these encode things that are easy to get wrong. `/embeddington-ask` carries
`enrich`'s do-not-fabricate contract: when the `grounding` signal says the retrieval was
weak or empty, it tells you what was _not_ found instead of answering from prior knowledge.
`/embeddington-path` applies the measured hub caveat — most paths between arbitrary
entities in this graph route through a handful of very popular nodes, and such a path means
"both of these touch something popular", not "these two are related". And
`/embeddington-neighbors` insists on `/embeddington-schema` before filtering by predicate,
because predicates are a controlled vocabulary and a guessed one returns nothing while
looking exactly like an empty neighbourhood.

Unlike the MCP server, these are **project-scoped only**: they live in the clone's
`.claude/commands/` and are available when the clone is your project directory. Copy them
into `~/.claude/commands/` if you want them everywhere.

## More example prompts

> _"This is a very complicated case. A lotta ins, a lotta outs, a lotta what-have-yous."_

The README has one. Here's another to steal from, with **`/embeddington-ask`** in front:

**CI identification & deduplication strategy**

> /embeddington-ask We're loading CMDB from three places — Discovery, a Service Graph
> Connector, and a legacy import — and we're drowning in duplicate CIs. When should we trust
> Discovery's identification rules versus the identifiers a connector hands us versus our own
> IRE rules, and how is datasource precedence supposed to resolve it when two sources claim
> the same attribute? Where does the line fall between dependent and independent CI
> identification?
>
> Reason it through rather than jumping to an answer, then land on a default
> authoritative-source model and name the exceptions. Point at the docs behind the big calls.
