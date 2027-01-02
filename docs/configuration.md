# Configuration

> _"Or His Dudeness, or Duder, or El Duderino, if you're not into the whole brevity thing."_

Flags, who can connect, pointing it at other services, the ArangoDB settings, and storage. Back to the
[README](../README.md).

## Flags

`embeddington-setup` flags (`--check`, `--update`, `--repair`, `--uninstall` and the rest) are in
[commands.md](commands.md#embeddington-setup-flags).

`install.sh` environment variables (all optional):

| Variable                   | Default                                          | Purpose                                                                                     |
| -------------------------- | ------------------------------------------------ | ------------------------------------------------------------------------------------------- |
| `EMBEDDINGTON_YES`         | unset                                            | `1` for a fully unattended install (never installs a container runtime, never deletes data) |
| `EMBEDDINGTON_INSTALL_DIR` | remembered install, else `~/embeddington`        | Where to clone and install. Overrides the remembered location; skips the prompt             |
| `EMBEDDINGTON_CLONE_URL`   | `https://github.com/whiffernet/embeddington.git` | Clone source override (CI, forks)                                                           |
| `EMBEDDINGTON_DOCKER_BIN`  | unset                                            | Full path to your `docker` CLI, for a runtime installed somewhere the wizard doesn't look   |

`embeddington-consume update` flags, for a single-release install (all optional — `--repo`
defaults to `whiffernet/embeddington`; override it only if you've forked):

| Flag                | Default                   | Purpose                                                    |
| ------------------- | ------------------------- | ---------------------------------------------------------- |
| `--repo`            | `whiffernet/embeddington` | `owner/name` of this releases repo                         |
| `--cursor`          | `<state dir>/.cursor`     | Local cursor file                                          |
| `--work-dir`        | `<state dir>/work`        | Scratch dir for downloads                                  |
| `--force-baseline`  | off                       | Ignore the cursor and re-restore the full baseline (~1 GB) |
| `--qdrant-url`      | `http://127.0.0.1:6333`   | Local Qdrant                                               |
| `--collection`      | `technology`              | Qdrant collection name                                     |
| `--arango-url`      | `http://127.0.0.1:8529`   | Local ArangoDB                                             |
| `--arango-db`       | `technology_kg`           | Target database                                            |
| `--arango-user`     | `root`                    | ArangoDB user                                              |
| `--arango-password` | `$ARANGO_ROOT_PASSWORD`   | ArangoDB password                                          |

**Exit codes**, for anyone wrapping this in a job runner:

| Code | Meaning                                                                                                                                                                         |
| ---- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `0`  | Success (restored, applied diffs, or already up to date)                                                                                                                        |
| `1`  | Unhandled error                                                                                                                                                                 |
| `3`  | **Refused**: a baseline was needed, but the stores already hold data and no cursor was found. Nothing was downloaded. Pass `--force-baseline` if you want the ~1 GB re-restore. |

### If `docker` isn't on your PATH

**Already have a container runtime?** Its `docker` CLI is found first — before any install
is offered — even when it isn't on your `PATH`. OrbStack in particular puts its CLI in
`~/.orbstack/bin` and gets it onto `PATH` through a shell-init edit, which a non-login shell
(a VS Code integrated terminal, say) never reads. The wizard checks the usual homes, uses
whatever it finds for that run, and if yours lives somewhere unusual it asks rather than
guessing — `EMBEDDINGTON_DOCKER_BIN=/path/to/docker` skips the question entirely.

## The state directory

The **state directory** holds the cursors — the record of which version of the graph you
have. It resolves in this order: `$EMBEDDINGTON_HOME`, then `$XDG_DATA_HOME/embeddington`,
then `~/.local/share/embeddington`. There is one local stack per machine, so there is one
state directory per machine — which is why the working directory does not matter. What's in
it:

| Path                            | What it is                                                                                                                                       |
| ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| `releases/state.json`           | The releases your stores hold: each one's mode, cursor and last update, and which one searches use. Damaged? [EMB-92](troubleshooting.md#emb-92) |
| `current_release`               | The release a search uses when it doesn't name one                                                                                               |
| `newest_release`                | The newest release on offer, so Claude can say when you don't hold it                                                                            |
| `releases/offered.json`         | The releases on offer                                                                                                                            |
| `releases/install-pending.json` | The releases an interrupted fresh install still has to add; removed once all are held                                                            |
| `releases/NAME.restoring`       | Present while an add or drop of NAME runs; one left behind means it stopped part way                                                             |
| `releases/backups/`             | A migrate's backup and the drops' journals ([the verbs](commands.md#the-verbs))                                                                  |
| `install.lock`                  | Held while an update or a release change runs ([EMB-94](troubleshooting.md#emb-94))                                                              |
| `setup.lock`                    | Held while `install.sh` gets the code and sets up the Python environment ([EMB-94](troubleshooting.md#emb-94))                                   |
| `.cursor`                       | A single-release install's cursor                                                                                                                |
| `legacy_retires_on`             | On a single-release install, the day its feed stops updating, when the feed names one (otherwise it is 2027-03-10)                               |
| `work/`                         | Download scratch                                                                                                                                 |
| `settings.toml`                 | Your settings ([`embeddington settings`](commands.md#the-verbs)); mode 0600                                                                      |
| `pending/`                      | Changes waiting for `embeddington approve`                                                                                                       |
| `errors.jsonl`                  | The last 200 error cards, which `embeddington bundle` reads                                                                                      |
| `history.jsonl`                 | The last 200 installs and updates, which `embeddington history` reads; mode 0600                                                                    |
| `run.log`                       | Every command the wizard ran and what it said ([the run log](troubleshooting.md#the-run-log))                                                    |
| `last_update`                   | When this install last updated, so `status` and `check` can say when that was too long ago                                                       |
| `install_path`                  | Where this clone is, so a re-run of the one-line install finds it                                                                                |
| `mcp_clients.json`              | Which Claude apps have connected to the tools, when, and which embeddington on this computer answered                                            |
| `desktop/`                      | The Claude Desktop extension the installer builds                                                                                                |
| `declined.json`                 | The offers you said no to (a release you left out, dropped or rejected, the `PATH` line, the move off cron), so no update offers them again      |
| `desktop_offer_declined.json`   | Present once you said no to Claude Desktop on an update                                                                                          |
| `windows_claude_taken_out`      | On WSL2, present while an update repairs Claude Code's entry on Windows. If that lost the entry, until you know or have one again                |
| `bundles/`                      | The reports `embeddington bundle` writes                                                                                                         |

Every update and every release change writes `current_release`, `newest_release` and
`releases/offered.json` again; the Claude tools read them on every search. Leave these
files to embeddington: `state.json` in particular is the only record of what your stores
hold.

> **Careful with `$EMBEDDINGTON_HOME` / `$XDG_DATA_HOME`.** If you export either one from
> `.bashrc` (or a login profile), **cron does not inherit it** — cron starts a bare shell.
> So the installer writes your state directory into the nightly crontab line, as
> `EMBEDDINGTON_HOME=<dir>` right before the command. A line from before it did that, or one
> you wrote without it, looks in `~/.local/share/embeddington/` and finds neither the cursor
> nor the release state (`releases/state.json`) your interactive shell has been maintaining.
> On either kind of install it takes the single-release path and stops with the "already
> has N points" refusal (exit 3, [EMB-43](troubleshooting.md#emb-43)); nothing is changed.
> To put the line right, re-run the one-line installer in your own terminal and choose
> Update, or run `embeddington update` twice (the first run may only bring the newer code).
> On an install that holds releases, never answer that refusal with `--force-baseline`: from the
> wrong state directory it can't see your releases, and would re-restore the
> single-release baseline into your stores.
> launchd doesn't inherit your shell's variables either, so on a Mac the agent holds the state
> directory too. So does the task in Windows on WSL2.

## Who can connect

The databases answer **this computer only**: Qdrant on ports 6333 and 6334, ArangoDB on 8529
and the search model on 8100. Qdrant and ArangoDB also ask for a login. The installer made
both and keeps them in `consumer/.env`, and embeddington and Claude read them there, so
[you never type them](#the-key-and-the-password). The search model has no login.

If you use them from another computer, turn on **Let other computers connect** in the app
(Containers, under "Who can connect"), or run this on the computer that has embeddington:

```bash
embeddington settings set stack.network_access on   # off closes it again
```

It shows what will change and asks first. Then it recreates the containers, so the databases
are away for a few seconds; your data stays. Only do it on a network you trust: nothing that
goes over it is encrypted, the key and the password included. The other computer needs both;
the next section says where.

An SSH tunnel does the same without opening anything. Run it on the other computer, if that
one has no embeddington of its own using the same ports:

```bash
ssh -N -L 6333:127.0.0.1:6333 -L 8529:127.0.0.1:8529 -L 8100:127.0.0.1:8100 you@that-computer
```

- **Where it's kept:** `EMBEDDINGTON_BIND_ADDRESS` in `consumer/.env`, `127.0.0.1` for this
  computer only (also when it's missing or empty) and `0.0.0.0` for everyone. After changing
  it by hand, run `embeddington start`. Another address there cuts off embeddington's own
  tools, which use `127.0.0.1`.
- **Installed before this existed?** Every computer on your network could connect. The next
  update closes that, and `embeddington status` and the app tell you so until you choose.
- **Your own containers** on Linux count as other computers: one that reaches the databases
  through the host needs this on.
- **Docker Engine older than 28.0.0** lets computers on the same network segment reach ports
  meant for this computer only
  ([Docker's note](https://docs.docker.com/engine/network/port-publishing/)). Update it.

### The key and the password

| Database | Its line in `consumer/.env` | Another computer's `mcp/.env` calls it |
| -------- | --------------------------- | -------------------------------------- |
| Qdrant   | `QDRANT__SERVICE__API_KEY`  | `QDRANT_API_KEY`                       |
| ArangoDB | `ARANGO_ROOT_PASSWORD`      | `ARANGO_PASSWORD`                      |

- **Your own scripts** send Qdrant's key in the `api-key` header, or as `api_key=` with
  Qdrant's Python client. Qdrant's dashboard (`http://127.0.0.1:6333/dashboard`) asks for it.
- **An SSH tunnel to port 6333** needs the other computer's key too, as `QDRANT_API_KEY`.
- **Installed before Qdrant had a key?** An update makes one and says so. Your data stays, and
  a Claude session that is open picks it up by itself.
- **A new key:** delete the line, then run `embeddington start`. Don't leave it blank: Qdrant
  then refuses everybody until `embeddington start` makes one.

## WSL2 stops when nothing uses it

Windows stops a Linux system about 15 seconds after the last program that used it has ended, and
embeddington's databases stop with it. An open Claude on Windows that is connected to embeddington
counts as a use. After a break, Claude starts the Linux system again by itself, and with a container
runtime inside Linux the databases start with it. Until they answer, Claude may say that the stack
isn't answering yet and name `embeddington start`. You don't need that command here: ask again after
about half a minute. If it still says so after a few minutes, run `embeddington status` in your
Linux terminal.

On a test machine, yours may take longer: Claude Code connected after about 15 seconds, instead of
about 5 with WSL2 running. A question asked at once got "isn't answering yet", and the real answer
was there about 37 seconds after the start. The server looks for the databases at most every 20
seconds, so asking more often doesn't help.

Docker Desktop and Rancher Desktop are the exception: they run on Windows, and the databases start
only when they are open.

If you want the databases to stay up, let Windows keep the Linux system running. It then also keeps
the memory that they use. In Windows, press Windows+R, enter `notepad %UserProfile%\.wslconfig`, and
add these lines, or only the second one if there is a `[general]` already:

```ini
[general]
instanceIdleTimeout=-1
```

It counts from the next time WSL2 starts, and for every Linux system on the PC; restarting Windows
is the simplest way. After a restart of Windows nothing has started WSL2 yet, so the first question
is a slow one even with this line. Take the line out to go back. An older WSL may not know the
setting: `wsl --update` brings a newer one
([Microsoft's page](https://learn.microsoft.com/en-us/windows/wsl/wsl-config)).

## Pointing it somewhere else

Pointing the server at a different store, a scoped read-only user, or a Qdrant that needs an
API key is what `mcp/.env` is for: `cp mcp/.env.example mcp/.env` and set
what you need. It takes precedence over `consumer/.env`, and an explicit environment
variable takes precedence over both. Claude Desktop's entry gets the same resolution, which
matters because a GUI app inherits none of your shell's exports.

> _"This is a private residence, man."_ The server connects as `ARANGO_USER=root` unless you
> set another user. That's
> **your own** ArangoDB container — the one `consumer/docker-compose.yml` started, with the
> password you chose in `consumer/.env`. No shared credential ships with this repo, and
> nothing here reaches a database you don't own.

**Pointing the server at your own remote Arango instead?** `root` is fine against the local
consumer stack above — it's your container, on loopback. Point `ARANGO_URL` at a non-loopback
host with `ARANGO_USER` still `root`, though, and the server refuses to start: use a
read-only user for a remote store instead. That refusal exists to stop a remote Arango from
booting under full-admin creds by accident; if you've deliberately decided to accept the
risk, set `EMBEDDINGTON_ALLOW_REMOTE_ROOT=1`. See
**`mcp/README.md`** for the full variable table and the exact `SystemExit` text.

## The ArangoDB settings

**Arango memory:** the local database sizes its caches from a memory cap (default 4 GB,
or half the memory your containers have when that is less — the installer picks a safe value
automatically and writes it to `consumer/.env` as `ARANGO_MEMORY_CAP`). On a Mac that is the
memory of the container runtime's virtual machine, not the Mac's. On a very small host you can lower
it by hand (e.g. `ARANGO_MEMORY_CAP=1G`) and re-run Update. If the database won't stay up
after an update on a low-RAM box, that's the first knob to turn.

## The version pins

> _"This is what happens when you float your version tags."_
>
> The `docker-compose.yml` pins Qdrant to the exact version the baseline was built and
> tested against — collection config (HNSW params, distance metric) and restore behavior
> are still version-sensitive even for an export-format baseline. Don't float it to
> `:latest`.

## How much room you'll need (storage)

> _"You want a toe? I can get you a toe… with disk space. Believe me."_

Plan for **~11 GB** once everything settles with all three releases, less with fewer.
Itemized:

| Component                                                        | Disk    |
| ---------------------------------------------------------------- | ------- |
| `bge-m3` model (first boot, in a volume)                         | ~2.2 GB |
| `embed` service image (CPU-only torch)                           | ~1.3 GB |
| Qdrant + ArangoDB engine images                                  | ~0.7 GB |
| Brazil in the stores                                             | ~2.5 GB |
| Australia in the stores                                          | ~2.4 GB |
| Zurich in the stores                                             | ~2.0 GB |
| One release's download while it is added (transient, cleaned up) | ~0.6 GB |

The release figures are the estimates the wizard's picker and `embeddington releases` show.
Releases share part of their graph, so all three together take a little less than the sum.

**On a Mac, start with 35 GB free.** The container runtime there keeps everything in a
virtual disk: one file that grows with whatever is written, including what is deleted again
later, and doesn't shrink by itself. A first install with one release took 30 GB at its
fullest on an Apple silicon Mac with Colima. That is the only setup measured so far: other
runtimes may take less, and more releases will take more. The installer won't start a first
install on a Mac with less than 15 GB free, warns under 35, and checks again once the model
is in, before it loads the release. Elsewhere, and for an install that already holds data,
it stops under 3 GB and warns under 12.

Figure a little extra headroom while a release is added: its compressed download and the
copy being staged coexist until the add finishes, in `~/.local/share/embeddington/work/` (or
`$EMBEDDINGTON_HOME/work/` if set). An add checks for that room before it downloads
anything ([EMB-91](troubleshooting.md#emb-91)). That scratch is deleted once the add
succeeds, and each nightly diff bundle is deleted once it applies, so the directory does not
grow over time. A failed download, or a diff that could not be applied, is left in place
deliberately — it is evidence, and re-running re-fetches it anyway. Two things take room
for a while in `releases/backups/` under the state directory: a migrate's backup, for 14
days ([moving off the single-release feed](updates.md#moving-off-the-single-release-feed)),
and a drop's journal, until the drop checks out ([the journal](commands.md#the-verbs)).
Plus **~6–8 GB RAM** — the embedder alone holds ~2.3 GB once bge-m3 loads, on top of
Qdrant + ArangoDB serving the graph.

These figures track the published releases and move with them.
