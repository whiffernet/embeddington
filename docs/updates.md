# Staying current

> _"Strikes and gutters, ups and downs."_

Your graph already landed during install — the wizard restored the baseline and verified it,
so there's nothing to import by hand. This page is about **keeping it current** afterward.
The short version is in the [README](../README.md#roll-it-forward-staying-current).

## Update or Repair

Re-running the one-liner on a box that already has embeddington opens a short menu:

- **Update** — the routine path. Pulls the latest, brings your local stack up to the
  current config (re-syncing dependencies only if they changed), applies data diffs, and
  keeps the keyword search index complete. Everything it does is safe to run as often as
  you like; when nothing changed, it's a quick no-op. Your data stays live throughout.
- **Repair** — the bigger hammer. Use it when search returns nothing or a container
  won't start: it re-verifies every step and rebuilds whatever's broken. If the embedder
  image needs rebuilding that can take 10–20 minutes; if everything's actually healthy
  it finishes fast.

**Coming from an older version?** The simplest way to move to this one is to re-run the
one-line installer and choose **Update**. The installer pulls the new code, reinstalls, and
then runs the new wizard, so one run does everything: an install that already uses the MCP
server gets its own `.mcp-venv` (and an existing `embeddington-local` registration is
repointed at it), and the `embeddington` command is put in place. A plain
`embeddington-setup` → Update, or the nightly job, also works, but that run is still the
previous version's code: Claude keeps working, because the in-clone `.mcp.json` falls back to
the old `.venv`, and the _next_ update finishes the move and adds the `embeddington` command.
From then on, `embeddington update` does the same job from any directory.

After a code update your data works immediately; to load new Claude search-tool code,
reopen Claude Desktop (Claude Code picks it up on its next run).

## The daily job

**The installer offers to schedule it.** During install (and on **Repair**) the wizard asks
_"Set up daily auto-updates at 06:00?"_ — say yes and it writes the crontab entry
idempotently (`embeddington-setup --uninstall` removes it). **The wizard's receipt prints the
line for your own install**, with the right path already filled in from where it found
`docker`; copy it from there. To write one by hand:

```bash
# crontab -e   — update daily at 06:00
0 6 * * * PATH=/usr/local/bin:$PATH; cd $HOME/embeddington && set -a && . consumer/.env && set +a && .venv/bin/embeddington-setup --yes >> $HOME/embeddington-update.log 2>&1
```

It runs the same unattended **Update**, so a box that rebooted or had its container runtime
die overnight self-heals at 06:00 rather than sitting there stale. The `cd` is what makes
the relative `consumer/.env` resolve, which is where `ARANGO_ROOT_PASSWORD` comes from.

**That `PATH=` is not optional.** cron runs with roughly `/usr/bin:/bin`, and on macOS every
container runtime lives outside it — Docker Desktop in `/usr/local/bin`, OrbStack in
`~/.orbstack/bin`, Colima via Homebrew in `/opt/homebrew/bin`. Without it the nightly job
finds no `docker` and fails every night into a log nobody reads. `dirname "$(command -v
docker)"` prints yours. Linux mostly gets away without it, since `/usr/bin/docker` is
already on cron's path.

**How to tell whether any of that is actually happening.** Every way a scheduled update can
fail is silent — the cron daemon isn't running, macOS won't let a background job read the
folder, the laptop was asleep at 06:00 (cron skips; it does not catch up), the WSL2 distro
was shut down. So the install records each successful run, and tells you when they stop:

```bash
embeddington check
```

The `updates` row reads `last successful run 3d ago (v0.14.2)` on a healthy machine and says
how far behind you are when it isn't, along with the version you're on. An install that has
gone more than a month without updating also gets mentioned once through Claude — someone
whose updates stopped is by definition not the person running the installer. Nothing is
reported anywhere: the record is a local file, read locally, and removed by
`embeddington-setup --uninstall`.

If you'd rather run the data-only piece by hand for some reason — diffs and the keyword
index, no container/config/venv changes — `embeddington-consume update` is still there; see
[configuration.md](configuration.md#flags) for its flags.

## Auto-updates on your platform

The daily cron job is a plain crontab entry. On a normal Linux box with cron running it
just works. Each platform has a wrinkle worth knowing:

- **Linux:** if the wizard warned that no cron daemon was detected, start it —
  `sudo service cron start` (or `sudo systemctl enable --now cron`), then the 06:00 job
  fires.
- **macOS:** cron starts itself the first time a crontab exists, so the "no cron daemon
  detected" warning right after enabling is usually just a timing blip — the job will
  still run. Two real caveats: (1) if `crontab` fails to write, grant your terminal app
  **Full Disk Access** (System Settings → Privacy & Security) and re-run; (2) cron jobs
  inherit macOS privacy limits, so if you installed embeddington **under `~/Documents`,
  `~/Desktop`, `~/Downloads`, or iCloud Drive**, the nightly `cd` into it can be blocked
  and the update silently does nothing — install somewhere like `~/embeddington` or
  `~/code/embeddington` to avoid this. The installer now warns before cloning into one of
  those folders, and warns again on every run if you are already installed in one; if that
  is you, the fix is to move the clone (or grant Full Disk Access to the program that runs
  the update) — until then, treat updates as something you run by hand.
- **WSL2:** a crontab entry only fires while the distro is running, and WSL2 shuts the
  distro down when idle and does not launch it at boot. For reliable 06:00 updates you
  need `systemd=true` in `/etc/wsl.conf` **and** something keeping the distro alive (e.g.
  a Windows Task Scheduler job that runs `wsl.exe`). Without that, prefer running
  `embeddington update` by hand when you want fresh data.

## Re-baselines

Most runs are tiny — just the newer diffs. The exception is a **re-baseline**: after the
publisher compacts history, the next update does a full restore — it **drops and recreates**
the local Qdrant collection from the baseline's manifest config, streams every point back in,
then restores the Arango dump on top (several minutes; the same few-hundred-MB download as any
other baseline). That's expected, not an error.

> _"This aggression will not stand, man."_ — your old chunks, overruled. A baseline is a
> complete statement of the corpus, not a suggestion.

A baseline restore **replaces** your local collection rather than merging into it — anything
already stored is cleared first. Merging would leave the previous generation sitting alongside
the new one, two copies of every document, and nobody wants that in their rug.

## What it prints

**First run** (or the first run after a new baseline is cut) restores the
whole graph:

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

- A **manifest** on the `diffs` release lists the current baseline and an ordered,
  SHA-chained list of diffs. The CLI tracks a local **cursor** (the last point it applied).
- On each run it computes the shortest path to current: restore the latest baseline if it
  has no usable cursor, otherwise apply the contiguous diffs after its cursor.
- Every download is checksum-verified, every write is keyed (upsert/delete by id), and the
  cursor only advances after a diff fully applies — so an interrupted diff-apply run resumes
  cleanly at the next diff. An interrupted baseline download restarts that one asset from
  zero (it streams to disk, so it won't eat your RAM doing it). This aggression toward data
  loss will not stand.
- A full baseline restore also warms the MCP server's lexical search index (`chunk_text`)
  as part of the import, so hybrid retrieval is ready the moment the restore finishes rather
  than on your first query. It prints its own status line (`chunk_text index: ready`); if
  you ever restore a Qdrant snapshot by hand outside `embeddington-consume`, re-run it
  standalone with `embeddington-consume ensure-index`.
