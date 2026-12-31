---
description: "Bring the local install current and explain the receipt"
allowed-tools: Bash(.venv/bin/embeddington status --json), Bash(.venv/bin/embeddington update --background --json), Bash(.venv/bin/embeddington pending --json)
---

# Update the install

From the clone root, note the `version` there is now, then start the update:

```bash
.venv/bin/embeddington status --json
.venv/bin/embeddington update --background --json
```

The update runs on by itself and the second command returns at once. If it says that
`already_running` is `true`, another run was going, and it may be an install (its `flow` says so):
follow that one to its end, then start the update again.

This is the same Update the wizard runs interactively: it pulls code, re-syncs dependencies only if
packaging changed, brings container config current, applies data diffs, and keeps the keyword index
complete. Every step no-ops when it is already current, and the user's data stays queryable
throughout.

Run the status command again about once a minute, each time as a short command of its own, until
`run.state` is no longer `running`. `run.step` says where it is. A first run after a long gap may
restore a full baseline, which is a large download: say so if `graph` takes long, rather than
letting the user wonder why it is taking minutes.

Then read the receipt, `run.result.receipt`, back in plain language: what actually changed, and
what it means for them. Say which `version` they had and have now. In particular:

- **A line begins with `git pull failed`**: the code is still the old one; only the rest was
  updated. Say so, also when all the rest is "already current", with what the line says stopped it,
  and offer to look at `git status` with them. Don't undo or stash their changes yourself.
  If the line says that their own edits keep new code out, a change that sets just those aside
  waits in Pending, unless they said no to it before: they approve it, then update again.
- **Packages couldn't be refreshed** ("Dependency re-sync failed", "Couldn't update the Claude
  server's dependencies"): the code is new and those packages are the old ones. Say so, and what the
  line says to do about it.
- **"One-time upgrades applied"**: enumerate what comes under it; these are the things that only
  happen once.
- **"Claude search tools updated"**: their data works immediately, but Claude Desktop needs
  reopening to pick up new server code. Claude Code picks it up in its next session.
- **"Stack, index, and settings already current"**: only the code and the data can have changed. If
  the `version` is the same and the data, or every release, is "already current" too, nothing
  changed: say that plainly. A quiet update is the normal case and is not a failure.
- **The receipt is empty**: the update stopped before its end. `errors` says why.
- **Something is in `pending`** (`exit_code` 3): it waits for the user. Run
  `.venv/bin/embeddington pending --json`, say what each change does, and hand over its
  `approve_with` as given, for their own terminal. Never approve it for them.
- **`run.state` is `stopped`**: the update ended before it could finish. Starting it again is safe.

If there is a card in `errors`, or an `error`, quote its `fix`; its `code` (`EMB-nn`) has an entry in
`docs/troubleshooting.md`. Do the same with a card in `warnings`: the update is done, but something
beside it is wrong. A line of the receipt can name such a code: "see EMB-52 below" means the card
there. Do not re-run the update hoping for a different result unless the card or
the entry says a retry is the fix.
