# Troubleshooting

> _"This is a very complicated case. A lotta ins, a lotta outs."_

Every installer *failure* prints an `[EMB-nn]` code with a fix line already attached.
Find yours below for the full story. If you are reporting a problem, run `embeddington
bundle` and hand the file it writes to your own Claude, or attach it to an issue: passwords,
tokens and keys are masked, and your home folder and account name are hidden (the other
verbs are in [commands.md](commands.md)). The run log is shorter, and the first section says
where it is, but it still shows your home folder's path. In [the app](app.md), an error on the
**Errors** tab has a **Repair** button when a repair can fix it.

Back to the [README](../README.md).

---

## The run log

Every command the wizard runs — and the error from any that fails — is appended to
`~/.local/share/embeddington/run.log` (or `$EMBEDDINGTON_HOME/run.log`). So is the
Python environment bootstrap from `install.sh`, so a failed install and a failed run
land in one place. Each run opens with the revision it is about to run and whether the
code update succeeded, so the log answers "which version was this?" without anyone
having to ask:

```
=== embeddington run 2026-09-03T14:17:07-0700 ===
2026-09-03T14:17:07-0700  clone /Users/you/embeddington at v0.12.6 — code update: ok
```

A `code update: failed` there means the clone could not fast-forward and the run used
older code than you were expecting — `git -C <clone> status` shows what is in the way. The nightly update job writes there too, which is usually the only
way to find out that it has been failing quietly. It's trimmed to its last megabyte
each run, so it won't grow on you.

It lives outside the clone deliberately: reinstalling is the first thing people try, and
a log that a re-clone destroys is a log that is never there when you need it.

No installer command carries a password on its command line, and the generated ArangoDB
root password never leaves `consumer/.env`. A password or token inside a URL, like one in
a `PIP_INDEX_URL`, is masked before anything is recorded, as long as the masking can tell
it from the rest of the URL: a password must not hold a space or an `@` with a `/`
somewhere after it, a password longer than 256 characters must not hold `://` or start
with `//`, and a user name or token must not hold a `/`. Percent-encode those characters
(`%20`, `%40`, `%2F`, `%3A`), as URLs expect anyway, or look the file over before you send
it. The lines `install.sh` writes itself, such as the environment bootstrap, count those
256 in bytes, not characters: an accented letter is usually two bytes, and many other
characters three or four, so there such a password can show while still under 256
characters. **If you're reporting a problem, this is the file to send.**


### `SchemaVersionError: manifest schema major 4 exceeds supported 3; re-baseline`

> _"You're out of your element."_ — your client, politely, about a manifest it doesn't speak.

Your install predates the schema-4 release and the published manifest is now 4.0.0. **This is
the update refusing to run rather than applying a baseline it does not understand** — a
deliberate stop, not corruption. Nothing local is damaged, man.

The trailing number is whichever major *your* install speaks, so you may see `exceeds
supported 1` or `2` instead. The fix is the same either way — the ordinary update, which
pulls the newer code and then applies the baseline:

```bash
# run from: your clone
embeddington-setup --yes
```

Each major is a gate on a change an older client would get silently wrong:

- **Schema 3** is where baseline restores became **replace** rather than merge. A pre-3
  client applying a 3.0.0 baseline would have merged it into the existing collection,
  leaving two generations of every document.
- **Schema 4** is the move to KG schema **v3** — the graph now lives in `entities_v3` /
  `relationships_v3`, and the baseline entry names which generation it holds in a
  `kg_schema` field. A pre-4 client has no notion of that field, so it cannot name the
  collections the baseline actually contains: it would report a successful update while its
  MCP went on reading the v2 collections it already had. Serving yesterday's graph and
  calling it today's is worse than refusing, which is why the gate is here.

### "Claude shows embeddington's tools but says the stack isn't answering"

This is limited mode, and it means the wiring is fine. embeddington's search runs on a local
stack (the vector store, the graph database and the embedding service, in containers). If
that stack is stopped when Claude starts the server, the server doesn't fail. It stays up,
still lists its tools, and answers each call with a plain message naming the fix. It is on
only for installs the installer wired itself (it sets `EMBEDDINGTON_LIMITED_MODE=1`).

**Fix:** start the stack, from any terminal:

```bash
embeddington start
```

If the container runtime itself isn't running, start that first (or let `embeddington start`
try). You do **not** need to restart Claude. The server re-checks at most once every 20
seconds (`EMBEDDINGTON_LIMITED_REPROBE_SECONDS`, kept between 15 and 30), so a running
Claude recovers on the first question asked about 20 to 30 seconds after the stack is up.

