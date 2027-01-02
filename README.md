<p align="center">
  <img src="assets/dude-hero-02.png" width="760" alt="A relaxed fellow in a Pendleton cardigan doing a white-Russian spit-take at a glowing tablet full of knowledge-graph data.">
</p>

# embeddington

> _"Sometimes there's a graph — I won't say a hero, 'cause what's a hero? — but sometimes there's a graph that's just right for its time and place. It fits right in there. And that's embeddington, on your own machine."_

A shared **ServiceNow technology knowledge graph** that installs on your machine and keeps
itself current. The data abides.

Everything here is derived from one source of truth:
**[github.com/ServiceNow/ServiceNowDocs](https://github.com/ServiceNow/ServiceNowDocs)** —
ServiceNow's own platform documentation, published by ServiceNow under the Apache License
2.0. embeddington doesn't replace those docs and doesn't know anything they don't say. It
reads them, extracts the entities and relationships buried in the prose, and hands you the
result as something you can query and traverse.

It comes in two parts that stay in sync:

- **Qdrant** — a vector collection (`technology`) for semantic search over the docs.
- **ArangoDB** — an entity/relationship graph (`entities_v3` / `relationships_v3`) for
  structured traversal: what depends on what, what a feature extends, the whole tied-together rug of it.

You get the data, not a service. embeddington ships each ServiceNow release (Zurich,
Australia, Brazil) as its own **baseline** plus small daily **diffs** on GitHub Releases, and
one install holds whichever releases you pick. Your copy restores each release once, then
pulls only what changed — idempotent, and resumable at _diff_ granularity
([how](docs/updates.md#how-updating-works)). Real easy. Just takin' it easy for all us data sinners.

A bundled MCP server (`mcp/`) lets Claude query the graph directly — vector search and
graph traversal, reasoned over by Claude, with no dependency on any outside model or API.
Loaded in Claude, it shows up as **embeddington**.

Type `embeddington` and the Dude's own lane opens in your terminal: what's running, what the
graph holds, what's waiting for your OK, all of it a tab and a key away ([the app](docs/app.md)).

![The embeddington app's Home, whole: notices, the four action buttons, the local stack with its memory meters, the knowledge graph's counts, Claude, updates, run history and graph growth, in a terminal](docs/images/app-home.svg)

---

## Why the juice is worth the squeeze (graph vs. search vs. the docs)

> _"You're not wrong, Walter. You're just unindexed."_ — being right about where the
> answer lives isn't the same as getting it out.

The ServiceNow docs are authoritative and public. So why build anything at all?

Because there are three ways to ask a question and they fail differently. The docs are the
truth, one page at a time — brutal when the answer isn't written on any single page, and
across ~48,000 markdown files most interesting answers aren't. Vector search finds passages
that _resemble_ your question, which is the wrong tool when **no passage contains the
answer** — when it only exists in the relationships _between_ passages. A graph does that
joining ahead of time: extraction reads every page once and writes the relationships down as
typed edges, so a multi-hop question is a traversal instead of an afternoon.

| Your question                                          | The docs                       | Vector search                      | The graph                |
| ------------------------------------------------------ | ------------------------------ | ---------------------------------- | ------------------------ |
| "What is a MID Server?"                                | ✅ if you find the page        | ✅ nails it                        | ✅ but overkill          |
| "Which components depend on the MID Server?"           | ⚠️ scattered across many pages | ⚠️ returns pages that _mention_ it | ✅ one hop, exhaustive   |
| "If we deprecate X, what breaks two steps downstream?" | ❌ you are the join engine     | ❌ no single passage says this     | ✅ two hops              |
| "Summarize how this feature actually behaves"          | ✅ the prose is the point      | ✅ retrieves the prose             | ⚠️ edges lose the nuance |

**So use both — that's the point.** embeddington ships the vectors _and_ the graph, and the
MCP server puts both in front of Claude at once. Claude traverses the graph to find _which_
things are connected, then pulls the actual passages to explain _how_. Structure from the
edges, nuance from the prose. Neither alone gets you there.

The honest caveat: extraction is derived data, and derived data is lossy. An edge is a
compression of a sentence, and compression throws things away. That's exactly why every
triple keeps its `source_document` and `source_quote` — when the graph says two things are
related, you can go read the sentence that said so and judge for yourself. The graph tells
you where to look. The docs are still the truth.

---

## By the numbers

> _"There's a lot of strands to keep in old Duder's head."_

Each release as its own feed publishes it, counted on real data. A test keeps this table
equal to [docs/release-counts.json](docs/release-counts.json); both move with the feeds.

| Metric                                      | Zurich     | Australia   | Brazil      |
| ------------------------------------------- | ---------- | ----------- | ----------- |
| Vectors (Qdrant chunks, `bge-m3`, 1024-dim) | **77,163** | **73,460**  | **77,488**  |
| Entities (graph nodes)                      | **50,621** | **335,207** | **343,609** |
| Relationships / triples (graph edges)       | **80,426** | **638,042** | **628,742** |
| Entity types                                | 13         | 14          | 14          |
| Relationship predicates                     | 14         | 14          | 14          |
| Avg. relationships per entity               | ~1.6       | ~1.9        | ~1.8        |

Each edge is one subject–predicate–object triple, so "relationships" and "triples" are the
same count. Distance metric is cosine; chunking is ~1500 tokens / 200 overlap. Releases
share much of their graph: an entity or edge two releases both hold is stored once, tagged
with both, so all three together come to about 512,000 entities and 1.17 million edges, not
the columns' sum. Vectors aren't shared; each release brings its own.

> _"I'm the Dude. So that's what you call me."_ — one document, one id, every time.

Within a release, every chunk is **one current version of one document** — no superseded
copies, so a search of one release never hands you back two versions of the same page. When
a document changes, an update replaces its chunks instead of piling new ones up beside them.
One rug, not a stack of them.

---

## Before you roll (prerequisites)

> _"This is not Docs. This is embeddington. There are rules."_

- **Python** — not on your list. If the machine has no Python 3.12, the launcher fetches one
  through [uv](https://docs.astral.sh/uv/), into uv's own folder and touching no shell profile.
- **A container runtime** with Compose (`docker compose`) — runs the local Qdrant + ArangoDB +
  embedder. You don't have to install one yourself first: if there's none, the one-liner detects
  that and offers to set one up for you (OrbStack/Colima on macOS, apt/dnf on Linux), all consent-gated.

No account, no token, no access request — the download is a plain HTTPS GET.

Linux, macOS (Intel **and** Apple Silicon), and Windows via WSL2, where
[Claude on the Windows side](docs/claude.md#claude-on-windows) gets it too. It all runs in containers
that answer only your own computer ([a private residence, man](docs/configuration.md#who-can-connect)).
Room for it: about 11 GB of disk with all three releases (on a Mac, start with 35 GB free) and 6–8 GB of RAM ([itemized](docs/configuration.md#how-much-room-youll-need-storage)).

---

## Takin' 'er easy (install)

> _"The Dude abides."_

One command, pasted into a terminal:

```bash
curl -fsSL https://raw.githubusercontent.com/whiffernet/embeddington/main/install.sh | bash
```

Or let Claude roll for you ([how](docs/claude.md#asking-claude-to-install-or-upgrade)): tell Claude Code to install
embeddington and follow `https://raw.githubusercontent.com/whiffernet/embeddington/main/docs/agents.md`

The command asks a few yes-or-no questions on the way, and the suggested answer is the right one
for most people. Here's a first install on a Mac that already has a container runtime, Claude Code
and Claude Desktop:

**1. It checks your machine:** Python, free disk, the four ports the stack needs, and a container
runtime. No runtime? It offers to set one up for you (OrbStack or Colima on a Mac), and asks first.

![The installer's checklist: Python, disk space, four free ports, Docker and memory, each with a green tick](docs/images/install-1-check.svg)

**2. It starts the local databases, asks which releases you want, and loads them.** Enter
takes all three. The first run builds the embedder and downloads about 1.7 GB of release
data (plus the embedding model), so give it half an hour or so.

![The local stack starts (Docker's own output left out), the installer lists Brazil, Australia and Zurich with their sizes, takes all three, and adds each in turn: 228,111 vectors and 512,463 entities](docs/images/install-2-graph.svg)

**3. It connects Claude.** Claude Code gets the graph in every folder. On a Mac with Claude
Desktop, it opens Claude Desktop's own install window: click **Install** there.

![The installer checks the search server, registers it with Claude Code, then waits while Claude Desktop connects](docs/images/install-3-claude.svg)

**4. It offers daily auto-updates, then prints a receipt** of what you have and what to type next.

![The receipt: install and data folders, the three releases added, Claude and Claude Desktop connected, auto-updates on, and the commands to use next](docs/images/install-4-receipt.svg)

**5. Later, from any folder, `embeddington status`** shows what's running, how fresh the
graph is, which releases you hold, and whether Claude can reach it.

![embeddington status: the stack running, the graph populated, updates fresh, Claude Code registered, Claude Desktop connected, and the three releases held](docs/images/install-5-status.svg)

That's it: open Claude and ask ([how](#in-the-parlance-of-our-times-query-with-claude)).

**Something wrong?** `embeddington check` names what's broken;
[docs/troubleshooting.md](docs/troubleshooting.md) has the long version of each one.
`embeddington bundle` writes one file, secrets masked, to paste into your Claude
([check it before you share it](docs/commands.md#the-verbs)).

- Re-running the one command later is safe: it finds your install and offers **Update / Repair /
  Uninstall**. [Moved the folder?](docs/updates.md#moving-the-install-folder) It asks where to.
- **macOS:** if you point it at `~/Documents`, `~/Desktop`, `~/Downloads`, or iCloud Drive,
  it says so and offers `~/embeddington` instead ([why](docs/updates.md#auto-updates-on-your-platform)).
- Unattended (CI, scripts)? End the one-liner in `bash -s -- --yes`, or `bash -s -- --plan --json` to
  look first ([the flags](docs/commands.md#the-launcher-flags), [the variables](docs/configuration.md#flags)).
  It never installs a container runtime (it can't consent) and never deletes data.
- Prefer to read before you pipe? [`install.sh`](install.sh) is under a thousand boring lines
  of shell. Rather do every step by hand? [docs/manual-install.md](docs/manual-install.md).

---

## The embeddington command

Once installed, `embeddington` works from any directory, and on its own it opens
[the app](docs/app.md). (`--plain`, or a terminal that can't draw it, gets the plain text
wizard.) Every screen has a command that does the same job: `status`, `update`, `releases`,
`bundle` and the rest are in [docs/commands.md](docs/commands.md). A change Claude proposes
waits in `pending` until you `approve` it, in the app or your own terminal
([the three levels of change](docs/commands.md#the-change-levels)).

---

## In the parlance of our times (query with Claude)

> _"You're entering a world of context."_

**The installer already wired it, so open Claude and ask.** `mcp/` is a stdio MCP server
exposing vector search and graph traversal over your local stores; during install the wizard
connected it and started it once to prove it answers, rather than assuming it does.

- **Claude Code:** start a new `claude` session in any directory and type `/mcp`: the server
  is there as **`embeddington-local`** (never under `/plugin`; it isn't one). Inside the
  clone, the shipped `.mcp.json` adds **`embeddington`** too; approve it when Claude asks.
  [Don't see it?](docs/troubleshooting.md#i-installed-it-but-i-dont-see-embeddington-in-claude)
- **Claude Desktop:** the installer offers to add embeddington to it, on a Mac and, from WSL2, on
  Windows, during install or Repair. On a Mac an interactive update offers it once too.
  [How, and what to do if extensions are blocked](docs/claude.md#claude-desktop).

With the embeddington MCP loaded, ask Claude the kind of deep, multi-hop ServiceNow
architecture questions that need the graph **and** the docs together. Talk to it like you'd
talk to a colleague who's read everything: describe the mess you're actually in, then say
what you want back — a recommendation, the trade-offs, a decision framework, whatever helps.

**Which release does it search?** A question that names none searches one release, not all
of them: the newest you hold, unless you picked another with `embeddington releases default`.
Name a release, or ask across all of them, and Claude scopes the search to match; the answer
says which release it searched ([more](docs/claude.md#releases)).

From inside the clone you can put **`/embeddington-ask`** in front of any of these and get the
same answer with the grounding contract applied: if the graph doesn't actually hold what you
asked about, it says so instead of filling the gap from memory. See
[Slash commands](docs/claude.md#slash-commands) for the other nine.

One to steal from (there's [another in docs/claude.md](docs/claude.md#more-example-prompts)):

**Multi-instance platform & domain strategy at scale**

> I'm advising a global enterprise — 12 business units, 200k+ employees — and we have to
> settle the platform topology first. Single instance with domain separation? Separate
> production instances? Hub-and-spoke? Each BU needs isolation but they share a CMDB, and
> stick to GA features. Lay out the trade-offs rather than handing me a verdict, then close
> with the three architectural risks you'd lose sleep over.

---

## Roll it forward (staying current)

> _"New information has come to light, man."_

Day to day, it's `embeddington update`, `u` in the app, or a word to Claude: the same **Update**.
Has new information come to light? `embeddington news` says what an update would bring you.

The installer also offers to run that **Update** for you every day at 06:00. Each release you hold
updates from its own feed, and the newest one follows the current release: when ServiceNow ships
the next one, the update adds it, then asks before it drops the old one. A release you `pin` stays
put, and any other new release waits for your yes. [docs/updates.md](docs/updates.md) has the rest:
the daily job, the platform notes, what each run prints, and what happens to code you edited.

**Installed before releases came along?** The Dude abides; the single-release feed doesn't:
it stops updating on **2027-03-10**. `embeddington releases migrate` moves you to per-release
feeds: it shows what it will do, backs up your stores first, and `--undo` puts the old install
back for 14 days afterwards ([the details](docs/updates.md#moving-off-the-single-release-feed)).

---

## Leaving town (uninstall)

> _"Sometimes there's a man... sometimes, there's a man."_

`embeddington uninstall`, **Uninstall…** on the app's Paths tab, or the one-liner's **Uninstall**.
It shows everything embeddington owns (containers, volumes, state dir, nightly job, the Claude MCP
registration, the clone) and asks about each item separately; every default is **No**. It looks
_inside_ the stores first: collections or databases you created are named, and volume deletion isn't
offered until you acknowledge. The knowledge-graph volumes require typing `delete`; a plain `y`
won't do it. Shared infrastructure (Docker, OrbStack, Colima, Homebrew) is never removed; the
receipt lists the manual commands if you want them gone too.

---

## Where's the rest of it, man (everything else)

> _"Where's the money, Lebowski?"_ — in `docs/`, mostly.

- [docs/app.md](docs/app.md): the app: its screens, keys, themes and the command behind each.
- [docs/commands.md](docs/commands.md): every `embeddington` verb, flag, exit code and `--json`
  document, the launcher's flags, `embeddington-setup`'s, and how the command reaches your `PATH`.
- [docs/updates.md](docs/updates.md): staying current, the daily job, and how updating works.
- [docs/claude.md](docs/claude.md): Claude Code and Claude Desktop in depth, the tools, the
  slash commands, asking Claude to install, and more example prompts.
- [docs/configuration.md](docs/configuration.md): flags, who can connect, pointing it at other
  services, the ArangoDB settings, and storage.
- [docs/troubleshooting.md](docs/troubleshooting.md): the run log, and the full entry for
  every `[EMB-nn]` code, plus the ones without a code, like embeddington not showing up in Claude.
- [docs/manual-install.md](docs/manual-install.md): every install step, by hand.
- [docs/licenses.md](docs/licenses.md): the license, where the data comes from, and the
  third-party components (ArangoDB's terms are worth a read).
- [CONTRIBUTING.md](CONTRIBUTING.md): running the tests.
- [CHANGELOG.md](CHANGELOG.md): what changed, release by release.

This project is not affiliated with, endorsed by, or supported by ServiceNow.

---

<p align="center"><em>The graph abides.</em></p>
