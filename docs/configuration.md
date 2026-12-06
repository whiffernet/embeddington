# Configuration

> _"Or His Dudeness, or Duder, or El Duderino, if you're not into the whole brevity thing."_

Flags, pointing it at other services, the ArangoDB settings, and storage. Back to the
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

`embeddington-consume update` flags (all optional — `--repo` defaults to
`whiffernet/embeddington`; override it only if you've forked):

| Flag                | Default                   | Purpose                                                    |
| ------------------- | ------------------------- | ---------------------------------------------------------- |
| `--repo`            | `whiffernet/embeddington` | `owner/name` of this releases repo                         |
| `--cursor`          | `<state dir>/.cursor`     | Local cursor file                                          |
| `--work-dir`        | `<state dir>/work`        | Scratch dir for downloads                                  |
| `--force-baseline`  | off                       | Ignore the cursor and re-restore the full baseline (~1 GB) |
| `--qdrant-url`      | `http://localhost:6333`   | Local Qdrant                                               |
| `--collection`      | `technology`              | Qdrant collection name                                     |
| `--arango-url`      | `http://localhost:8529`   | Local ArangoDB                                             |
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

The **state directory** holds the cursor — the record of which version of the graph you have.
It resolves in this order: `$EMBEDDINGTON_HOME`, then `$XDG_DATA_HOME/embeddington`, then
`~/.local/share/embeddington`. There is one local stack per machine, so there is one cursor
per machine — which is why the working directory does not matter.

> **Careful with `$EMBEDDINGTON_HOME` / `$XDG_DATA_HOME`.** If you export either one from
> `.bashrc` (or a login profile), **cron does not inherit it** — cron starts a bare shell.
> The cron run then looks for the cursor in `~/.local/share/embeddington/`, doesn't find the
> one your interactive shell has been maintaining, and stops with the "already has N points"
> refusal (exit 3). Either set the variable inside the crontab line itself, or don't set it
> at all.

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
or half your RAM on smaller machines — the installer picks a safe value automatically and
writes it to `consumer/.env` as `ARANGO_MEMORY_CAP`). On a very small host you can lower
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

Plan for **~8.5 GB** once everything settles. Itemized:

| Component                                          | Disk    |
| -------------------------------------------------- | ------- |
| `bge-m3` model (first boot, in a volume)           | ~2.2 GB |
| `embed` service image (CPU-only torch)             | ~1.3 GB |
| Qdrant + ArangoDB engine images                    | ~0.7 GB |
| Restored graph (Qdrant ~2.4 GB + Arango ~0.9 GB)   | ~3.3 GB |
| Baseline download (transient — cleaned up for you) | ~1.0 GB |

Figure a little extra headroom during the first download — the compressed baseline and the
restored copy coexist while the restore runs, in `~/.local/share/embeddington/work/` (or
`$EMBEDDINGTON_HOME/work/` if set). That scratch is deleted once the restore succeeds, and
each nightly diff bundle is deleted once it applies, so the directory does not grow over
time. A failed download, or a diff that could not be applied, is left in place deliberately —
it is evidence, and re-running re-fetches it anyway. Plus **~6–8 GB RAM** — the embedder
alone holds ~2.3 GB once bge-m3 loads, on top of Qdrant + ArangoDB serving the full graph.

These figures track the current baseline and move with it.
