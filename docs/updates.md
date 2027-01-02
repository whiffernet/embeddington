# Staying current

> _"Strikes and gutters, ups and downs."_

Your graph already landed during install — the wizard added each release you chose and
checked it, so there's nothing to import by hand. This page is about **keeping it current**
afterward. The short version is in the [README](../README.md#roll-it-forward-staying-current).

## Update or Repair

Re-running the one-liner on a box that already has embeddington opens a short menu:

- **Update** — the routine path. Pulls the latest, brings your local stack up to the
  current config (re-syncing dependencies only if they changed), applies data diffs, and
  keeps the keyword search index complete. Everything it does is safe to run as often as
  you like; when nothing changed, it's a quick no-op. Your data stays live throughout.
- **Repair** — the bigger hammer. Use it when search returns nothing or a container
  won't start: it re-checks every part and fixes what is broken. Your data stays and is
  brought up to date, as in an update. If the embedder image needs rebuilding that can take
  10–20 minutes; if everything's actually healthy it finishes fast.

**Coming from an older version?** The simplest way to move to this one is to re-run the
one-line installer and choose **Update**. The installer pulls the new code, reinstalls, and
then runs the new wizard, so one run does everything: an install that already uses the MCP
server gets its own `.mcp-venv` (and an existing `embeddington-local` registration is
repointed at it), and the `embeddington` command is put in place. A plain
`embeddington-setup` → Update, or the nightly job, also works. It starts with the previous
version's code, and mostly the new version takes over on the way: "The update now starts again
with it". Where it doesn't, Claude keeps working, because the in-clone `.mcp.json` falls back to
the old `.venv`, and the _next_ update finishes the move and adds the `embeddington` command.
From then on, `embeddington update` does the same job from any directory.

After a code update your data works immediately; to load new Claude search-tool code,
reopen Claude Desktop (Claude Code picks it up on its next run).

## See what's new first

`embeddington news` says whether a newer version is out and what it brings: the headlines of the
changelog lines you don't have yet, and where to read the rest. In
[the app](app.md#the-tabs) it is **What's new**, on the Updates tab. It looks only when you ask,
and installs nothing; `embeddington update` does that.

## When you edited files in the install folder

An update brings new code with git, and doesn't overwrite your edits. Edits in files
the new version leaves alone stop nothing and stay in effect. If you edited a file that it changes
too, no new code arrives, while your data is still updated. The update then says so
([EMB-38](troubleshooting.md#emb-38)) and leaves a change waiting for you: approve it with the
`embeddington approve` command it shows, or with **Review** in the app, then update again.

The change sets aside just the edits in those files, with `git stash`, and lists the files before
you say yes. If you say no, updates don't ask again while the same edits are in the way;
`embeddington propose edits-aside` does. If you undo the edits yourself, the next update brings the
code and takes the change out of Pending.

`git stash pop`, run in the install folder, puts the edits back. It takes the newest entry: if you
have stashed something since, `git stash list` shows which is which. If the update changed the same
lines, git marks both in the file. Edit it, then run `git add` on it: until you do, no update can
bring new code.

Sometimes the new version has a file where you have one of your own: one that you added, that you
staged with `git add`, or that git ignores. Then no new code arrives either, because a plain
`git pull` can delete the last two without a word. The update names your file; move it out of the
way, then update again.

Other things in the folder can keep new code out too, such as commits of your own.
`embeddington update` and `embeddington news` then say what it is and what to do.

## When an update stopped halfway

A full disk, or a folder that can't be written in, can stop an update while it brings new code. The
update says what git said, and your data is still updated. Settle that, then run
`embeddington update` again: it finishes the code by itself, asks nothing, and says so. Until then
`embeddington news`, `embeddington status` and the app say that an update stopped halfway.

It writes only files that the stopped update left there, whose content is published. A file you
changed since then counts as your edit: you are told about that first
([above](#when-you-edited-files-in-the-install-folder)), and the update after it finishes the rest.
If you deleted or only shortened one of these files yourself, it comes back.

When it can't tell whether one of these files is yours, it writes nothing over it and names it.
`embeddington status` and the app name it too, until you have run an update yourself. While an edit
of yours keeps new code out, they leave it to the next update to say so.

Two updates at the same moment take turns while they write the code. If one has to wait longer than
a minute, it says that another update is still finishing, and goes on with your data.

If git's words name a file `index.lock`, another git command is running in the install folder, or
one was killed there. When none is running, delete that file, then update again.

If `embeddington` itself no longer starts, a few git commands
[get you out](troubleshooting.md#embeddington-doesnt-start-since-an-update-stopped-halfway).

## Each release on its own feed

Every release you hold updates from its own feed, on its own, and one that fails stops
only itself: the others still update, and the receipt gives the failed one its card. Each
release is one of two kinds, which `embeddington releases` shows:

- **follows the current release** (`follow-current`). A fresh install's current release
  (Brazil today) is this kind. When the index's current release moves on to one you don't
  hold, the update adds it on its own, as this kind, and once it's complete it proposes
  dropping the release it replaces, unless you named that one with `embeddington releases
  default`. The drop waits in Pending for `embeddington approve`.
- **pinned** (`pinned`). It stays on its release and is never proposed for a drop. The other releases
  a fresh install adds are pinned. `embeddington releases pin NAME` pins one, and
  `--off` makes it follow again.

Nothing else is added or dropped without your yes. A release on offer that you don't hold is
proposed for adding, unless you turned it down: you left it out of the install or the move to
per-release feeds, dropped it, or rejected the offer. `embeddington releases add NAME` adds one of those
whenever you like, and a release that is new since then is still proposed. A release whose feed stops being offered keeps its data and is reported
as no longer offered; nothing is dropped. A frozen release (listed as `frozen since <date>`)
gets no more updates from its feed. Proposals appear in `embeddington pending`.

## Moving off the single-release feed

An install made before per-release feeds follows the **single-release feed**, which
**stops updating on 2027-03-10**. It keeps working after that day; only its updates stop.
The update's receipt, `embeddington check`'s `feed` row and the app's Home tab name the day,
and so does every Claude tool response on an install the installer manages. This is the
command that moves the install:

```bash
embeddington releases migrate                      # every release on offer
embeddington releases migrate --releases brazil   # or only the ones you name, comma-separated
```

It shows what it will back up, remove, download and need on disk, and asks first (with no
one to ask, it waits in Pending). Then it:

1. backs up your stores into `<state>/releases/backups/migrate-<time>/` (a Qdrant snapshot
   and a graph dump; under 1 GB for today's single-release data, which measured about
   890 MB, and the preview's figure is a cautious upper bound) and checks the backup before
   anything else happens. `<state>` is your
   [state directory](configuration.md#the-state-directory);
2. removes the single-release data;
3. adds each release you chose from its own feed. The current one follows the current
   release; the others are pinned.

`embeddington releases migrate --undo` puts the single-release install back from that backup.
The backup is kept for 14 days after the migrate finishes; the first update after that
(the daily job included) removes it, and from then on the migrate can't be undone. The
`embeddington releases` commands themselves never remove a backup. An undo keeps the backup
it restored from, and the first update 14 days after the backup was taken removes that too.
`embeddington releases list` and `embeddington status` show every backup still on disk.

A migrate that stops part way (a lost connection, a closed laptop) is finished by running
the same command again, `--releases` and all: it takes no second backup and adds only what
it hasn't. `--undo` works on a stopped migrate too. Until it is finished or undone, nothing
else may change your releases. Run it again with fewer releases than before, and a release
whose add was cut off part way can stay partly in your stores. It stays until you add it
again (`embeddington releases add NAME`), which clears it first, and
`embeddington releases list` names it until then.

## The daily job

**The installer offers to schedule it.** During install (and on **Repair**) the wizard asks
_"Set up daily auto-updates at 06:00?"_ Say yes, and your computer runs the unattended
**Update** every day: it pulls the code, brings the containers up and applies the data diffs, so
a computer that rebooted, or whose container runtime died overnight, heals itself. On Linux
that is a line in your crontab, on a Mac a launchd agent, and on WSL2 a task in Windows' Task
Scheduler. Asking twice doesn't add a second one, and `embeddington-setup --uninstall` removes it.

**To turn it off or on, or change the time:** `embeddington settings set updates.enabled off`
(or `on`), and `embeddington settings set updates.time 07:30`. Off stays off, and so does a no
when the installer asked: an unattended run doesn't suggest it again, and when the installer
asks in your terminal, Enter means no.

### On a Mac

macOS's scheduler, launchd, runs the update:

- **The Mac is asleep at that time:** it runs once when the Mac wakes.
- **The Mac is off, or you are logged out, at that time:** it waits for the next night.
- It runs only while you are logged in on the Mac's desktop.

The commands above set it up and change it. Don't write its agent file by hand. Changing the
time or turning the updates off stops one that is running just then; the next one picks it up.
**Repair** renews what is there, at its own time, and doesn't ask.

macOS may say that a background item was added. It lists it under System Settings → General →
Login Items, perhaps as `sh`: that is the nightly update. Switched off there, it no longer runs,
and `embeddington status` can't see that.

**A Mac set up by an older version is still on cron.** The first update brings the new code,
and that one or the next (or a **Repair**) puts the move to launchd in Pending: approve it with the
command it prints, or in the app. A no is kept, and cron goes on. A Mac you use only over SSH
stays on cron and isn't asked. Nor is one whose clone is in a folder macOS keeps private
(Documents, Desktop, Downloads, iCloud Drive), because macOS may not let the update read it
there: [move the folder](#moving-the-install-folder) first.

**A new Mac you use only over SSH:** say no to daily updates there and write the crontab line
from the next section by hand; `crontab` works without a desktop login.

### On WSL2

Windows' own Task Scheduler runs the update, because WSL2 stops when nothing uses it. The task
starts WSL2 for the update, whether or not you have a terminal open:

- It runs only while you are logged in to Windows.
- Windows is told to run a missed update as soon as it can, once you are logged in again.
- The time is Windows' time, also when WSL2 has another time zone.

The commands above set it up and change it. To look at it, open **Task Scheduler** in Windows and
choose **Task Scheduler Library**: its name starts with "embeddington update". Switched off there,
it stays off until you turn the updates on again with the command above. An update you run
yourself asks whether to turn it on again: Enter leaves it off, and a yes keeps its time.

**If you made a task in Windows yourself for this**, as this page once advised, you can delete it
once Windows runs the update.

When Windows doesn't answer, `embeddington status` shows the schedule as `unknown`, which doesn't
mean off. [EMB-62](troubleshooting.md#emb-62) has what to do.

**A WSL2 set up by an older version is still on cron.** The first update brings the new code, and
that one or the next puts the move to Windows in Pending: approve it with the command it prints, or in
the app. It keeps your time and removes the crontab line. A no is kept, and cron goes on.

**Where Linux can't start Windows programs**, cron runs the update instead. WSL2 has a setting for
that, in `/etc/wsl.conf`: `enabled=false` under `[interop]`. The update then runs only when WSL2
and a cron daemon in it happen to be running at that time, and a missed night isn't made up for.
Take that setting away and restart Windows, and the next updates offer the move.

### By hand

**On Linux the wizard's receipt prints the crontab line for your own install** when you
say no to the offer, with the right path already filled in from where it found `docker`; copy it
from there. To write one by hand:

```bash
# crontab -e   — update daily at 06:00
0 6 * * * PATH=/usr/local/bin:$PATH; cd $HOME/embeddington && set -a && . consumer/.env && set +a && .venv/bin/embeddington-setup --yes >> $HOME/embeddington-update.log 2>&1
```

The `cd` is what makes the relative `consumer/.env` resolve, which is where
`ARANGO_ROOT_PASSWORD` comes from.

**Keep the `PATH=`.** cron runs with roughly `/usr/bin:/bin`, and a job that can't find
`docker` fails every night into a log nobody reads. `dirname "$(command -v docker)"` prints the
folder to put there. `/usr/bin/docker` is already on cron's path.

**If your state directory isn't the default one**, the line needs that too, because cron
doesn't see your shell's `EMBEDDINGTON_HOME` or `XDG_DATA_HOME`. The installer's line has
it; in one you write by hand, put `EMBEDDINGTON_HOME=<that dir>` right before
`.venv/bin/embeddington-setup`.

### Is it running?

A scheduled update that fails does so silently: the cron daemon isn't running, macOS won't let a
background job read the folder, the computer was asleep at that time (cron skips it) or off,
nobody is logged in on a Mac's desktop or in Windows, WSL2 wasn't running while cron has its
update, or the container runtime wasn't running. So the install records each successful run, and tells you when they stop:

```bash
embeddington check
```

The `updates` row reads `last successful run 3d ago (v0.14.2)` on a healthy machine and says
how far behind you are when it isn't, along with the version you're on. What the runs printed is
in `~/embeddington-update.log`. An install that has gone more than a month without updating also
gets mentioned once through Claude — someone whose updates stopped is by definition not the
person running the installer. Nothing is reported anywhere: the record is a local file, read
locally, and removed by `embeddington-setup --uninstall`.

If you'd rather run the data-only piece by hand for some reason — diffs and the keyword
index, no container/config/venv changes — `embeddington-consume update` is still there for a
single-release install; see [configuration.md](configuration.md#flags) for its flags. It
won't touch an install that holds releases ([EMB-97](troubleshooting.md#emb-97)).

## Auto-updates on your platform

Each platform has a wrinkle worth knowing:

- **Linux:** if the wizard warned that no cron daemon was detected, start it —
  `sudo service cron start` (or `sudo systemctl enable --now cron`), then the 06:00 job
  fires.
- **macOS:** there is nothing to start. macOS blocks background jobs from some folders, so if
  you installed embeddington **under `~/Documents`, `~/Desktop`, `~/Downloads`, or iCloud
  Drive**, the nightly `cd` into it can be blocked and the update does nothing. Install
  somewhere like `~/embeddington` or `~/code/embeddington`. The installer warns before cloning
  into one of those folders, and on every run if you are already in one; if that is you,
  [move the folder](#moving-the-install-folder), and until then update by hand. A Mac may also
  see `crontab` itself refused: grant your terminal app **Full Disk Access** (System Settings →
  Privacy & Security) and try again. Where an administrator doesn't allow it, see
  [EMB-62](troubleshooting.md#emb-62).
- **WSL2:** Windows' Task Scheduler runs the update while you are logged in to Windows, and is
  told to run a missed one as soon as it can ([more](#on-wsl2)). The container runtime has to
  start by itself. For Docker Desktop, turn on **Start Docker Desktop when you sign in to your
  computer** in its settings, under **General**. Docker Engine inside WSL2 needs `systemd=true`
  under `[boot]` in `/etc/wsl.conf`, and once `sudo systemctl enable docker`. If WSL2 can't
  start Windows programs, cron runs it: then WSL2 has to be running at that time, with
  `systemd=true` under `[boot]` in `/etc/wsl.conf` to start cron. Without that, run
  `embeddington update` by hand when you want fresh data.
- **Everywhere:** the nightly update gives a container runtime that is still starting ten minutes.
  If it doesn't answer by then, the run ends with [EMB-21](troubleshooting.md#emb-21), and the
  next one is the next night's.

## Moving the install folder

embeddington runs from any folder, and you can move it later:

1. Move the folder: `mv ~/embeddington ~/tools/`, or drag it in Finder.
2. Run the [one-line installer](../README.md#takin-er-easy-install) again. It says the old folder is
   gone and asks where it is now. Type the new folder.

The installer then points Claude Code, the daily job and the `embeddington` command at the new
folder, and opens the app. Until you run it, those three still look in the old folder and don't
work. On WSL2 it does the same for Claude Code on Windows. If you use Claude Desktop, it also
prints the command that points Desktop there. Start a
new Claude Code session afterwards, since an open one keeps the old path.

Your graph stays where it is, in the container runtime's own volumes, so it isn't downloaded
again. Your update records and saved choices stay in
[the state directory](configuration.md#the-state-directory).

In a script, name the new folder yourself:

```bash
curl -fsSL https://raw.githubusercontent.com/whiffernet/embeddington/main/install.sh | EMBEDDINGTON_INSTALL_DIR=~/tools/embeddington bash -s -- --yes
```

## Re-baselines

Most runs are tiny — just the newer diffs. The exception is a **re-baseline**: the publisher
compacts a feed's history and cuts a new baseline.

On an install that holds releases, the update doesn't restore it on its own. It reports that
release as needing a re-add, applies nothing to it, and proposes adding it again: a fresh
download of that one release, which replaces what your stores hold of it and leaves the other
releases as they are. The proposal waits in `embeddington pending` for `embeddington approve`;
until then the release keeps the data it has.

A single-release install restores the new baseline in its next update, a full restore — it
**drops and recreates** the local Qdrant collection from the baseline's manifest config,
streams every point back in, then restores the Arango dump on top (several minutes; the same
few-hundred-MB download as any other baseline). That's expected, not an error.

> _"This aggression will not stand, man."_ — your old chunks, overruled. A baseline is a
> complete statement of the corpus, not a suggestion.

A baseline restore **replaces** your local collection rather than merging into it — anything
already stored is cleared first. Merging would leave the previous generation sitting alongside
the new one, two copies of every document, and nobody wants that in their rug.

## When a release's data is gone or incomplete

Every update of an install that holds releases looks whether your stores still hold something
of each one. When Qdrant or ArangoDB has nothing of a release, for example because its volume was
removed, the update tells you. If you started it, at a terminal or with **Update now** in the
app, it downloads that release again, and so does a **Repair**. Your other releases stay as
they are.

The same goes for a release whose last add stopped part way, such as a download like that one
when the disk filled up: it is incomplete until it is added again. A release whose last drop
stopped is incomplete too, but there an update only tells you. Drop it again, or add it again to
keep it.

The nightly update downloads nothing for them, and neither does one that a script or Claude Code
runs. It counts as failed with [EMB-44](troubleshooting.md#emb-44), and leaves adding the
release again in `embeddington pending`. `embeddington status`, `embeddington check`,
`embeddington releases list` and the app name the release too, with what to do. A store that
doesn't answer isn't taken for an empty one.

## What it prints

`embeddington update` ends with a receipt. On an install that holds releases, it gives one
line per release; a release that failed gets its error card after the receipt:

```
  Data:     228,111 vectors · 512,463 entities
  Releases: brazil: applied 2 update(s) (follows the current release)
            australia: already current (pinned)
            zurich: already current (pinned)
  Stack, index, and settings already current.
```

A release can also read `added`, `its data was gone or incomplete, so it was downloaded
again`, `incomplete, so it needs adding again`, `no longer offered` or `failed`.

The single-release updater, `embeddington-consume update`, prints its own summary. Its
**first run** (or the first run after a new baseline is cut) restores the whole graph:

```
Embeddington update complete.
  Action:  restored full baseline (baseline-2026-12)
  Loaded:  77,488 vectors · 393,448 entities · 700,408 edges
  Version: 08d5adb69e2906e0d6c498db7e06a864fd422ffb
  Diffs:   0 applied on top of the baseline
```

**Later runs** apply only what changed, and say so when there's nothing to do:

```
Embeddington update complete.
  Action:  applied 3 incremental update(s)
  Version: 9f2a1c7e0b4d8a6f3e5c1b9d7a2f4e6c8b0d3a5f
```

```
Embeddington update complete.
  Action:  no changes — already the latest
  Version: 9f2a1c7e0b4d8a6f3e5c1b9d7a2f4e6c8b0d3a5f
```

A baseline restore reporting `Diffs: 0` is a **success**, not a no-op — it means the baseline
it just loaded was already current. Nothing more to fetch, man.

## How updating works

> _"The word you're looking for is 'Yes.'"_

- The release index (`releases.json` on the `releases` GitHub release) lists every release
  on offer and the GitHub release that holds its feed (`feed-<name>`). Each feed's
  **manifest** lists its current baseline and an ordered, SHA-chained list of diffs; the
  single-release feed's manifest is on the `diffs` release. The install tracks a local
  **cursor** per release (the last point it applied).
- On each run it computes the shortest path to current: apply the contiguous diffs after the
  cursor. With no usable cursor, the single-release updater restores the latest baseline, and
  a release is proposed for adding again ([re-baselines](#re-baselines)).
- Every download is checksum-verified, every write is keyed (upsert/delete by id), and the
  cursor only advances after a diff fully applies — so an interrupted diff-apply run resumes
  cleanly at the next diff. An interrupted baseline download restarts that one asset from
  zero (it streams to disk, so it won't eat your RAM doing it). This aggression toward data
  loss will not stand.
- Adding a release, and a full single-release baseline restore, also fill the MCP server's
  lexical search index (`chunk_text`) as part of the import, so hybrid retrieval is ready the
  moment it finishes rather than on your first query; every update finishes any of it left
  undone. The restore prints its own status line (`chunk_text index: ready`); if
  you ever restore a Qdrant snapshot by hand outside `embeddington-consume`, re-run it
  standalone with `embeddington-consume ensure-index`.
