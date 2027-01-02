# Commands

The reference for the `embeddington` command, the `install.sh` launcher flags and
`embeddington-setup`. The README has the short version.

## Exit codes

Every verb that takes `--json` uses the same four exit codes.

| Code | Means                                                       |
| ---- | ----------------------------------------------------------- |
| 0    | Done                                                        |
| 1    | Failed, with an error card (code, what happened, the fix)   |
| 2    | Usage: the command line itself was wrong                    |
| 3    | Waiting for a person: a change is in Pending                |

Stopping a command, with Ctrl-C (130), `kill` (143) or by closing its terminal (129), ends it
with that code and no document. An install or update that is stopped is in
`embeddington history` as stopped.

With `--background` the code is for the start: 0 once the run is going. How the run itself ended
is the `exit_code` in its result, under `run` in `embeddington status --json`.

## The `--json` documents

With `--json`, stdout carries exactly one JSON document and nothing else: no banner, no
colour, no progress. Anything the command would say goes to stderr. Each document has a
`schema` (a number) and a `kind`, except those of `status` and `check`, which keep their
original shape with no `kind`:

| Verb                           | `kind`                                  |
| ------------------------------ | --------------------------------------- |
| `embeddington install --plan`  | `install-plan`                          |
| `embeddington install --answers` | `install-result`                      |
| `embeddington install` / `update` with `--background` | `run-started`    |
| `embeddington update` / `start` / `stop` | `update-result`, `start-result`, `stop-result` |
| `embeddington settings`        | `settings`; `settings set` gives `settings-set` |
| `embeddington releases`        | `releases`; `add`, `drop`, `migrate`, `default` and `pin` give `release-change` |
| `embeddington pending`         | `pending`                               |
| `embeddington propose`         | `propose`                               |
| `embeddington reject`          | `reject`                                |
| `embeddington errors`          | `errors`                                |
| `embeddington history`         | `history`                               |
| `embeddington news`            | `news`                                  |
| `embeddington metrics`         | `metrics`                               |
| `embeddington logs`            | `logs`                                  |
| `embeddington bundle`          | `bundle`                                |

