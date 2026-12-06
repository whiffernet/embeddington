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
result as something you can query and traverse. Every triple in the graph carries the
`source_document` it came from and the `source_quote` that produced it, so any claim walks
back to a real sentence in a real ServiceNow page.

It comes in two parts that stay in sync:

- **Qdrant** — a vector collection (`technology`) for semantic search over the docs.
- **ArangoDB** — an entity/relationship graph (`entities_v3` / `relationships_v3`) for
  structured traversal: what depends on what, what a feature extends, the whole tied-together rug of it.

You get the data, not a service. embeddington ships the graph as a **baseline** plus small
daily **diffs** on GitHub Releases. Your copy restores the baseline once, then pulls only
what changed — idempotent, and resumable at _diff_ granularity
([how](docs/updates.md#how-updating-works)). Real easy. Just takin' it easy for all us data sinners.

A bundled MCP server (`mcp/`) lets Claude query the graph directly — vector search and
graph traversal, reasoned over by Claude, with no dependency on any outside model or API.
Loaded in Claude, it shows up as **embeddington**.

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

These are the counts of the current published baseline, **`baseline-2026-12`** (the
ServiceNow **Brazil** documentation) — and, with no diffs published on top of it yet,
exactly what a fresh install restores today. They move
when the next baseline or diff batch is published.

| Metric                                      | Count       |
| ------------------------------------------- | ----------- |
| Vectors (Qdrant chunks, `bge-m3`, 1024-dim) | **77,488**  |
| Entities (graph nodes)                      | **393,448** |
| Relationships / triples (graph edges)       | **700,408** |
| Entity types                                | 14          |
| Relationship predicates                     | 14          |
| Avg. relationships per entity               | ~1.8        |

Each edge is one subject–predicate–object triple, so "relationships" and "triples" are the
same count. Distance metric is cosine; chunking is ~1500 tokens / 200 overlap.

> _"I'm the Dude. So that's what you call me."_ — one document, one id, every time.

Every chunk is **one current version of one document** — no superseded copies, so a search
never hands you back two versions of the same page. Chunk ids are derived from the document
path, so when a document changes, its new chunks take the old ones' place instead
of piling up beside them. One rug, not a stack of them.

---

## Before you roll (prerequisites)

> _"This is not Docs. This is embeddington. There are rules."_

- **Python** — not on your list. If the machine has no Python 3.12, the launcher fetches one
  through [uv](https://docs.astral.sh/uv/), into uv's own folder and touching no shell profile.
- **Docker** (with the Compose plugin) — runs the local Qdrant + ArangoDB + embedder. You
  don't have to install it yourself first: if it's absent, the one-liner installer detects
  that and offers to set it up for you (OrbStack/Colima on macOS, apt/dnf on Linux), all
  consent-gated. So you can start from the one command either way.

No account, no token, no access request — the download is a plain HTTPS GET.

Cross-platform: Linux, macOS (Intel **and** Apple Silicon), and Windows via WSL2 — the
stores and the embedder all run in Docker.

Room for it: about 8.5 GB of disk and 6–8 GB of RAM, itemized in
[docs/configuration.md](docs/configuration.md#how-much-room-youll-need-storage).

---

## Takin' 'er easy (install)

> _"The Dude abides."_

One command, pasted into a terminal:

```bash
curl -fsSL https://raw.githubusercontent.com/whiffernet/embeddington/main/install.sh | bash
```

It asks a few yes-or-no questions on the way, and the suggested answer is the right one for
most people. Here's a first install on a Mac that already has Docker, Claude Code and Claude
Desktop:

**1. It checks your machine:** Python, free disk, the four ports the stack needs, and
Docker. No Docker? It offers to set one up for you (OrbStack or Colima on a Mac), and asks first.

![The installer's checklist: Python, disk space, four free ports and Docker, each with a green tick](docs/images/install-1-check.svg)

**2. It starts the local databases and loads the knowledge graph.** The first run builds
the embedder and downloads the graph, so give it 10–20 minutes.

![The local stack starts (Docker's own output left out), then the graph loads: 77,488 vectors and 393,448 entities](docs/images/install-2-graph.svg)

**3. It connects Claude.** Claude Code gets the graph in every folder. On a Mac with Claude
Desktop, it opens Claude Desktop's own install window: click **Install** there.

![The installer checks the search server, registers it with Claude Code, then waits while Claude Desktop connects](docs/images/install-3-claude.svg)

**4. It offers daily auto-updates, then prints a receipt** of what you have and what to type next.

![The receipt: install and data folders, version, Claude and Claude Desktop connected, auto-updates on, and the commands to use next](docs/images/install-4-receipt.svg)

**5. Later, from any folder, `embeddington status`** shows what's running, how fresh the
graph is, and whether Claude can reach it.

![embeddington status: the stack running, the graph populated, updates fresh, Claude Code registered and Claude Desktop connected](docs/images/install-5-status.svg)

That's it: open Claude and ask ([how](#in-the-parlance-of-our-times-query-with-claude)).

**Something wrong?** Run `embeddington check`. It names what's broken, and
[docs/troubleshooting.md](docs/troubleshooting.md) has the long version of each one.

- Re-running the one command later is safe, from anywhere: the installer remembers where it
  put things and offers **Update / Repair / Uninstall** on a machine that already has it.
- **macOS:** if you point it at `~/Documents`, `~/Desktop`, `~/Downloads`, or iCloud Drive,
  it says so and offers `~/embeddington` instead ([why](docs/updates.md#auto-updates-on-your-platform)).
- Unattended (CI, scripts, Claude): `EMBEDDINGTON_YES=1` or `--yes`, install dir via
  `EMBEDDINGTON_INSTALL_DIR`. Unattended mode never installs Docker (it can't consent)
  and never deletes data. To look first: `--plan --json` ([the flags](docs/commands.md#the-launcher-flags)).
- Prefer to read before you pipe? [`install.sh`](install.sh) is about seven hundred boring lines
  of shell; the interesting parts run from the versioned clone after it.
- Rather do every step by hand? [docs/manual-install.md](docs/manual-install.md) breaks it out.

---

## The embeddington command

Once installed, `embeddington` works from any directory. On its own it opens the wizard in a
terminal and prints `status` anywhere else.

| Verb                                                      | What it does                                                   |
| --------------------------------------------------------- | -------------------------------------------------------------- |
| `embeddington status`                                     | What's running, how fresh the data is, whether Claude can reach it |
| `embeddington check`                                      | The health check; changes nothing, exits 0 when healthy        |
| `embeddington update` / `embeddington start`              | Get the latest code and data / bring the local stack up        |
| `embeddington stop`                                       | Stop the containers; your data stays                           |
| `embeddington install --plan`                             | Show what an install would do, then install with `--answers`   |
| `embeddington settings`                                   | Show your settings, or change one                              |
| `embeddington pending` / `approve` / `reject`             | The changes waiting for your OK                                |
| `embeddington propose`                                    | Put a change in Pending (what Claude does)                     |
| `embeddington errors` / `logs` / `bundle`                 | Recent errors, container logs, and the file to hand your Claude |
| `embeddington uninstall`                                  | Remove it, asking before anything is deleted                   |

Flags, exit codes and the `--json` documents are in [docs/commands.md](docs/commands.md).
So are [the three levels of change](docs/commands.md#the-change-levels), and what waits for you.

**Give your Claude the bundle.** When something breaks, `embeddington bundle` writes one
file (and copies its text) with versions, status, recent errors and logs. Passwords, tokens
and keys are masked. Paste it into Claude and ask what went wrong.

---

## In the parlance of our times (query with Claude)

> _"You're entering a world of context."_

**The installer already wired it, so open Claude and ask.** `mcp/` is a stdio MCP server
exposing vector search and graph traversal over your local stores; during install the wizard
connected it and started it once to prove it answers, rather than assuming it does.

- **Claude Code:** run `claude` from any directory. The server is registered at user scope
  as **`embeddington-local`**, so `/mcp` lists it everywhere (its tools as
  `mcp__embeddington-local__…`). Inside the clone, the shipped `.mcp.json` adds it as
  **`embeddington`** too; approve it when Claude asks.
- **Claude Desktop (macOS):** the installer adds embeddington to Claude Desktop for you:
  during install or Repair, and once on an interactive update while Desktop is installed but
  not wired. [How, and what to do if extensions are blocked](docs/claude.md#claude-desktop-macos).

With the embeddington MCP loaded, ask Claude the kind of deep, multi-hop ServiceNow
architecture questions that need the graph **and** the docs together. Talk to it like you'd
talk to a colleague who's read everything: describe the mess you're actually in, then say
what you want back — a recommendation, the trade-offs, a decision framework, whatever helps.

From inside the clone you can put **`/embeddington-ask`** in front of any of these and get the
same answer with the grounding contract applied: if the graph doesn't actually hold what you
asked about, it says so instead of filling the gap from memory. See
[Slash commands](docs/claude.md#slash-commands) for the other eight.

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

Day to day, the shortcut is `embeddington update`, from any directory: the same **Update**,
no menu. (No `embeddington` command yet? Re-run the one-liner and choose **Update**, or
`embeddington-setup` → Update.)

The installer also offers to run that **Update** for you every day at 06:00.
[docs/updates.md](docs/updates.md) has the rest: Update or Repair, the daily job and its
`PATH`, how to tell it's running, the platform notes, re-baselines, and what each run prints.

---

## Leaving town (uninstall)

> _"Sometimes there's a man... sometimes, there's a man."_

Same command, or `embeddington-setup --uninstall` from the clone. It shows everything
embeddington owns (containers, volumes, state dir, cron line, the Claude MCP registration,
the clone), asks about each item separately — every default is **No** — and looks _inside_ the stores first:
if it finds collections or databases you created, it names them and refuses to offer
volume deletion until you acknowledge. The knowledge-graph volumes require typing
`delete`; a plain `y` won't do it. Shared infrastructure (Docker, OrbStack, Colima,
Homebrew) is never removed — the receipt lists the manual commands if you want them
gone too.

---

## Where's the rest of it, man (everything else)

> _"Where's the money, Lebowski?"_ — in `docs/`, mostly.

- [docs/commands.md](docs/commands.md): every `embeddington` verb, flag, exit code and `--json`
  document, the launcher's flags, `embeddington-setup`'s, and how the command reaches your `PATH`.
- [docs/updates.md](docs/updates.md): staying current, the daily job, and how updating works.
- [docs/claude.md](docs/claude.md): Claude Code and Claude Desktop in depth, the tools, the
  slash commands, and more example prompts.
- [docs/configuration.md](docs/configuration.md): flags, pointing it at other services, the
  ArangoDB settings, and storage.
- [docs/troubleshooting.md](docs/troubleshooting.md): the run log, and the full entry for
  every `[EMB-nn]` code, plus the two failures that have no code: the schema-version gate,
  and embeddington not showing up in Claude.
- [docs/manual-install.md](docs/manual-install.md): every install step, by hand.
- [docs/licenses.md](docs/licenses.md): the license, where the data comes from, and the
  third-party components (ArangoDB's terms are worth a read).
- [CONTRIBUTING.md](CONTRIBUTING.md): running the tests.
- [CHANGELOG.md](CHANGELOG.md): what changed, release by release.

This project is not affiliated with, endorsed by, or supported by ServiceNow.

---

<p align="center"><em>The graph abides.</em></p>
