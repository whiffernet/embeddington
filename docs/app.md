# The embeddington app

The app is a terminal screen for looking after your install: what is running, what the
graph holds, when it last updated, and what is waiting for your OK. It changes nothing
by itself. Anything that would change your computer is shown to you first and happens
only when you press **Approve**.

## Opening it

Run `embeddington` with no arguments in a terminal. If your terminal can't draw the app
(or Textual isn't installed), you get the plain text version instead. Set
`EMBEDDINGTON_PLAIN=1`, or run `embeddington --plain` (or `install.sh --plain`), to ask for
the plain version on purpose. Without a terminal on both sides (a script, a pipe) you get
the short status text, as before.

Keys that work everywhere: `1` to `9` switch tabs, `t` picks a colour theme, `Ctrl+P` opens
the command palette, `Escape` closes a window, `q` quits. The window needs to be at least
80 by 24.

## The tabs

- **Home**: the whole install at a glance. `u` updates now, `c` runs a health check, `b`
  copies a debug bundle for your own Claude, `p` opens Pending.
- **Data**: what the graph holds for each release, and the disk it uses.
- **Updates**: the last run, the nightly schedule, and the run history.
- **Claude**: how Claude Code and Claude Desktop reach the server. **Test the tools** runs
  the health check and shows the server's own test. For Claude Desktop, the button
  prepares the change that connects it and shows it to you to approve.
- **Containers**: the container runtimes the installer found, the one in use, each service
  with its memory and CPU, and the latest log lines of one service. To switch container
  apps, run the installer again and pick another.
- **Paths**: the install folder and its checks, the state folder (read-only, with how it
  was found) and the data volumes. Moving the install folder isn't in the app yet.
- **Errors**: the recent error cards, newest first, with the one you pick shown in full.
  **Copy for Claude** (or `b`) copies a debug bundle.
- **Pending**: the changes waiting for you. **Review** (or Enter) shows what a change will
  do and lets you approve it, reject it or leave it for later. **Reject** opens the same
  review, so you see the change before you reject it. **Show resolved** also lists the
  ones already decided.

The **Releases** tab lists the releases this install holds and the ones you could add. **Add…**, **Drop…**, **Set default**, **Pin** and **Migrate** run the same `embeddington releases` commands; a change that needs your yes opens the review.

## Getting help

`embeddington bundle` writes one file, with secrets masked, to paste into your own Claude.
[troubleshooting.md](troubleshooting.md) has the long version of the common problems.
