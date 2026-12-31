# The embeddington app

![The embeddington app's Home, whole: notices, the four action buttons, the local stack with its memory meters, the knowledge graph's counts, Claude, updates, run history and graph growth](images/app-home.svg)

The app is a terminal screen for looking after your install: what is running, what the
graph holds, when it last updated, and what is waiting for your OK. It changes nothing
by itself. Anything that would change your computer is shown to you first and happens
only after your yes. Everything the app does has a command that does the same
job; the list is [below](#every-screen-and-its-command).

## Opening it

Run `embeddington` with no arguments in a terminal. On an install it opens on **Home**; on a
machine with no install yet it opens on the install screens. `embeddington install` opens the
install screens too, and so does the one-line installer.

You get the plain text version instead (the same wizard as before) when any of these is true:

- you run `embeddington --plain` (or `embeddington install --plain`, or `install.sh --plain`);
- `EMBEDDINGTON_PLAIN=1` is set;
- `TERM` is empty or `dumb`;
- Textual, the library that draws the app, isn't installed or is older than 8.2. It comes
  with the `setup` extra, so a normal install has it.

Without a terminal on both sides (a script, a pipe) you get the short status text, as
before. `--yes`, `--plan` and `--answers` never open the app.

## Keys and looks

- `1` to `9` switch tabs, in the order of the list below. The tabs with something to look at
  say so: `Errors (2)`, `Pending (1)`.
- `u` updates now, `c` runs a health check and `b` copies a debug bundle for your own Claude.
  They work on Home; `u` also works on Updates and `b` on Errors. `p` opens Pending and `r`
  reads everything again.
- The bar at the bottom names these keys. When the window is too narrow for all of them, it
  leaves some out, `t` and `b` first; they work all the same, and the command palette's **Keys**
  lists every one.
- `t` picks a colour theme. `Ctrl+P` opens Textual's command palette. `Escape` closes a
  window. `q` quits; if an install is running it asks first, and **Yes** stops it.
- Everything works from the keyboard. The mouse is optional.

There are five themes: `lane-oil` (the default), `synthwave`, `pastel-pop`, `phosphor` and
`high-contrast`. They change colours only; the layout is the same. The one you pick with `t`
is saved as the `ui.theme` setting (`embeddington settings set ui.theme phosphor` does the
same) and is used next time. A built-in Textual theme picked in the command palette lasts for
that session only.

Colour is never the only sign: every state is also a word (`OK`, `HIGH`, `running`,
`not registered`), and the run history uses different shapes (`■` worked, `✕` failed, `◆`
paused for you, `□` stopped). With `NO_COLOR` set the app draws without colour.

The window needs to be at least 80 by 24. Smaller than that, the app asks you to make it
bigger and comes back as it was when you do; an install that is running keeps running.

## The install screens

On a machine with no install, the app walks you through it in four screens.

1. **What I found on this machine.** A table of checks, each with a word for its state. Red
   means it stops the install, yellow means it needs you, and a word with no colour is only a
   note: `MISSING` next to Claude Desktop doesn't hurt anything. The up and down arrows move
   through the rows, and the lines under the table say more about the one you're on. Nothing
   has changed yet, and **Next** doesn't install anything either: it shows your choices.
   **Quit** leaves.
2. **Review your choices.** One row for each question the installer has: the folder, the
   container runtime, which releases, Claude, daily updates and its time. The suggested answer
   is already picked; a container runtime you have comes before a new one, so if yours is
   closed, start it before you go on. **Change…** opens a list, or a folder picker, and
   **Install** starts. In the folder picker, a folder that already holds other files gets a
   **Use** button for the folder suggested inside it.
3. **The scoreboard.** One frame for each install step, with its state in words and the time
   it has taken, a sentence saying what the running step does, and a log of what the installer
   prints. The first install downloads a search model of about 2 GB; while it does, the log
   says so every 30 seconds, with the time so far. It does the same while a release is added,
   which can take much longer than the estimate on a slow computer. When a step needs you, the
   install pauses and says so: press **Review**, approve the change, then **Continue install**.
4. **The receipt.** What the install did, and any change left waiting for you, each with a
   **Review** button. **Open the control center** goes on to Home.

## The tabs

- **Home**: the whole install at a glance: notices (one says when an install or update is running in
  the background, and what became of it when it is over; the app starts none beside it), the local stack and its memory, the
  knowledge graph, Claude, updates, the recent runs and how the graph grew. **Update now**,
  **Health check**, **Repair** and **Copy for Claude** are its four buttons. **Repair**
  re-checks every part and fixes what is broken. Your data stays and is brought up to date, as
  in an update. It says what it will do and asks before it starts.
- **Data**: what the graph holds for each release (vectors, entities, relationships and the
  most common types), the volumes and the free disk.
- **Updates**: the last run, how fresh the data is, the run history and the daily schedule.
  You can switch daily updates on or off here and, while they are on, set their time; turning
  them on is a change you approve first. **Update now** is here too. **What's new** says which
  newer version is out and what it brings, before you update; it asks GitHub only when you press
  it. When your own edits keep new code out, it says so here and on Home, and **Review** shows
  the change that sets them aside.
- **Claude**: how Claude Code and Claude Desktop reach the server, where to look for it in
  Claude Code, a question to try first, and how to add it when it isn't registered. **Test
  the tools** runs the health check and shows its Claude rows, including the server's own
  test. If Claude Desktop is installed and not connected, a button prepares the change that
  connects it and shows it to you to approve.
- **Containers**: the container runtimes the installer found, the one in use, each service
  with its state, memory and CPU, the switch that lets other computers connect to your
  databases (off unless you turn it on), and the latest log lines of one service.
- **Paths**: the install folder and its checks, the state folder (read-only, with how it was
  found) and the data volumes. **Uninstall…** lists what embeddington has on this computer and
  removes nothing. If you go on, the app closes and your terminal asks before it removes
  anything, as `embeddington uninstall` does. If the app was still asking a database for its
  numbers, the questions start once it has answered, which can take a minute.
- **Releases**: the releases this install holds and the ones you could add, with sizes.
  **Add…**, **Drop…**, **Set default**, **Pin** and **Migrate** run the matching
  `embeddington releases` command; a change that needs your yes opens the review.
- **Errors**: the recent error cards, newest first, with the one you pick shown in full.
  **Copy for Claude** (or `b`) copies a debug bundle. Under a card that a repair can fix there
  is a **Repair** button, the same as the one on Home.
- **Pending**: the changes waiting for you. **Review** (or Enter) shows what a change will
  do and lets you approve it, reject it or leave it for later. **Reject** opens the same
  review, so you see the change before you reject it. **Show resolved** also lists the
  ones already decided.

Approving is always you pressing **Approve** in the review. The app never answers a
confirmation for you. While an install or update is running in the background, you can read a change
and reject it, but not approve it: the review says so.

## Every screen and its command

Whatever a screen shows, a command prints it, and most take `--json`
([the documents](commands.md#the---json-documents)).

| Screen          | Its command                                                                                                                                       |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| Install screens | `embeddington install` (`--plan` to look first, `--answers FILE` to answer ahead)                                                                 |
| Home            | `embeddington status`, `metrics` and `history`; `u`, `c` and `b` are `update`, `check` and `bundle`; **Repair** is `install --answer mode=repair` |
| Data            | `embeddington metrics` (`--json`)                                                                                                                 |
| Updates         | `embeddington news` and `history` (`--json`), `settings` and `settings set`, `update`                                                             |
| Claude          | `embeddington check` (`--json`) and `embeddington-setup --desktop`                                                                                |
| Containers      | `embeddington metrics`, `logs` and `settings`                                                                                                     |
| Paths           | `embeddington status` and `settings`; **Uninstall…** is `embeddington uninstall`                                                                  |
| Releases        | `embeddington releases` and its `add`, `drop`, `default`, `pin` and `migrate`                                                                     |
| Errors          | `embeddington errors` (`--json`) and `bundle`; **Repair** as on Home                                                                              |
| Pending         | `embeddington pending`, `approve ID` and `reject ID`                                                                                              |

## What the app doesn't do yet

Two things are in the command line only for now:

- moving the install folder ([the steps](updates.md#moving-the-install-folder));
- switching container apps in place (run the installer again and pick another).

## See it without installing anything

`python -m installer.tui.demo`, run from the clone with the installer's Python, opens the app
on made-up data. Nothing is installed, read or changed. `--theme NAME` picks a theme and
`--start install` opens the install screens instead of Home.

## Getting help

`embeddington bundle` writes one file, with secrets masked and your home folder and account
name hidden, to paste into your own Claude.
[troubleshooting.md](troubleshooting.md) has the long version of the common problems.
