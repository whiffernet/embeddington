---
description: "Bring the local install current and explain the receipt"
allowed-tools: Bash(.venv/bin/embeddington status --json), Bash(.venv/bin/embeddington update --background --json)
---

# Update the install

From the clone root, note the `version` there is now, then start the update:

```bash
.venv/bin/embeddington status --json
.venv/bin/embeddington update --background --json
```

The update runs on by itself and the second command returns at once. This is the same Update the
wizard runs interactively: it pulls code, re-syncs dependencies only if packaging changed, brings
container config current, applies data diffs, and keeps the keyword index complete. Every step
no-ops when it is already current, and the user's data stays queryable throughout.

Run the status command again about once a minute, each time as a short command of its own, until
`run.state` is no longer `running`. `run.step` says where it is. A first run after a long gap may
restore a full baseline, which is a large download: say so if `graph` takes long, rather than
letting the user wonder why it is taking minutes.

Then read the receipt, `run.result.receipt`, back in plain language: what actually changed, and
what it means for them. Say which `version` they had and have now. In particular:

- **"One-time upgrades applied"**: enumerate what comes under it; these are the things that only
  happen once.
- **"Claude search tools updated"**: their data works immediately, but Claude Desktop needs
  reopening to pick up new server code. Claude Code picks it up in its next session.
- **"Stack, index, and settings already current"**: only the code and the data can have changed. If
  the `version` is the same and the data, or every release, is "already current" too, nothing
  changed: say that plainly. A quiet update is the normal case and is not a failure.
- **The receipt is empty**: the update stopped before its end. `errors` says why.
- **Something is in `pending`** (`exit_code` 3): it waits for the user. They look at it in
  `embeddington`, under Pending, or run `embeddington approve ID` in their own terminal. Never
  approve it for them.
- **`run.state` is `stopped`**: the update ended before it could finish. Starting it again is safe.

If there is a card in `errors`, or an `error`, quote its `fix`; its `code` (`EMB-nn`) has an entry in
`docs/troubleshooting.md`. A line of the receipt can name such a code without a card: "see EMB-52
above" means that entry. Do not re-run the update hoping for a different result unless the card or
the entry says a retry is the fix.