`install-result` and `update-result` have a `receipt`: what the run did, as a list of plain
lines. For an update they are the lines it prints at its end, and the list is empty when it
stopped before that; a release that failed has its card in `errors`. One line comes either
way, and it is all that the `receipt` of a `start-result` can have: that Qdrant has a key now, which
your own scripts need from then on. When an update couldn't get the new code, the list starts with
"git pull failed": the code stayed as it was, and the rest of the update went on. When
something in the clone stopped it, such as your own edits
([EMB-38](troubleshooting.md#emb-38)), that line says what. The list starts in the same way with
the packages it couldn't refresh. An `install-result` with `mode` `update` starts with that line too:
it says what was updated in place of "Updated embeddington."

Both also have `warnings`: cards, in the same shape as those in `errors`, of what went wrong without
making it a failed run. It is always there, and empty when there are none. An update has one when its
check of the Claude tools fails ([EMB-52](troubleshooting.md#emb-52)) or when it can't move Claude's
server to an environment of its own ([EMB-51](troubleshooting.md#emb-51)): the code and the data are new,
so `ok` stays `true` and the exit code doesn't change. `errors` has cards only when `ok` is `false`.

When a verb fails under `--json`, you still get one document: the same `kind` with an
`error` card in place of the result, and exit code 1. An unexpected problem becomes
[EMB-99](troubleshooting.md#emb-99). `embeddington status --json` and `check --json` print
one document too. `embeddington approve` has no `--json`: approving always needs a person.

## The verbs

`embeddington` on its own opens the wizard in a terminal and prints `status` anywhere else.

- `embeddington status` (`--json`): what's running, how fresh the data is, who has connected,
  and whether other computers can connect to your databases (`stack.network_open` under
  `--json`: `true`, `false`, or `null` when the containers aren't running). `fix` lists what
  to do about a problem; `notices` is news that needs no fixing, each with an `id` and `text`.
  While `claude.desktop` starts with `connected`, `claude.desktop_server` says which
  embeddington Claude Desktop reached: `this install`, or `unknown` when the record can't tell.
  On WSL2 there is a line for each Claude that is installed on Windows, and for both when that
  can't be told. Under `--json` that is `claude.windows`, with `code` and `desktop`: `registered`,
  `out of date` (this install's entry, but for an old folder or in an old form), `not registered`
  (that's optional, unless a repair lost the entry: then `code_says` is there), `another install`
  (the entry of another embeddington or another program), `not installed`, `can't be read`,
  `unknown` (Windows didn't answer, or a folder wasn't looked into) or `can't be asked` (Linux
  can't start Windows programs). `desktop` is `connected` and a time once Claude Desktop has used
  this install. `code_says` and `desktop_says` say whose entry it is, or why it isn't known.
  `code_by_hand` is `true` for an entry in Claude Code that is `out of date` and that only you can
  repair, as with a Claude Code from npm. `desktop_unseen` names Claude Desktop's folders that
  aren't on a drive of this PC: embeddington doesn't look there.
  While the last update couldn't bring new code, `updates.code_stuck` is `edits` when only your own
  edits stop it, `unknown` when git didn't answer in time, and `other` for any other reason.
  When something doesn't answer in time, what it would have said is `unknown` or `null`, which
  doesn't mean missing or off, and `unavailable` holds a card for that section (`stack`, `claude`
  or `updates`) with what didn't answer and what to do. The key is there only then.
  On an install that holds releases it adds a `Releases:` line (the releases held, which one
  searches use, and the newest on offer), a `Still to add:` line while an interrupted install
  has releases left to add, and a `Kept:` line for each migrate backup or drop journal on
  disk. Under `--json` that is a `releases` object: `install` (`releases`, or
  `single-release` when only backups are left), `held`, `default`, `newest`,
  `repeated_failures` (a release that failed the same way two updates in a row, with its
  code), `kept`, `pending_adds`, `emptied` (the held releases whose data is gone from your
  stores, except those in `incomplete`, or `null` when that couldn't be checked), `incomplete`
  (the ones whose last add or drop didn't finish; see [EMB-44](troubleshooting.md#emb-44) for
  both), `unfinished` (`migrate` or `undo` when that didn't finish, else `null`; both lists are
  then left empty or `null`, because it has to be finished first), `running` (whether a change to
  them is at work now) and `advice`: what to do about all that, one line each, which `fix` has
  too. `run` is the last install or update that was started with
  `--background`, or `null` when there never was one: its `flow` (`install` or `update`), its
  `state` (`running`, `finished`, or `stopped` when it ended without a result), the `step` it is
  on (`number` of `of`), `last_line` (the last thing it said, secrets masked), `started_at`,
  `finished_at`, `log`, and once it has finished its `result`: the document it would have printed,
  without the `status`. When it was stopped, `go_on_with` is the command that goes on with it.
- `embeddington check` (`--json`): the health check. Changes nothing; exit 0 when healthy.
  On an install that holds releases, the `cursor` row reads "every held release has a
  cursor" or names the ones that don't, and the `stores` row turns red when the data of a held
  release is gone or incomplete, when that couldn't be checked, while a change to the releases
  is running, and when a migrate or its undo didn't finish. Three rows are advisory and never
  change the exit code. `network` says whether other computers can connect to your databases,
  and turns red only when they can though [your setting](configuration.md#who-can-connect) says
  no. `feed`, on a single-release install, says "the single-release feed stops updating on" its
  last day ("stopped" once it has come), and the command that moves the install ([the
  day](updates.md#moving-off-the-single-release-feed)).
  On WSL2, `Claude Code on Windows` and `Claude Desktop on Windows` are advisory too. They turn red
  only when this install's entry is out of date, and the one of Claude Code also when a repair
  lost its entry (see `update`).
  `store disk` compares the free space where the container runtime keeps the stores' data
  with the largest release on offer; it shows `?` when that space can't be measured from
  here (the runtime isn't answering, or it runs in a virtual machine, as on macOS) or the
  release sizes can't be read. Under `--json` a row that couldn't be checked has
  `"ok": false` and `"unknown": true`.
- `embeddington update`, `embeddington start` (`--yes`, `--json`): get the latest code and
  data / bring the local stack up. With no terminal on stdin they run unattended, as with
  `--yes`: no container runtime is installed, no shell profile is edited, Claude Desktop is not
  touched. On WSL2, an update repairs this install's entry in Claude Code on Windows when it is
  out of date, and so does **Repair** in the app. Neither adds one, or changes somebody else's. For
  Claude Desktop on Windows they only give you the command. When such a repair took the old entry
  out and couldn't add the new one, you see the command that does. `embeddington status` and
  `embeddington check` then stay red until Claude Code is connected again, until you say no to the
  installer's question about it, or until an update tells you in the terminal or in the app. An
  update that runs at night or in the background only writes it to its log, so that doesn't count.
  `embeddington update --background` starts the unattended update and returns at once; it goes on
  when you close the terminal.
- `embeddington stop` (`--json`): stop the containers. Your data stays. With `--background` it
  stops the install or update that runs in the background instead, and leaves the containers
  alone. It ends that run the way Ctrl-C would, and waits up to a minute for it. Under `--json`,
  `run` is what `status` says about the run it stopped, or `null` when none was going (exit 0
  too), and there is no `status`. A run that got to its end by itself first is `finished` in
  there. If it is still ending after that minute, you get an error card, and it goes on ending.
- `embeddington install` (`--yes`, `--plan`, `--answers FILE`, `--answer KEY=VALUE`,
  `--background`, `--json`, `--plain`): with no flags it opens the app on the install flow (`--plain`: the
  wizard). `--plan` prints what an install would do and changes nothing; it wins over the
  other flags. `--answers FILE` (a JSON object) or
  repeated `--answer KEY=VALUE` installs with your answers to the plan's questions: changes
  that are Just do it run, the rest wait in Pending (exit 3). `--json` goes with `--plan` or
  `--answers`. Answers that don't match the plan are [EMB-73](troubleshooting.md#emb-73).
  `claude_code`, `claude_desktop`, `windows_claude_code`, `windows_claude_desktop` and
  `path_entry` are only asked where they apply, which can differ between two shells. An answer
  to one that isn't asked is left out, and a line of the `receipt` says so. A question without
  an answer takes its default, except that Claude on Windows (the two `windows_claude_...`,
  asked in WSL2) is connected only for an answer. After a run with `--background`, a line of
  the `receipt` names those questions and their defaults.
  On a finished install, `--answer mode=repair` repairs it without asking anything. Your data
  stays and is brought up to date, as in an update. A held release whose data is gone from your
  stores, or incomplete because its last add stopped, is downloaded again. It is what **Repair** in
  [the app](app.md#the-tabs) runs.
  Without a `runtime` answer it uses the container runtime you have. If that one is closed, it
  asks for it to be started, waits two minutes and stops with
  [EMB-21](troubleshooting.md#emb-21); it only proposes to install one when you have none.
  `--background` goes with `--answers` or `--answer`: it checks the answers, starts the install
  and returns at once. With `--json` it prints a `run-started` document: `check_with` is the
  command that says how it is going, `log` its log, and `already_running` is `true` when an
  install or update was going already, in which case nothing new was started.
  A fresh install asks which releases to hold. The wizard lists them:

  ```
  This install can hold these ServiceNow releases:
    1  Brazil     current                 628 MB download  ~2.5 GB disk
    2  Australia  frozen since 2026-12-05 609 MB download  ~2.4 GB disk
    3  Zurich     frozen since 2026-09-27 498 MB download  ~2.0 GB disk
  Which releases?
    a  All three: 1.7 GB download, about 6.9 GB on disk (default)
    p  Pick
  ```

  Enter, or `--yes`, takes all three. `p` lists them numbered and ticked: a number ticks or
  unticks one, Enter goes on, and the last one ticked can't be unticked. The current
  release follows the current one and the others are pinned
  ([what that means](updates.md#each-release-on-its-own-feed)). The plan asks the same as
  its `releases` question: answer `all` (the default), one release, or names joined by
  commas (`--answer releases=brazil,zurich`). Updates don't offer the ones you leave out;
  `embeddington releases add NAME` adds one later. When the list of releases can't be read,
  `all` is the only answer: the install reads the list itself and adds every release on
  offer. An install that stops part way adds the rest on its next run, whichever way
  you start it, without asking again. To keep one of those from being added, run
  `embeddington releases drop NAME`: at a terminal it comes off the list at once; with no
  one to ask (no terminal, `--yes`, or inside Claude Code) that waits in Pending, and
  `--dry-run` only previews it. One whose add began and left part of its data stays: the
  next run finishes it, and you can drop it after that
  ([EMB-46](troubleshooting.md#emb-46)).

- `embeddington settings` (`--json`, `--yes`): show your settings and where each value
  came from. `embeddington settings set KEY VALUE` changes one; a setting that needs a
  preview waits in Pending (exit 3) when nobody can approve it. `stack.network_access` (`on`
  or `off`) is [who can connect to your databases](configuration.md#who-can-connect).
- `embeddington releases` (`--json`, `--yes`): the releases this install holds (each one's
  mode, position, last update and size in your stores) and the ones the index offers (their
  status, frozen date and sizes), plus any backup or drop journal kept on disk and the
  releases an interrupted install still has to add. `list` is the same, and changes
  nothing. It works offline: when the release index can't be read it lists the releases
  on offer as the last update saved them, without their sizes, and says so; a store that
  doesn't answer leaves the counts unknown. Under `--json`: `offered_from` (`index` or
  `last-update`), `offered_note`, each held release's `counts_unknown`, `emptied` (`true`
  when a store holds nothing of it, `null` when that isn't known, `false` for an incomplete one)
  and `incomplete`, with what to do in `emptied_note` or `incomplete_note`, `counts_note` and
  `pending_adds`. The rest change your releases:
  - `embeddington releases add NAME` and `embeddington releases drop NAME` (`--dry-run`)
    show what they will download, remove, keep and need on disk, then ask. `--dry-run`
    prints that and changes nothing. With no one to ask (no terminal, `--yes`, or inside
    Claude Code) the change waits in Pending (exit 3) for `embeddington approve`. A long
    add or drop prints each step as it goes. An add first checks there is room for its
    download and staging, and stops with [EMB-91](troubleshooting.md#emb-91) if not.
  - A drop first writes a journal, a copy of everything it changes, to
    `<state>/releases/backups/drop-NAME-<time>.jsonl.zst`
    ([`<state>`](configuration.md#the-state-directory)). It needs temporary disk about the
    size of the release's journal (Australia's measured about 650 MB); the preview's
    figure is a cautious upper bound, and nothing checks the room first. A disk that fills
    while the journal is written stops the drop before it changes anything
    ([EMB-91](troubleshooting.md#emb-91)). When every check passes the drop deletes its
    journal, and any older journal of that release that wasn't rolled back, because the
    feed can download the release again. A release the feed no longer offers keeps all its
    journals, since they are then the only copy. If a check fails, the drop puts everything
    back from the journal and renames it `...-rolled-back.jsonl.zst`
    ([EMB-48](troubleshooting.md#emb-48)). Nothing ever deletes a rolled-back journal;
    `embeddington releases list` and `status` show each one, and once you no longer need
    it, delete the file by hand.
  - `embeddington releases migrate` (`--releases all|NAME,NAME`, `--undo`, `--dry-run`)
    moves an install made before per-release feeds onto them: it backs up your stores,
    removes the single-release data and adds each release. `--undo` puts the
    single-release install back from that backup while it is kept: 14 days after the
    migrate finishes ([the details](updates.md#moving-off-the-single-release-feed)). Both
    ask first, as `add` does. A migrate that stops is finished by the same command that
    began it, `--releases` included.
  - `embeddington releases default NAME|current` chooses the release searches use, and
    `embeddington releases pin NAME` (`--off`) keeps a release on its own feed instead of
    following the current one. Both change only your settings for releases, so they just
    happen.
- `embeddington pending` (`--all`, `--json`): the changes waiting for your OK; `--all`
  adds approved and rejected ones, and those withdrawn because another change took their
  place or nothing needs them any more. Under `--json` each waiting change has an
  `approve_with`: the exact command for your terminal, `null` once the change is decided.
- `embeddington propose KIND [key=value ...]` (`--why TEXT`, `--json`): put a change in
  Pending. This is how Claude asks; it never applies the change. When there is nothing to
  change, it also says what it couldn't look at; under `--json` that is the list `left_out`. The
  key is there only then.
- `embeddington approve ID`: show the change as it stands now and apply it if you say yes.
  Its last line says what was done, and what is left to do: a container runtime that was just
  installed usually has to be opened, or to let your user in, before the install can use it.
  It needs a terminal; without one it exits 3 and prints what to run. An id nobody
  proposed is [EMB-81](troubleshooting.md#emb-81). Where `embeddington` isn't on your `PATH`
  yet, the messages that ask you to run this give its full path.
  While an install or update runs, in the background or not, it applies nothing: it stops with
  [EMB-94](troubleshooting.md#emb-94), and the change still waits.
- `embeddington reject ID` (`--json`): drop a waiting change without applying it.
- `embeddington errors` (`--json`): the most recent error cards, newest first. Under `--json`,
  a card's `repair` says whether a Repair helps, where its `code` alone doesn't tell; else it is
  `null`, and a card that an older version wrote doesn't have it.
- `embeddington history` (`--limit N`, `--json`): your recent installs and updates, newest
  first: when, which flow, whether it worked (with the error code if not, and under `warnings` the
  codes of what a run that worked warned of), how long it took,
  who ran it, the vector and entity counts when the run proved them, `waiting`: true
  when a change that the run came to waits for you in Pending (a run that failed with
  `waiting` may only need your yes), and `stopped`: true when somebody stopped it (Ctrl-C, the app's
  Stop, or a terminal that was closed). `--json` prints
  `{"schema": 1, "kind": "history", "runs": [...]}`.
- `embeddington news` (`--json`): which newer version is out and what it brings, before you
  update: your version, the newest one, the headlines of up to ten changelog lines you don't
  have yet, and how many more there are. It asks the repository your clone came from, and
  installs nothing. When something in the clone keeps new code out, such as a branch or commits of
  your own, it says what. When only your own edits do, it says in how many files they are, and
  which command offers to set them aside.
  A repository it can't reach is [EMB-13](troubleshooting.md#emb-13). `--json` prints
  `{"schema": 1, "kind": "news", "installed": "v...", "newest": "v...", "waiting": true,
  "notes": [...], "more": N, "reason": null, "edits": N}`, where `newest` is `null` when there was
  nothing to compare with, `reason` says why an update can't bring new code (also a version that
  is `waiting`), or that one stopped halfway and whether the next one finishes it, and `edits` is
  the number of files with edits that stop it and can be set aside.
- `embeddington metrics` (`--json`): what the graph and the containers hold right now:
  vectors, entities and edges per release (with the most common entity types and
  relationship predicates), each service's state, memory and CPU, each volume's size, and
  the free disk. In `--json`, a service's `mem_limit_bytes` is its own limit and `null` when
  it has none; `mem_total_bytes` is the container runtime's whole memory, which those
  services share. A part that can't be read (the container runtime is stopped, the graph
  refuses the password) is left out with its error code and fix, and the command still
  exits 0. `--json` prints
  `{"schema": 1, "kind": "metrics", "graph": [...], "services": [...],
  "mem_total_bytes": N, "volumes": [...], "disk_free_bytes": N, "unavailable": {...}}`,
  where an unreadable part is `null` and its card sits under `unavailable`.
- `embeddington logs` (`--service qdrant|arango|embed`, `--lines N`, `--json`): recent
  container logs with secrets masked. `--lines` takes 1 to 1000 (default 100).
- `embeddington bundle` (`--no-copy`, `--json`): write one Markdown file with versions,
  settings, status, pending changes, recent errors, the run journal, the end of the last
  [background run](claude.md#asking-claude-to-install-or-upgrade)'s own output and the
  container logs, and copy its text to the clipboard unless `--no-copy`. Passwords, tokens
  and keys are masked, your home folder is shown as `~`, your account name as `<user>`,
  and a network folder of Windows as `<network folder>`. Each recent error says whether an
  install or update has finished since. The file lands in `bundles/` under your [state
  directory](configuration.md#the-state-directory). Paste it into your own Claude. If it
  can't be written, that's [EMB-74](troubleshooting.md#emb-74).
  Check it before you share it. The masking can't catch:
  - the name of a computer, a company or another person in a log line, your full name, or an
    account name of one or two letters on its own;
  - JSON spread over several lines outside a `json` code block, where a secret-named key
    opens a `{` and the value sits on a later line;
  - a secret split across two lines, such as one of more than 1000 characters in the output of a
    background run;
  - a base64-encoded secret;
  - a secret under a name that doesn't look secret, printed with nothing around it;
  - a password with a space in it, a token with a raw `/` in it, or a user name with
    one, which shows the password too. Each shows in
    [the run log](troubleshooting.md#the-run-log) too; percent-encoded (`%20`, `%2F`), as
    URLs expect, each is hidden in both.
- `embeddington uninstall` (`--yes`, `--really-delete-data`): remove embeddington, asking
  about each item. **Uninstall…** on the app's Paths tab starts it too. With `--yes` it
  removes these without asking: the daily-update crontab line (on a Mac, its launchd agent
  too; on WSL2, its task in Windows), the Claude MCP registration, on WSL2 its entry in Claude
  Code on Windows, the `embeddington` command (not the PATH lines in your shell profile, which
  you delete by hand), the containers, the embed_models volume and the state directory.
  Deleting your data needs a typed word; unattended, only `--yes --really-delete-data`
  together deletes the data volumes and the clone (a clone with local changes, or with edits
  in git's stash, is kept). It deletes the data volumes only when your container runtime
  listed them and it could look into each database that has one, and found nothing there that
  isn't embeddington's. So embeddington has to be running
  (`embeddington start`). Otherwise the containers, the embed_models volume, the state
  directory, the command with its PATH lines and the clone stay with the data, so you can still
  uninstall; it says why, and what to do. If the data volumes can't be removed, the state
  directory, the command and the clone stay. Without data volumes, everything else goes, unless
  something still answers on a database's port: another container runtime may hold your data
  then, so the same things stay. The nightly update and the registration in Claude Code in Linux
  are removed in every case. On WSL2, only this install's entries in Claude on Windows are
  removed, and those of this Linux user whose folder is gone. Claude Desktop's settings on Windows
  change only when you say yes: with `--yes` you get the steps to do it yourself. You get them too
  when something couldn't be removed or looked at, as with a Claude Code on Windows that came from
  npm ([by hand](troubleshooting.md#claude-on-windows-left)). It exits 0 also when it kept
  something: the receipt says what was kept. When your container runtime doesn't list its volumes
  within 30 seconds, `--yes` keeps all of them.
  While an install, an update or another change is running, it removes nothing, with or without
  `--yes`: it stops with [EMB-94](troubleshooting.md#emb-94) and exits 1. It looks before it
  asks anything and again right before it removes the first item.

## The change levels

Every change the installer makes has one:

- **Just do it** runs at once and is logged. Claude may run these.
- **Preview first** shows the exact before and after; a person approves it.
- **Type to confirm** needs a person to type a confirmation word. It is never available
  to Claude or to a plain `--yes`.

Approval needs a terminal. That is a guardrail against accidents, not a security boundary.
Claude can `embeddington propose` a change; it sits in `embeddington pending` until you run
`embeddington approve <id>` yourself.

## The launcher flags

These go after `bash -s --` when you pipe the one-liner:

```bash
curl -fsSL https://raw.githubusercontent.com/whiffernet/embeddington/main/install.sh | bash -s -- --plan --json
```

| Flag             | What it does                                                                    |
| ---------------- | ------------------------------------------------------------------------------- |
| `--yes`          | Install with the recommended answers, asking nothing (same as `EMBEDDINGTON_YES=1`) |
| `--plan --json`  | Print what it would do as one JSON document; changes nothing                     |
| `--answers FILE` | Install with your answers to the plan's questions, then print the result as one JSON document |
| `--background`   | With `--answers`: start the install, leave it running, and print a `run-started` document |
| `--plain`        | Use the plain text wizard instead of the app                                     |
| `--help`         | List the flags                                                                  |

`--plan` needs `--json`, `--json` needs `--plan` or `--answers`, and `--background` needs
`--answers`; anything else exits 2. The code and the Python environment are still set up before
`--background` returns, which takes a minute or two. While a [background run](#the-verbs) is going,
the installer changes nothing, whatever the flags: it says how to follow that run and how to stop
it, and exits 0. With `--answers` it prints the `run-started` document then. It asks the installed
Python environment for that. If that is missing or broken, the installer can't tell, and goes on as
if none were running: it brings the new code and builds the environment again. An AI assistant that installs for you has
[a page of its own](agents.md).
With `--plan --json` or `--answers`, stdout carries only the one document; if the installer
stops first, the document is an `error` card ([EMB-99](troubleshooting.md#emb-99) when it
has nothing of its own to say).

If the machine has no Python 3.12 or newer, the launcher downloads [uv](https://docs.astral.sh/uv/)
into `~/.local/bin` (where uv's own installer puts it) and has uv install Python 3.12 into
uv's own folder. No shell profile is touched. Planning keeps everything it downloads (uv,
Python, the planning code and rich) in its cache instead: `~/.cache/embeddington`, or
`$XDG_CACHE_HOME/embeddington` when that is set. If that fails, see
[EMB-12](troubleshooting.md#emb-12).

## `embeddington-setup` flags

The installer and menu. All flags are optional.

| Flag                   | Purpose                                                                    |
| ---------------------- | -------------------------------------------------------------------------- |
| `--check`              | Doctor mode: report health, change nothing, exit 0 (healthy) or 1          |
| `--json`               | With `--check`: print one JSON document, nothing else                      |
| `--update`             | Run the **Update** directly, no menu (what `embeddington update` runs)     |
| `--repair`             | Run the **Repair** directly, no menu: re-check every part and fix what's broken. Your data stays and is brought up to date, as in an update |
| `--start`              | Bring the local stack up (what `embeddington start` runs)                  |
| `--desktop`            | Add embeddington to Claude Desktop (macOS, or Windows from WSL2), only that |
| `--moved`              | Point Claude, the daily job and the command at this folder, after [moving it](updates.md#moving-the-install-folder). Exits with 0; with 1 when something still points at the old folder, and then `embeddington update` tries again; or with 3 when only Claude Code on Windows is left and you have to do what it shows |
| `--uninstall`          | Interactively remove embeddington, asking about each owned item separately |
| `--yes`                | Unattended: defaults everywhere, no prompts                                |
| `--really-delete-data` | With `--yes`: allow unattended deletion of the data volumes, once it looked into them, and the clone |
| `--force-baseline`     | Forwarded to the updater: re-restore the full baseline                     |

## The `embeddington` launcher

The command is a small script at `~/.local/bin/embeddington` that points into your clone (safe
to delete), and `embeddington-setup` has one beside it. If `~/.local/bin` isn't on your PATH,
the installer offers to add one line to your shell profile (`~/.zshrc`, `~/.zprofile`,
`~/.bashrc` or `~/.bash_profile`) and saves a `.embeddington-bak-<timestamp>` copy first. It
only ever asks; unattended runs (`--yes`, the nightly job) never touch a shell profile. They
leave the question in Pending instead, unless you already said no to it.
`embeddington-setup --uninstall` removes both scripts and exactly that one block. If the
clone's own `embeddington` command is missing (a clone pulled by hand), the installer
re-installs the clone's package once; the receipt mentions the command only when it really
exists.