**Claude on Windows, after a break?** WSL2 had stopped, and the databases are still starting. Ask
again after about half a minute. With a container runtime inside Linux they start by themselves, so
you don't need the `embeddington start` from the message. Docker Desktop and Rancher Desktop have to
be open in Windows. If it still says so after a few minutes, run `embeddington status` in your Linux
terminal. [Why, and how to keep it running](configuration.md#wsl2-stops-when-nothing-uses-it).

To see what is down, run `embeddington status`: it shows Docker, then Qdrant, Arango and
embed each as up or down, whether the graph is populated, and arrow lines with the next
command to run. Ask Claude to call `embeddington_status` for the same picture from inside
the chat. If `embeddington` isn't found, your shell can't see `~/.local/bin`: run the
one-line installer again, choose **Repair** and say yes to the PATH offer.

**If it says the stack answered, but it can't use it**, waiting and `embeddington start`
won't help: a service refused the login, or something else is answering at its address. The
message quotes what came back, and `embeddington_status` lists that service as `error`. Run
`embeddington check` to see which part is wrong.

### "I installed it, but I don't see embeddington in Claude"

**Look under `/mcp`, in a new session.** embeddington is an MCP server, not a plugin: Claude
Code lists it under **`/mcp`** as `embeddington-local`, and never under `/plugin`. A session
that was already open during the install doesn't know about it, so quit that one and run
`claude` again. To try it, ask: _"What does embeddington_status say?"_

**Not there?** Ask Claude Code what it has on file, from any folder:

```bash
claude mcp get embeddington-local
```

| What it says | What to do |
| --- | --- |
| `Status: ✔ Connected` | It works. Start a new `claude` session and type `/mcp`. |
| `Status: ✘ Failed to connect` | It's registered, but the server won't start. `embeddington check` names the reason; see **EMB-52**. |
| `Status: - Not checked (folder not trusted…)` | It's registered. Claude Code only tries a server from a folder you've trusted: run `claude` in that folder, accept, and ask again. |
| `No MCP server named "embeddington-local"` | It isn't registered. Run `embeddington-setup --repair` and say yes to Claude, or register it by hand (step 6 of [the manual install](manual-install.md)). |
| `command not found` | This terminal can't find Claude Code. The installer connects only a Claude Code it can find, so fix that first, then run `embeddington-setup --repair`. |

**`embeddington status` says it's registered, and your Claude Code still doesn't list it?**
Status names the settings file it asked about, normally `~/.claude.json`. Claude Code picks
that file by the home folder it starts with, or by `CLAUDE_CONFIG_DIR`. If status shows a
full path instead, embeddington is registered there, and a Claude Code that starts with
different settings can't see it. Run `embeddington-setup --repair` from a terminal set up
the way you normally run `claude`.

**In the clone's own folder** you'll see a second entry, `embeddington`, from the `.mcp.json`
this repo ships. It works only there, and Claude Code asks before it uses it. If `claude mcp
list` says `Pending approval`, run `claude` there and accept, or run
`claude mcp reset-project-choices` to be asked again.

**Claude on Windows, with embeddington in WSL2,** needs an entry of its own, and so does Claude Code
inside Linux. `embeddington status` in your Linux terminal has a line for each. Not registered? Run
`embeddington-setup --repair` there and say yes to it. In Claude Desktop on Windows, look in Settings >
Developer, and after a change quit it completely, also its icon next to the clock.

**Claude Desktop on a Mac** has no `/mcp`. Look in Settings > Extensions, or in Settings >
Developer if the installer used the config file. Not there? Run `embeddington-setup
--desktop`, then quit Desktop fully (Cmd+Q) and open it again. If it's there but never
connects, see [EMB-55](#emb-55).

### "embeddington doesn't start since an update stopped halfway"

The next update [finishes it by itself](updates.md#when-an-update-stopped-halfway), unless the
file that was cut off is one that `embeddington` needs to start. Then every command ends in a
Python error, such as `SyntaxError`, and git has to do it. First settle what stopped the update,
such as a full disk. Then run these in the install folder:

```bash
git stash push -u
git fetch
git merge --ff-only --no-overwrite-ignore FETCH_HEAD
```

If the last one names a file of yours that is in the way, move that out of the way and run it
again. (`git pull` would delete a file that git ignores, without a word.) If it says
`Already up to date.` although you had switched to another branch or version, run
`git switch main` and then the last two again. Then run the installer again. It brings the rest
up to date.

The first command puts everything that differs from the installed version into git's stash: what
the update left there, and also your own edits and the files you added. (What git ignores, such as
your settings, stays where it is.) So don't put it all back with `git stash pop`. Take only what
is yours, by name:

```bash
git stash show --include-untracked --name-only
git restore --source='stash@{0}' -- FILE     # a file that you edited
git restore --source='stash@{0}^3' -- FILE   # a file that you added
```

An edited file comes back as it was, without what the new version changed in it. If the first
command names a file `index.lock`, see [here](updates.md#when-an-update-stopped-halfway).

<a id="claude-on-windows-left"></a>
### "I removed the Linux system, and Claude on Windows still has embeddington"

`embeddington uninstall` in WSL2 takes its entries out of Claude on Windows. `wsl --unregister`
deletes the Linux system and doesn't know about them, so they stay and lead nowhere. You can remove
them in Windows:

- **Claude Code:** open Command Prompt and look first, as another Linux system may have an
  embeddington too: `claude mcp get embeddington-local` shows after `-d` which system the entry is
  for. If it is the one you removed, run `claude mcp remove embeddington-local -s user`.
- **Claude Desktop:** quit it completely, also its icon next to the clock. Press Windows+R, enter
  `%APPDATA%\Claude` and open `claude_desktop_config.json` in Notepad. If you installed Claude Desktop
  from the Microsoft Store and the file isn't there, look in `%LOCALAPPDATA%\Packages`, in the folder
  that starts with `Claude_`, under `LocalCache\Roaming\Claude`. Inside `"mcpServers"`, delete
  the `"embeddington-local"` entry if it names the system you removed, and leave the rest as it is.
  If that leaves a comma right before a `}`, delete the comma too. Then open Claude Desktop again.

The same works when the uninstall says that Claude on Windows may still have `embeddington-local`.

If you removed the system without an uninstall, a task can be left in Windows too:
[how to delete it](#emb-62).

### "Another computer can't connect to my embeddington any more"

The databases now answer only the computer they run on. They used to answer every computer on
your network, with no login on Qdrant. If you do use them from another computer, run
`embeddington settings set stack.network_access on` on the one that has embeddington, or use
an SSH tunnel: [who can connect](configuration.md#who-can-connect) has both. Either way the
other computer also needs [Qdrant's key](#qdrant-401).

<a id="qdrant-401"></a>
### "Must provide an API key" (Qdrant, HTTP 401)

Qdrant asks for a key now. It's the `QDRANT__SERVICE__API_KEY` line in `consumer/.env`, and
embeddington and Claude read it there by themselves. Your own scripts, Qdrant's dashboard and
other computers need it from you:
[the key and the password](configuration.md#the-key-and-the-password).

If **embeddington itself** says Qdrant refuses the key, the running Qdrant was started with
another one, usually because the line was changed by hand. Run `embeddington start`: it starts
Qdrant with the key in the file, and your data stays.

### "I moved the folder, and now nothing finds embeddington"

Run the one-line installer again and tell it where the folder is now
([the steps](updates.md#moving-the-install-folder)). Claude, the daily job and the
`embeddington` command all hold the folder's full path, and the installer updates all three.

<a id="arango-401"></a>
### "Every Arango call gets HTTP 401"

The graph database is running, but it refuses the password in `consumer/.env`. Updates,
imports and Claude's graph tools all use that password, so every one of them gets an
HTTP 401. `embeddington check` says so on its `stores` row. When the shell you run it from
exports an `ARANGO_ROOT_PASSWORD` that differs from the file's, the row names that export
as the likely cause:

```text
✗ stores  Arango refused consumer/.env's password (HTTP 401). This shell exports a
          different ARANGO_ROOT_PASSWORD, which may have set the store's password when
          the store was first created. Fix: set ARANGO_ROOT_PASSWORD in consumer/.env
          to that same value, or unset the export and recreate the store, which
          deletes its data
```

Without such an export the row says only that the store's password doesn't match
`consumer/.env`. The row never shows a password: `check` compares the two values and keeps
only whether they match. `embeddington check --json` carries the same row.

**Why it happens.** Arango sets its root password once, when it creates its store, and
keeps it after that. Until the fix for issue 193, the compose file filled the password in
from the environment, and there a variable exported in your shell beats `consumer/.env`.
A store first created from such a shell got the exported value. The compose file now hands
Arango the password from `consumer/.env` only, so a new store never picks up an export,
but a store created before keeps the password it got. Editing `consumer/.env` after the
store exists gives the same 401, since the store never learns the new value.

**Fix, keeping your data:** set `ARANGO_ROOT_PASSWORD` in `consumer/.env` to the password
the store was created with. With an export, that's the value your shell exports (look for
the `ARANGO_ROOT_PASSWORD` line in your shell profile). Then run `embeddington check`
again.

**Fix, starting over:** this **deletes your stores' data** (the graph and the search
index), and the next install downloads it again. Remove the export from your shell and
your shell profile, run `embeddington uninstall` and let it delete the data, then install
again. The uninstall can't look inside the stores either, since it logs in with the same
password, so it shows EMB-61 first; it still offers to delete the data. The new store gets
the password from the new install's `consumer/.env`. Removing the export matters even then:
`embeddington-consume`, the manual install's updater, reads the password from the
environment.

<a id="emb-10"></a>
### EMB-10 — no interactive terminal

`install.sh` ran with no terminal to ask its questions in (piped from another program,
or started by an agent), and nothing told it what to do instead. Rather than fail, it
prints this and stops with exit code 2:

```text
No terminal here, so I can't ask you anything. Pick one:

  See what I'd do (changes nothing):
    curl -fsSL https://raw.githubusercontent.com/whiffernet/embeddington/main/install.sh | bash -s -- --plan --json

  Install with the recommended answers:
    curl -fsSL https://raw.githubusercontent.com/whiffernet/embeddington/main/install.sh | bash -s -- --yes

  AI assistants: https://raw.githubusercontent.com/whiffernet/embeddington/main/docs/agents.md
```

Run one of those commands, or run the installer from a real terminal. `EMBEDDINGTON_YES=1`
works the same as `--yes`. After `--plan --json`, you can put your answers to its
questions in a JSON file and install with them: put `--answers FILE` where
`--plan --json` was. With `--plan --json` or `--answers`, the normal output is exactly
one JSON document: the plan or the result. If the installer stops before it gets that
far, the document is an `error` with the same code, message, fix and link that it prints
on the error output.

<a id="emb-11"></a>
### EMB-11 — git missing

`git` isn't on `PATH`. Install it (`xcode-select --install` on macOS; `apt`/`dnf
install git` on Linux), then re-run.

<a id="emb-12"></a>
### EMB-12 — python too old or missing

No `python3.13`, `python3.12`, or `python3` on `PATH` resolves to 3.12+, and the
installer couldn't fetch one either. On a machine without Python 3.12+, it downloads
[uv](https://docs.astral.sh/uv/) from astral.sh and has uv install Python 3.12: uv goes
in `~/.local/bin` and the Python in uv's own folder, and no shell profile is changed
(with `--plan`, both go in its cache instead: `~/.cache/embeddington`, or
`$XDG_CACHE_HOME/embeddington` when that is set). That needs your network to reach
astral.sh, and github.com, where uv downloads Python from.

Install Python 3.12+ yourself (python.org, `brew install python@3.12`, or your distro),
or check your network to astral.sh, then re-run.

<a id="emb-13"></a>
### EMB-13 — can't reach the repo

`git ls-remote` against the clone URL failed — no network, or a proxy is in the way.
Check your connection, then re-run.

`embeddington news` and the app's **What's new** give this code too, when git couldn't ask the
repository your clone came from, or got no answer in 30 seconds. On a network that re-signs
HTTPS, git may not trust the certificate. What git said is in the card's details: in the app, or
with `embeddington errors --json` after the command.

<a id="emb-14"></a>
### EMB-14 — venv/pip bootstrap failed

Three distinct causes share this code, and `install.sh` tells you which: the
`python3-venv` package is missing (`sudo apt install python3-venv`, or
`python3.12-venv`, then re-run); a `pip install` step failed (the last 20 lines print
above the error, and the whole thing is in the run log — fix what it complains about,
then re-run); or
the clone is stale and `embeddington-setup` never landed (`cd` into the install dir,
`git stash push -u && git fetch && git merge --ff-only --no-overwrite-ignore FETCH_HEAD`, then
re-run). Your own edits and the files you added are then in git's stash:
[how to get them back](#embeddington-doesnt-start-since-an-update-stopped-halfway).

<a id="emb-15"></a>
### EMB-15 — not enough disk

There is less free disk than an install needs to start: 3 GB (12+ recommended), or 15 GB (35+
recommended) for a first install on a Mac, where the container runtime's virtual disk grows
well past the size of the data
([why](configuration.md#how-much-room-youll-need-storage)). The message gives your numbers.
Free up that much, then re-run.

<a id="windows-drive"></a>
**On WSL2, "on the Windows drive"** means that the drive in Windows that holds your Linux system
has less free than Linux shows. Linux sees a virtual disk, which can look far bigger than the room
that is left for it. Free up space in Windows. Space freed inside Linux doesn't go back to Windows
by itself. To hand it back, run `wsl --terminate <system>` in PowerShell, which stops that Linux
system and everything in it, and then `wsl --manage <system> --compact`. `wsl --list` shows the
name to put for `<system>`. If WSL doesn't know `--compact`, `wsl --update` brings a newer one.
WSL refuses it while the system runs. If something starts it again, such as a terminal, an editor
or Docker Desktop's WSL integration, close that first. Docker Desktop keeps its own data in
another virtual disk, which this command doesn't shrink.

<a id="emb-16"></a>
### EMB-16 — install dir isn't empty and isn't a clone

The install directory exists, has files in it, and isn't an embeddington git clone —
`install.sh` won't overwrite something it doesn't recognize. Pick a different location
(`EMBEDDINGTON_INSTALL_DIR=...`), or move that directory aside.

<a id="emb-20"></a>
### EMB-20 — container runtime install declined

No container runtime was found and every offer to install one was turned down (or, in
`--yes` mode, there was no one to ask — unattended mode never installs a container runtime
because it can't consent on your behalf). Install OrbStack, Colima, Docker Desktop, or
Docker Engine yourself, then re-run — or run interactively without `EMBEDDINGTON_YES` so the
wizard can offer.

**"The docker command is missing"** means that Docker Engine is here without the command that talks
to it. Starting the engine doesn't help then. The install that is offered brings the command.

<a id="emb-21"></a>
### EMB-21 — container runtime not reachable

The runtime's daemon didn't answer within the wait window: two minutes, or ten in the nightly
update. Start it manually (OrbStack/Docker Desktop, `colima start`, or
`sudo systemctl start docker`), then re-run.

**On Linux and WSL2, "Docker is running, but it refuses your user"** is something else: your user
isn't in the `docker` group yet, which is normal on a fresh install. Add it with
`sudo usermod -aG docker $USER`; the wizard offers that too. The group counts only after you log
out and back in, or run `newgrp docker` for that one terminal. A program that is open already, such
as an AI assistant, has to be started again too. Then re-run. Know what you grant: whoever is in that
group can do anything on the computer, as with `sudo`.

**On WSL2 with Docker Desktop or Rancher Desktop**, the runtime is on Windows, so nothing you start
inside WSL2 helps. Open it on Windows, and check under its settings that WSL integration is on for
your distribution.

**"No container runtime was found behind it"** means that the `docker` command is here, or a
context that a removed runtime left behind, and the runtime isn't. The wizard and the install plan
offer to install one. If you have one in an unusual place, start it and re-run.

**"docker uses ..."** with another runtime that "is here" means that you need no install.
Your runtime may even be running; docker asks somewhere else. The message gives the
`docker context use` line for it. If `DOCKER_HOST` or `DOCKER_CONTEXT` is set, it beats that line:
unset it first, also in the file where your shell sets it, and re-run in a new terminal.

**"Something here points to one"** means that nothing answered, and that it can't be told whether you
still have a runtime. The message names the sign: a docker context, `DOCKER_HOST`, a rootless Docker,
Podman, the socket or service file of Docker Engine, or a folder or command of Docker Desktop or
Rancher Desktop. If you have it, start it and re-run. If not, install one: the install plan offers
that as the other choice. A command is named only for what was found on your computer.

**With Podman**, docker has to ask Podman's socket. Start that socket, and set `DOCKER_HOST` to its
address if docker isn't set to it yet. The system's socket of Podman lets only root in; your user has
a socket of its own.

`embeddington status`, `logs` and `metrics` say the same about each of these as the installer does.
When docker's answer doesn't tell which it is, they only say that the runtime didn't answer.

The error now carries what the client was actually doing — the socket it dialed, the
active docker context, and the other contexts you have configured:

```
  dialed: unix:///Users/you/.docker/run/docker.sock
  context: desktop-linux (active)
  also configured: default, orbstack
  docker said: Cannot connect to the Docker daemon. Is the docker daemon running?
```

**If your runtime is plainly running and you still see this, read the context line.**
Migrating from Docker Desktop to OrbStack (or Colima, or Rancher) leaves the old
context selected, so the client keeps dialing a socket nothing owns any more while
your actual daemon sits there healthy. `docker context use orbstack` — or whichever
one the error lists — fixes it. A `DOCKER_HOST` exported in your shell profile beats
the context entirely, and is reported on its own line when set.

<a id="emb-22"></a>
### EMB-22 — manual runtime install required

The wizard can't finish this install path for you — no Homebrew to install OrbStack
with, an OrbStack brew install that failed, Colima's three-step manual setup, or
Docker Desktop (a GUI download it can't script). Follow the printed steps or install
a runtime yourself, then re-run.

**"The docker command is missing"** on a Mac with Colima: Colima doesn't bring the `docker` command.
The first of the printed steps installs it with Homebrew. Without Homebrew, install that first, or
use OrbStack or Docker Desktop, which bring the command.

**"The app isn't in your Applications folder"**: Homebrew still counts OrbStack as installed after
you dragged it to the Trash, so it installs nothing. Put the app back, or run
`brew reinstall --cask --force orbstack`. Then open OrbStack and re-run.

<a id="emb-23"></a>
### EMB-23 — automatic container runtime install failed or unsupported

Either the `docker compose` v2 plugin is missing after an otherwise-working container
runtime install, the Linux distro wasn't recognized so the wizard wouldn't guess a package
manager, or the recognized distro's package install command failed. Install Docker Engine +
the compose plugin per
[docs.docker.com/engine/install](https://docs.docker.com/engine/install/), then re-run.

<a id="emb-24"></a>
### EMB-24 — port already taken

Something that isn't this install answers on a port `consumer/docker-compose.yml` needs
(6333 and 6334 for Qdrant, 8529 for ArangoDB, 8100 for the search model). It is usually a
tunnel to another server (`ssh -L 6333:...`), or another project's container. Close it, then
run the same thing again. `lsof -i :6333` shows what holds a port; on a Mac, the container
runtime holds the ports of its containers.

The installer asks the container runtime whether its own containers are the ones running, and
right before an install, an update or a release change writes anything, it checks that the
Qdrant on `localhost` is the one in its own container. On a Mac a tunnel can sit in front of
that container while both are running. Nothing is written to a database that isn't yours.

If it says it **couldn't check** that what is on the port is this install's, the container
runtime didn't answer, or the server on that port was too slow to. If the containers are still
starting, wait a minute. Otherwise start the runtime, check that `docker compose ps` answers in
`consumer/`, close any tunnel on that port, and run the same thing again. `embeddington releases list` still works meanwhile, without counts,
and an uninstall with `--yes` keeps the data volumes.

If the first checks say they **couldn't ask docker whether it's this install's**, the
container runtime wasn't running yet. The install goes on, and the check before the first
write still applies.

<a id="emb-31"></a>
### EMB-31 — docker compose up failed

Either `docker compose up -d --build` exited non-zero (the error prints just above),
or Qdrant/ArangoDB didn't answer within the store timeout. Fix what compose
complained about (ports, disk, daemon) — or check `docker compose ps` and
`docker compose logs` in `consumer/` — then re-run; it picks up where it left off.

You don't have to catch it live. When compose fails, the service states and the last
100 lines of container output are written to the run log, so a container that started
and then died leaves its reason behind — the low-RAM case where arango won't stay up
being the common one. **That's the file to send if you want a hand.** (An *image build*
failure is the exception: it happens before any container exists, so only the terminal
output above has it.)

**Not the same as `unknown`.** If `embeddington-setup --check` reports the containers (or
`embed`) as **`unknown — Docker isn't answering`**, that is not this error: the daemon never
replied, so nothing could be asked about the containers at all. Start your container runtime
— open OrbStack/Docker Desktop, `colima start`, or `sudo systemctl start docker` — and
re-run the check. The containers may well be fine underneath.

<a id="emb-32"></a>
### EMB-32 — embed service didn't come up

If the message says it **keeps stopping**, the container started and failed five times while
the installer waited. Its last words are shown with the message; fix what they complain
about, then re-run.

If it says the containers have only a few GB of memory, that is the likely reason: the search
model alone takes about 2.3 GB, and the system ends it without a word when there is no room.
On a Mac the containers share a virtual machine's memory, not the Mac's. Colima makes one with
2 GB unless told otherwise: `colima stop`, then `colima start --cpu 4 --memory 8`. OrbStack and
Docker Desktop have it in their settings.

Otherwise the `embed` service's first build downloads ~2 GB of model weights, and that
stalled or failed past the embed timeout. Run `docker compose logs embed` in `consumer/` to
see why; a plain retry (`docker compose up -d --build`) resumes a dropped download
cleanly.

<a id="emb-33"></a>
### EMB-33 — no usable ArangoDB password, or Qdrant refuses its key

**If it says Qdrant refuses the key**, delete the `QDRANT__SERVICE__API_KEY` line from
`consumer/.env` and run `embeddington start`. That makes a new key, and your data stays. If it
says so again, something else answers on port 6333, such as a tunnel to another server: close
it first. Everything below is about the password.

`consumer/.env` either doesn't exist, or exists but its `ARANGO_ROOT_PASSWORD` is
empty or still the placeholder `change-me`. Re-run the installer to generate one, or
open the file and set `ARANGO_ROOT_PASSWORD` to any non-empty value yourself.

Install, update, `embeddington start` and a memory-cap change all check this before they
bring the stack up, so compose never runs without a password. A `docker compose up` you
run by hand with such a file starts an arango container that stops before Arango starts,
so no store is created, and its log (`docker compose logs arango`) says why:

```text
embeddington: ARANGO_ROOT_PASSWORD is empty or unset in consumer/.env; set it, then run docker compose up -d again
```

The container keeps restarting until you do.

**If it says the file can't be read**, it's there, but either it isn't UTF-8 text (an
editor saved it in another encoding: open it and save it as UTF-8) or your user may not open
it. Don't delete it: it may hold the only copy of the password your graph database was
created with.

<a id="emb-34"></a>
### EMB-34 — nothing installed here yet

You ran `embeddington update` or `embeddington start`, but this machine has no finished
install (no `consumer/.env`, or the data cursor is missing). Run `embeddington-setup` to
install first; once it finishes, `embeddington update` and `embeddington start` work.

<a id="emb-35"></a>
### EMB-35 — couldn't stop the stack

Docker didn't stop the embeddington containers when asked. Check that Docker is running
(`docker ps`), then run `docker compose stop` in `consumer/` and read what it says. Your
data stays in its volumes either way.

<a id="emb-36"></a>
### EMB-36 — the network re-signs HTTPS, so the model can't download

Your network opens secure traffic and signs it again with its own certificate. Company
networks do this, and so does some security software. Your computer trusts that
certificate; the container that runs the search model doesn't, so it refuses the download.
In `docker compose logs embed` it reads `CERTIFICATE_VERIFY_FAILED`.

- **Trust the certificate in that one container.** The installer looks through the
  certificates an administrator added to this computer, finds the one that signs this
  network's traffic, shows you its name and asks. In the app, or in an unattended run, it
  waits for you to approve it. Say yes only if you know the name as your company's or your
  security software's: whoever holds that certificate can read and change what the
  container downloads. To ask for it yourself: `embeddington propose company-certificate`,
  then `embeddington approve` with the id it prints.
- **Or go round it:** connect the computer to another network, such as a phone hotspot, and
  re-run the installer. With one release that downloads about 3 GB. The model is kept in a
  volume, so afterwards your usual network is fine. A start there takes about a minute
  longer, because the service asks for a newer model first and gives up. This doesn't help
  when security software on the computer does it on every network.

The certificate is saved as `consumer/embed/ca/company.pem`, which git ignores. To stop
trusting it, delete that file and run `docker compose up -d --build` in `consumer/`. If your
company moves to a new certificate, the installer offers the new one.

There is no switch to turn certificate checks off, and there won't be one: they are what
tells you the model really came from where it says.

<a id="emb-37"></a>
### EMB-37 — no certificate found for this network

The installer looked for the certificate this network signs secure traffic with
([EMB-36](#emb-36)) and has none to offer. It looks where administrators put them: the
System keychain on a Mac, and `/usr/local/share/ca-certificates`,
`/etc/pki/ca-trust/source/anchors` or `/etc/ca-certificates/trust-source/anchors` on Linux.
On WSL2 it can't see the certificates Windows has.

Ask your IT team for the network's **root certificate as a PEM file** (text that starts with
`BEGIN CERTIFICATE`), then run
`embeddington propose company-certificate file=/path/to/it.pem` and approve it. If the
message says `huggingface.co` couldn't be reached, that is a connection problem: fix that
first.

<a id="emb-38"></a>
### EMB-38 — your own edits keep new code out

You edited files in the install folder that the new version changes too. git won't overwrite
your edits, so no update can bring new code until they are out of the way. Your data is still
updated.

The update leaves a change waiting for you that sets just these edits aside. Run the
`embeddington approve` command from the message: it lists the files before you say yes. Then run
`embeddington update`. Your other edits stay in effect, and files that git doesn't track are
never touched.

If the new version needs the place of a file that you added, staged or have git ignore, the update
names that file and leaves nothing waiting. Move it out of the way yourself, then update again.

The edits go into git's stash. `git stash pop`, run in the install folder, puts them back. It
takes the newest entry: if you have stashed something since, `git stash list` shows which is which.
If the update changed the same lines, git marks both versions in the file and keeps the entry. Edit
the file, then run `git add` on it: until you do, no update can bring new code.

If you say no (`embeddington reject`), updates don't ask again while the same edits are in the
way. To set them aside later, run `embeddington propose edits-aside`.

**You edited nothing?** An update that stopped halfway, on a full disk for example, leaves changed
files too. The next one [finishes it by itself](updates.md#when-an-update-stopped-halfway). Only
when the very first file was cut off does it look like an edit: set it aside, nothing is lost.

<a id="emb-39"></a>
### EMB-39 — the containers belong to another copy

embeddington is on this computer twice, and the message names the other folder. All copies share
one set of containers and one set of data. Started from here, the containers would get this
folder's password and key, and the other copy would be locked out. So nothing was started.

Before you delete either folder, keep its `consumer/.env`. ArangoDB only takes the password that your
data was first stored with, and that file can be the only place that has it.

**The other one works?** Use it, and delete the folder you just tried by hand. Don't run its
uninstall, which removes the containers you use. To have embeddington in this folder instead, delete
it, then [move the other one here](updates.md#moving-the-install-folder).

**The other one doesn't work?** Then this folder may be the right one: usually it's the older one, also
if you moved it since. Run `docker compose down` in the other folder's `consumer/`. That removes the
containers and keeps the data (never add `-v`, which deletes it). Then run the installer for the
right folder:

```bash
curl -fsSL https://raw.githubusercontent.com/whiffernet/embeddington/main/install.sh | EMBEDDINGTON_INSTALL_DIR=~/embeddington bash
```

`embeddington check` shows whether you picked the right one: if not, its `stores` row says that
ArangoDB refused the password. Then do the same with the other folder.

A folder that is gone never causes this, and one on a drive that isn't connected counts as gone. If
its password went with it, see [Every Arango call gets HTTP 401](#arango-401).

<a id="emb-41"></a>
### EMB-41 — download failed (network)

A baseline or diff download hit a network error. Check your connection and re-run —
downloads resume/retry cleanly. If the message is about a certificate, the network re-signs
secure traffic ([EMB-36](#emb-36)): use another network, or point `SSL_CERT_FILE` at a file
holding the public certificates plus your company's.

<a id="emb-42"></a>
### EMB-42 — asset checksum mismatch

A downloaded asset failed checksum verification. Re-run — a corrupted download
re-fetches cleanly. If it repeats, open an issue.

<a id="emb-43"></a>
### EMB-43 — populated store with no cursor

The stores already hold data and no cursor was found, so the updater refuses to
guess whether a full re-restore is safe (this is the same guard `embeddington-consume
update` exits `3` for). If the store is healthy, copy your old cursor into the state
dir (see [the state directory](configuration.md#the-state-directory)); to deliberately re-restore everything, re-run with
`--force-baseline`.

If only the nightly run stops here and you set `EMBEDDINGTON_HOME` or `XDG_DATA_HOME`, the
nightly job doesn't know where your state directory is. Re-run the one-line installer in
your own terminal and choose Update, or run `embeddington update` twice (the first run may
only bring the newer code). Don't use `--force-baseline` for this.

<a id="emb-44"></a>
### EMB-44 — a store is empty, or a release is gone or incomplete

After import, a real query against Qdrant and ArangoDB found at least one store
empty or unqueryable, or found nothing of a release this install holds, or an add or a drop of
a release stopped part way. The message says which.

**The data of a release is gone, or its last add didn't finish.** Its data was removed outside
embeddington, for example with the container runtime's volumes, or the add was interrupted and
the release is incomplete. Choose **Repair** in the app or in the menu of
`embeddington-setup`, or run `embeddington update` in a terminal. Either downloads that release
again and leaves your other releases as they are. The nightly update doesn't, because of the
size: it counts as failed, and leaves adding the release again in `embeddington pending` for
`embeddington approve`. If getting it back fails too, the card has the code of what stopped it,
and the next Repair tries again.

**The last drop of a release didn't finish.** Part of its data may be left. Drop it again with
`embeddington releases drop NAME`, or keep it by adding it again with
`embeddington releases add NAME`. A Repair leaves that choice to you.

When the release feed no longer offers that release, its data can't be downloaded again. Drop it
with `embeddington releases drop NAME`. If it is the only release this install holds, add another
one first ([EMB-47](#emb-47)).

**A store can't be queried.** Give the containers a few seconds to settle and re-run
`embeddington-setup --check`. If it persists, check `docker compose logs` in `consumer/`.

**A single-release install is empty.** Run the installer again. If that doesn't help, run
`embeddington-consume update --force-baseline` for a clean restore. An install that holds
releases refuses that command ([EMB-97](#emb-97)).

<a id="emb-45"></a>
### EMB-45 — updater error

The updater hit something other than a network, checksum, or guard failure (a chain
gap, a schema version mismatch, ...). Re-run the installer; if it repeats, run
`embeddington-consume update` directly for the full error. On an install that holds
per-release data (a fresh install, or one moved with `embeddington releases migrate`), run
`embeddington update` instead: `embeddington-consume update` only updates the
single-release feed, and refuses such an install (EMB-97).

From an `embeddington releases` command (an add, a drop or a migrate), EMB-45 means the
release feed couldn't be used (a chain gap, a manifest it can't read, a schema it doesn't
support) or a step that reads or writes your stores failed; the message says which. Run
the same `embeddington releases` command again. If it fails the same way, run
`embeddington bundle` and attach the file it writes to an issue.

<a id="emb-46"></a>
### EMB-46 — no such release

The release index doesn't offer a release by that name, or this install doesn't hold it.
The message says which. `embeddington releases list` shows what this install holds and
what it can add; use a name from there.

You get it too when you drop a release an interrupted install still has to add, but an add
of it already began and left part of its data in your stores. The next run finishes that
add first, because nothing else can be added beside its data, so taking it off the list
can't stop it. Let the next run finish it (or run `embeddington releases add <name>`), then
drop it.

<a id="emb-47"></a>
### EMB-47 — that's the only release this install holds

Dropping it would leave nothing to search, so nothing was changed. Add another release
first (`embeddington releases add <name>`), then drop this one.

<a id="emb-48"></a>
### EMB-48 — a release failed a check

Adding, updating or dropping a release checks the data before and after every step. One
of those checks failed, and the message names it. Nothing half-done was kept: a failed
add removes what it staged, and a failed drop puts everything back from its journal (the
message says whether that went through). Run the same command again; if it fails the same
way, run `embeddington bundle` and open an issue with the file it writes.

A drop that put things back keeps its journal, renamed
`drop-NAME-<time>-rolled-back.jsonl.zst`, in `releases/backups/` under your
[state directory](configuration.md#the-state-directory). Nothing deletes it for you, not
even a later drop: it is the copy to recover from if the rollback was incomplete (the
message says so, in capitals). `embeddington releases list` and `embeddington status` show
it with its size. Once the release looks right in `embeddington releases list`, or you
have added it again, delete the file by hand. The message names only the file;
`embeddington releases list` (under "Kept on disk") and `embeddington status` give its full
path, so `rm` that path.

<a id="emb-49"></a>
### EMB-49 — this install holds the single-release corpus

An install made before per-release feeds holds one corpus with no release tags, so
releases can't be added, dropped or chosen beside it. Move it to per-release feeds first:
`embeddington releases migrate`. It shows what it will back up, remove and download before
it changes anything, and `embeddington releases migrate --undo` puts the old install back
while its backup is kept. The single-release feed stops updating on a set day
([which, and how the move works](updates.md#moving-off-the-single-release-feed)).

<a id="emb-51"></a>
### EMB-51 — MCP dependency install failed

`pip install -r mcp/requirements.txt` failed while wiring up Claude — the graph
itself is unaffected and fully usable without it. The server has its own environment,
`.mcp-venv`, separate from the installer's `.venv`. The message gives the command to run by
hand to see why, with this install's own paths, so it works from any folder. It is this one,
run from your embeddington folder:

```bash
# run from: repo root
.mcp-venv/bin/python -m pip install -r mcp/requirements.txt
```

If `.mcp-venv` doesn't exist yet, create it first with `.venv/bin/python -m venv .mcp-venv`.

After an update that moves an older install's server to its own environment, this is a warning only,
shown and kept in the same places as one of [EMB-52](#emb-52).
Once the cause is gone, `embeddington-setup --repair` finishes the job. Until then
`embeddington check` shows `.mcp.json` in red, saying that the server's packages aren't
installed in `.mcp-venv`.

<a id="emb-52"></a>
### EMB-52 — the MCP server didn't start or answer when probed

The installer starts the server once to prove it works, instead of assuming it does:
after wiring Claude, and again after every update (a real MCP handshake, the same
conversation a client has). This code means that check failed, and the message names which
cause it was: the server's `.mcp-venv` is missing or incomplete, its dependencies aren't
installed in it, no password is resolvable (`consumer/.env` is missing or empty and
`mcp/.env` doesn't supply one), the local stack isn't answering (the stack being down, not
the wiring being wrong; a slow search model gets five minutes to wake up first), the server started but never exited when its input closed
(`timeout`), it didn't answer the MCP handshake in time (`handshake-timeout`; a stack
that is still starting can be slow, so try again once `embeddington status` shows it up),
it answered but is **missing tools** (the code and the install are out of
step, so run `embeddington-setup` → Update and reopen Claude), or it failed outright
(`failed`; the message shows the server's own words). After an update this is a warning
only and the update still counts as done. The warning is under the update's receipt, in the app too,
in `warnings` under `--json`, and with the run in `embeddington history`. Unless the cause is
the stack being down, the update also leaves your Claude Code registration exactly as it was, rather than pointing it
at a server that just failed to start.

Your knowledge graph is unaffected either way — this step only concerns querying it from
Claude. To watch the failure yourself:

```bash
# run from: repo root
.mcp-venv/bin/python mcp/server.py < /dev/null
```

A healthy server prints a startup line and exits cleanly when its input closes. Any other
outcome prints the real reason, which your client would otherwise report only as a closed
connection.

<a id="emb-53"></a>
### EMB-53 — Desktop extension couldn't be built or opened

On a Mac, the installer offers Claude Desktop a small extension and opens Desktop's own
install window for it. This code means that didn't happen: the extension file couldn't be
written, or macOS wouldn't open it. The most common cause is an organization that blocks
Claude Desktop extensions. Nothing was changed, and the installer goes straight on to the
other route: adding one entry, `embeddington-local`, to Claude Desktop's config file. It
shows you the exact change first and backs the file up before writing it.

An organization block can also show up only inside Claude Desktop's own window, after the
installer opened it: **Install is greyed out**, and hovering over it says "contact your
organization owner". Right after it opens the window, the installer tells you what to do if that happens. Press Enter to
stop waiting and answer "no" when it asks whether you clicked Install: it moves on to the
config file the same way. (Config-file entries are not blocked by this.)

<a id="emb-54"></a>
### EMB-54 — Claude Desktop's config isn't valid JSON — left untouched

Claude Desktop's config file (`~/Library/Application Support/Claude/claude_desktop_config.json`)
couldn't be read as JSON, so the installer didn't touch it. Claude Desktop itself can't
read a broken file either. Fix the file, or move it aside so Desktop starts a fresh one,
then run `embeddington-setup` again. Or add the entry the installer printed by hand,
inside `mcpServers`, and quit and reopen Claude Desktop. The installer only ever adds or
updates the `embeddington-local` entry. Every other entry keeps its values, including an
`embeddington` entry you added yourself, but the file as a whole may be re-formatted
(spacing and key layout) when it is rewritten, and a backup copy is saved first.

<a id="emb-55"></a>
### EMB-55 — Claude Desktop never connected after wiring

Claude Desktop was given the server, but it didn't connect within five minutes. (If you
pressed Enter to stop waiting, the installer asks the same question but doesn't show this
code.) If you said you clicked Install in Desktop's window, the installer leaves it at
that rather than also adding a config entry, which would register embeddington twice. If
you said you didn't, it offers the config entry instead. Desktop may need a
restart, so quit it fully (Cmd+Q) and open it again, and check in its Settings >
Extensions that embeddington is there and turned on. If the installer added the config
entry instead, the same restart applies. `embeddington status` shows when it connects.
If the installer or status can't tell which embeddington answered, that one is older, or has
been running since before an update: update it, then quit and reopen Desktop.
If it still doesn't, Claude Desktop's Settings > Developer shows the server's own error,
and this check runs the same server by hand. To be offered Claude Desktop again later, run
`embeddington-setup --desktop`.

```bash
# run from: repo root
.mcp-venv/bin/python installer/mcp_smoke.py mcp/server.py
```

<a id="emb-61"></a>
### EMB-61 — couldn't inspect store contents before deletion

Uninstall couldn't query the stores (daemon down?) before offering to delete their
volumes, so it can't prove they hold only embeddington data. This is a non-fatal
warning, not a stopper. For an inspected deletion: `cd consumer && docker compose up
-d`, then re-run the uninstall — or proceed knowing the contents are unverified.

With `--yes --really-delete-data` nobody is there to weigh that, so no data is deleted unseen.
If a database isn't running, wouldn't let embeddington look (another password than the one in
`consumer/.env`), or another server is on its port, the data volumes stay. So do the containers,
the state directory, the `embeddington` command and the clone. The nightly update and the
Claude registration are removed all the same. The message says what to put right first. Then
run `embeddington start`, wait until it runs, and run the same command again. Or run
`embeddington uninstall` without `--yes`, where you can delete the data unseen.

If it says that it **couldn't check** that what answers is this install's, your databases may
still be starting, or be slow. Wait a minute, check that `docker compose ps` answers in
`consumer/`, and run the uninstall again.

If it says that something answers on a port but your container runtime **has no volume for it**,
another runtime may be running your databases, for example the one you used before. The same
things stay then too. `docker context ls` shows which one is selected. Select the one that has your
data, and run the same command again. If what answers was never embeddington's, run
`embeddington uninstall` without `--yes`.

<a id="emb-62"></a>
### EMB-62 — the nightly schedule couldn't be changed

embeddington couldn't read or change what runs your nightly update: your crontab, on a Mac its
launchd agent, or on WSL2 its task in Windows' Task Scheduler. The message says what is scheduled
now, and the fix under it what to do. To do it by hand:

- **The crontab** (Linux, and a Mac or WSL2 still on cron): `crontab -e`, then remove or change
  the embeddington line. If a Mac won't save it, give your terminal app Full Disk Access.
- **A Mac's agent:** stop it with
  `launchctl bootout gui/$(id -u)/com.github.whiffernet.embeddington.update`, then delete
  `~/Library/LaunchAgents/com.github.whiffernet.embeddington.update.plist`, or macOS loads it
  again at your next login.
- **Windows' Task Scheduler** (WSL2): it may only be busy, so try the same command again in a few
  minutes. If that doesn't help, restart Windows. To delete the task yourself, open **Task
  Scheduler** in Windows, choose **Task Scheduler Library**, and delete the task whose name starts
  with "embeddington update" and ends in the name of this WSL distribution and your Linux user.
  Another distribution has a task of its own.
- **A Windows that always refuses**, on a computer your company manages, say: your administrator
  may not allow it. Run `embeddington update` by hand, or write
  [the crontab line](updates.md#by-hand) yourself. A new time
  for the updates changes that line, and a task made earlier may still run at its old time.
- **A Mac where nobody is logged in on the desktop** (over SSH, say): log in on the desktop,
  and run `embeddington settings set updates.enabled on` there.
- **A Mac whose administrator doesn't allow `crontab`:** embeddington can't know whether an old
  line still runs, but you may: a Mac that had no embeddington before this install has none. Run
  `embeddington settings set updates.enabled on` and approve it in your terminal. If you are
  wrong, the update runs twice every night. An unattended install never decides this for you.

<a id="emb-63"></a>
### EMB-63 — clone self-delete handoff failed

Uninstall hands off to a tiny detached script to delete the clone (so the running
Python process isn't deleting the directory it's executing from); the handoff
`execv` itself failed. Remove the clone yourself: `rm -rf <clone path>`.

<a id="emb-71"></a>
### EMB-71 — settings file unreadable

Your settings file couldn't be read, either because the file can't be opened or because
it isn't valid TOML. The message names the file and the line. Fix that line, or move the
file aside and embeddington uses its defaults. Everything else keeps working in the
meantime, and the file is never rewritten for you.

<a id="emb-72"></a>
### EMB-72 — that setting or change isn't available here

The name you gave isn't a setting or a change embeddington knows, it's one you can only
read, or the value isn't allowed for it. The message lists what is available. Check the
spelling and try again.

For a container runtime it can also say that it is installed already. Installing it again
wouldn't help: the message says what it needs before it answers, such as opening OrbStack once.

<a id="emb-73"></a>
### EMB-73 — answers don't match the plan

The answers you supplied don't fit the install plan: one answers a question the plan
doesn't have, one isn't a choice the plan offers, one is the wrong kind of value, or the
install folder named isn't the embeddington folder you ran it from. The message names the
question. An answer about Claude or your PATH where that isn't asked is no error: it is left
out. A question you leave out takes the plan's default answer. Look at the plan
again with `embeddington install --plan` and answer only what it asks.

The one-line installer also stops here when the answers file or the install folder starts
with `~name/`, another user's home. It expands `~` only to your own home: write the full
path, or start it with `~/`.

<a id="emb-74"></a>
### EMB-74 — debug bundle couldn't be written

The file with your diagnostics couldn't be saved, usually because the disk is full or the
`bundles/` folder in your state directory isn't writable. Free some space or make that
folder writable, then run `embeddington bundle` again.

<a id="emb-81"></a>
### EMB-81 — no waiting change with that id

There's no change waiting for approval with the id you gave. It may already have been
approved or rejected, or the id has a typo. List what's waiting, then use an id from
that list.

<a id="emb-82"></a>
### EMB-82 — an approved change failed

You approved a change, and afterwards it wasn't in place. Either making it failed part way, or
it was made and embeddington can't see it yet. The message says what went wrong, or what the
change reported: fix that, then ask for the change again. If it says "Already done", the change
is already in place and there is nothing to do.

<a id="emb-91"></a>
### EMB-91 — not enough free disk for that release

A release is downloaded, then staged and merged, and both need room at once. The message
gives how much is needed and how much is free. Free at least the difference on the disk
that holds your state folder (see [the state directory](configuration.md#the-state-directory)),
then run the same command again. Nothing was changed.

On WSL2, when less is free on the Windows drive than Linux shows, that is the number you see:
[free it in Windows](#windows-drive).

On a Mac, the first release asks for about five times its listed size, because the container
runtime's virtual disk grows that much while it loads.

If the message says instead that the disk filled up, or most likely did, a write failed part
way through: a store reported an error with almost no disk left. Free some space and run the
same command again; that release starts over, and any other you hold is left alone.

Every add checks this before it downloads anything: one you run, one a fresh install, a
migrate or an update makes. A drop doesn't check. It needs room for its journal (Australia's
measured about 650 MB; the preview's figure is a cautious upper bound, about twice that). If
the disk fills while the journal is being written, the drop stops before it removes
anything, deletes its half-written journal, and shows this code with "the disk filled up
while writing the drop's journal". Free some space on the disk that holds your state
folder, then run the same command again. A `.part` journal file is left behind only when a
drop is killed part way; the next drop deletes it.

<a id="emb-92"></a>
### EMB-92 — your release state file is damaged

`releases/state.json` in your state folder records which releases your stores hold, and
it can't be read. Nothing was changed. Leave the file as it is (it is the only record of
what your stores hold), run `embeddington bundle`, and open an issue with the file it
writes.

<a id="emb-93"></a>
### EMB-93 — the change finished, but the search defaults weren't updated

The add, drop or other release change itself went through, but writing the small files
that tell searches which release to use failed afterwards (a full disk, say). Until they
are written again, searches can still use the old default release. The message names the
command that writes them again (`embeddington releases default <your default>`); the next
`embeddington update` writes them too.

<a id="emb-94"></a>
### EMB-94 — another change is running

Only one change to your releases runs at a time: an update, an add, a drop or a migrate
holds the install while it runs. Nothing was changed. Wait for the other one to finish,
then run the same command again.

It can also mean that an install or update is running in the background. The app,
`embeddington approve` and `embeddington uninstall` change nothing beside one.
`embeddington status` says how it is going, and `embeddington stop --background` stops it.

An install, update or repair in another terminal, in the app or from the nightly schedule counts
from its first question to its end, and a second one doesn't start beside it. Wait until it has
ended, or stop it with Ctrl-C in its terminal. One that was killed blocks nothing.

From `install.sh` it means that another one has been downloading and setting up embeddington for
over 15 minutes. Of two installers started together, only one does that, and the other waits for it.
Wait until it is done, or stop it with Ctrl-C in its terminal, then re-run. The one that waits also
stops with this code when its wait was ended from outside.

`embeddington uninstall` also stops with this code when it can't tell whether something is
running, because the lock files in the state directory can't be read. In your own terminal it
asks whether to go on. With `--yes` it removes nothing: run it without `--yes`.

<a id="emb-95"></a>
### EMB-95 — the migrate or its undo can't run

The message says why: the install already holds releases, it was never migrated, the
migrate's backup is gone, or the backup the migrate took didn't match your stores (then
the migrate stopped before removing anything). Nothing was changed.
`embeddington releases list` shows what this install holds.

<a id="emb-96"></a>
### EMB-96 — an earlier change didn't finish

An add, a migrate or the migrate's undo stopped part way, and until it is finished
nothing else may change your releases. The message names the command that finishes it:
`embeddington releases add <name>` for an add, or `embeddington releases migrate --undo`
for an undo. A migrate is finished by running the same `embeddington releases migrate`
command that began it, with the same `--releases` if you gave one: it picks up where it
stopped, and plain `embeddington releases migrate` would add every release on offer. A
migrate that stopped can also be undone instead of finished.

Finished it with fewer releases than it began with? A release whose add was cut off part
way can then leave part of its data in your stores. Searches never use it by name, and
`embeddington releases list` says "Not held, but an add of it stopped part way and may
have left partial data". `embeddington releases add NAME` clears it and adds the release
properly.

<a id="emb-97"></a>
### EMB-97 — this install holds per-release data

The install holds per-release data (it was installed with per-release feeds, or moved to
them with `embeddington releases migrate`), so the single-release updater
(`embeddington-consume update`) won't touch it. `embeddington update` updates each release
the install holds.

`--force-baseline` is refused on it the same way: it re-restores a single-release install.
A release whose data is gone from your stores comes back with a Repair or with
`embeddington update` in a terminal ([EMB-44](#emb-44)).
To replace one that is still there with a fresh download, drop it and add it again
(`embeddington releases drop <name>`, then `embeddington releases add <name>`). On a
one-release install, add another release first: the only release can't be dropped
([EMB-47](#emb-47)). A release the feed no longer offers can't be added again, so don't
drop it: its data is the only copy.

<a id="emb-99"></a>
### EMB-99 — something unexpected went wrong

embeddington hit a problem it doesn't have a name for. The message gives the kind of
problem (for example `RuntimeError`) and nothing else, because the details can include
private values. The full trace was printed to the error output, not the screen's normal
output, so scripts reading `--json` still get one clean answer. Run `embeddington bundle`,
then open an issue at https://github.com/whiffernet/embeddington/issues and attach the
file it writes. Passwords, tokens and keys are masked in that file, and your home folder and
account name are hidden. [Read it before you post it](commands.md#the-verbs).

From `embeddington stop --background`, it means that the run in the background hasn't stopped
yet, that it can't be told which process it is, as when an older version started it, or that
the files that say whether one is running can't be read. The message says which.
`embeddington status` says when it is over.

From `install.sh --plan --json` or `--answers`, EMB-99 means the installer stopped before
it finished, with no error of its own to name. The message gives its exit status, and
the lines above it on the error output say what went wrong.

---
