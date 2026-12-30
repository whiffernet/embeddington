# Install or upgrade embeddington for someone

For an AI assistant with a shell on that person's computer. embeddington puts a searchable graph of the
ServiceNow docs there, in containers, and connects it to Claude. It runs on macOS, Linux and Windows (run
everything inside WSL2). Take the steps in order. Every command here prints one JSON document on stdout and
the rest on stderr. An `error` in a document means that it failed: go to step 10.

## 1. Is it installed already?

```bash
embeddington status --json
~/.local/bin/embeddington status --json
```

Try the second if the shell can't find the first. If it finds neither, go to step 2. If one answers,
`version` says what is installed and `install_path` where; to upgrade it, go to step 9. If `run.state` is
`running`, an install or upgrade is going on: follow it from step 5, with the command that answered.

## 2. Make a plan

```bash
curl -fsSL https://raw.githubusercontent.com/whiffernet/embeddington/main/install.sh | bash -s -- --plan --json
```

This changes nothing but its own cache, `~/.cache/embeddington`. `findings` is what it found, each with a
`label` and a `value`. Tell the person about each one whose `ok` is `false`: it blocks the install or hurts
it. `actions` is what the install will do. `questions` is step 3.

## 3. Ask the person, and write down the answers

Put every question to the person; in Claude Code, use your question tool. Show the `prompt` and the
`options` in their order, each `label` with its `reason`: the recommended one comes first. Pass on what an
answer costs: `releases` gives each download and the disk space. Never take a `default` without asking.
Three also take the person's own words: `install_dir` (a full path), `releases` (names with commas between
them) and `updates_time` (24-hour, like 07:30). Then write one JSON object to `~/embeddington-answers.json`:
the `id` of each question the plan asked, with the `value` they chose. Keep it until the install is done:

```json
{"runtime": "use", "releases": "brazil,zurich", "claude_code": "yes", "updates": "on", "updates_time": "06:00"}
```

## 4. Start it

```bash
curl -fsSL https://raw.githubusercontent.com/whiffernet/embeddington/main/install.sh | bash -s -- --answers ~/embeddington-answers.json --background
```

Give this command the longest time limit you have (ten minutes in Claude Code). It fetches the code and sets
up Python, a minute or two and longer on a slow computer; then it leaves the install running and prints a
`run-started` document. If it is cut off, run the same command again, which is safe. If your tool moved it to
the background instead, let it finish. If `already_running` is `true`, another run was going and your answers
were not used: follow that run to its end, then start yours again.

## 5. Look at how it is going

Run the command in `check_with`, exactly as given, about once a minute. Make each look a short command of its
own; never wait inside one long command. Under `run`, `state` is `running`, `finished` or `stopped`; `step` is
where it is, `number` of `of`; `last_line` is the last thing it said.

The long steps are `stack` (gets the containers and the search model) and `graph` (gets the releases and loads
them). A first install takes half an hour or so, and much longer on a slow computer. A step can be quiet for
many minutes with nothing wrong. There is no percentage. Tell the person now and then which step it is on.

Until the install is done, call embeddington by the full path in `check_with`; this page writes it as
`FOLDER/.venv/bin/embeddington`. After that, use `embeddington`, or the full path where that isn't found.

## 6. Read the result

`stopped`: the run ended before it could finish, for example because the computer was turned off. Give the
command that started it again, with the same answers. `finished`: read `run.result`. Its `receipt` is what
the run did, line by line: read it back in plain words. The `exit_code`:

- `0`: done.
- `3`: something waits for the person (step 7). A good install usually ends like this. If `run.step` is
  `receipt`, the install is done. If not, it stopped to wait: the person does what the receipt asks, then you
  run the command from step 4 again.
- `1`: something failed. `errors` has a card for each problem (step 10).

## 7. Hand over what waits

`embeddington pending --json` lists it: each change under `pending` has an `id`, a `why` and a `preview` with
a `title` and `steps`. It can be a container app to install, a company certificate, daily updates or a line in
the shell profile. Tell the person what each one does, then say, with its real id:

> This needs your OK. In your own terminal, open `embeddington` and look at Pending, or run
> `embeddington approve ID`. It shows what will change and asks you.

If the install isn't done or `embeddington` isn't found, name only `FOLDER/.venv/bin/embeddington approve ID`.
Approving takes a person at a terminal. That is a guardrail against accidents, not a security boundary: you
could get around it. Don't.

## 8. Prove that it works

Run `embeddington check --json`. `healthy` is `true` when all is well; if not, tell the person the `detail` of
each of the `rows` whose `ok` is `false`. If they connected Claude Code, tell them where to find it: open a new
Claude Code session and type `/mcp`, and `embeddington-local` is in the list.

## 9. Upgrade

Run `embeddington update --background --json` and follow it from step 5. Afterwards, tell the person which
`version` they had and have now, and to open a new Claude session. If the command ends with exit code `2`, this
version is too old for `--background`: take steps 2 to 6 instead, and answer the plan's `mode` with `update`.

## 10. When something fails

An error card has a `code`, a `summary` of what happened and the `fix`: read that out in plain words.
`fix_command` is the command for it, if there is one; `evidence` has the `command` that failed and the end of
its output. Don't repeat a command in the hope of another result unless the card says to. `anchor` leads to
more about it, in https://raw.githubusercontent.com/whiffernet/embeddington/main/docs/troubleshooting.md

If that doesn't help, `embeddington bundle --no-copy --json` writes a file to `path` with versions, settings,
status, recent errors and logs. Secrets are masked, but the person should look through it before sharing it.

## Never

- Delete or overwrite data: no `embeddington uninstall`, `--really-delete-data` or `--force-baseline`.
- Approve for the person, or answer a question about a certificate for them. Don't fake a terminal to do it,
  with `script`, `expect` or a pseudo-terminal.
- Edit `consumer/.env`, or show what is in it: it holds the passwords.
- Change the settings of a container app without asking.
