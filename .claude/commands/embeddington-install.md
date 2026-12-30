---
description: "Install embeddington from this clone: it asks you first, then runs in the background"
allowed-tools: Bash(EMBEDDINGTON_INSTALL_DIR="$PWD" bash install.sh --plan --json), Bash(.venv/bin/embeddington status --json), Bash(.venv/bin/embeddington pending --json), Bash(.venv/bin/embeddington check --json)
---

# Install from this clone

Read `docs/agents.md` and follow its steps 1 to 8; "When something fails" and "Never" hold here too.
The user cloned the repo themselves, so this clone is the install folder. Stay in its root, and use
these commands in place of the guide's.

**Step 1.** If another folder is already installed (`install_path` isn't this one), stop and say so.
Offer to upgrade that one: a second install would get in its way.

**Step 2, the plan:**

```bash
EMBEDDINGTON_INSTALL_DIR="$PWD" bash install.sh --plan --json
```

If it asks for the `install_dir`, the answer is this folder, which is the one it offers.

**Step 4, the start:**

```bash
EMBEDDINGTON_INSTALL_DIR="$PWD" bash install.sh --answers ~/embeddington-answers.json --background
```

**After that**, call `embeddington` by its path in this clone:

- `.venv/bin/embeddington status --json` shows how it is going (what `check_with` names).
- `.venv/bin/embeddington pending --json` lists what waits for the user. Only the user can approve
  it: hand over `approve_with` as given, for their own terminal.
- `.venv/bin/embeddington check --json` proves that it works.
