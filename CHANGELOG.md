# Changelog

Every merge to `main` is released under its own git tag, so new entries stay under
"Unreleased". `embeddington status` says which version you have, `embeddington news` what is new.

## Unreleased
- **NEW: on WSL2, the installer connects Claude Code and Claude Desktop on Windows** (#215). Each is a question of its own, in the terminal, in the app and in the install plan. Nothing changes in Windows without your yes: an install with `--yes` only says how to connect them. An entry of another embeddington or another program is named, and stays unless you choose to replace it. For Claude Desktop you see the change to its settings file first. Where the installer can't do it, it shows two lines to run in Windows. `embeddington-setup --desktop` works from WSL2 too. A Claude Code that is only on Windows is no longer taken for one inside Linux: the installer registered a path for it that Windows can't start, and now it offers to replace that entry. An update, the nightly one too, and a move to another folder repair this install's entry in Claude Code on Windows when it is out of date. They never add one, and for Claude Desktop they only give you the command. `embeddington status`, `embeddington check` and the app show both. `embeddington uninstall` takes this install's entries out again: both after your yes, and with `--yes` only the one in Claude Code, with the steps for Claude Desktop. What it can't remove or look at, it says, with [what to do by hand](docs/troubleshooting.md#claude-on-windows-left). If a repair takes the old entry out and can't add the new one, they stay red until you saw an update say so, connected it again or said no to it. What an update says at night or in the background doesn't count, as it's only in a log. [How it works](docs/claude.md#claude-on-windows), and [how to keep the databases running](docs/configuration.md#wsl2-stops-when-nothing-uses-it) when Windows would stop WSL2.
- **FIX: `embeddington bundle` hides network folders and Windows names with a space** (#215). A network folder can name a person or a company, and of a Windows user folder such as `C:\Users\Anna B` only the first word was hidden. The user of another WSL2 system, where Claude on Windows points to it, is hidden too.
- **FIX: on WSL2, the free disk space is that of the Windows drive when less is free there** (#215). Linux shows its virtual disk, which can look far bigger than what is left on the drive that holds it, so an install or a release could start and then fill up Windows. The disk checks, `embeddington check`, `embeddington metrics` and the app now count the smaller of the two, and the checks say "on the Windows drive" when it is that one. [How to get room back](docs/troubleshooting.md#windows-drive).
- **FIX: on WSL2 without a container runtime, the installer recommends Docker Engine inside Linux** (#215). It called Docker Desktop on Windows the easiest path, and then offered Docker Engine. Docker Desktop still works too.
- **FIX: a healthy install no longer shows a red `mcp python`** (#171). `embeddington check` and `embeddington status` said that Claude points at another Python when the path went through a linked folder, such as a home folder that is a link.
- **FIX: `embeddington check` says that it is looking** (#171). It can take a minute, and the screen stayed empty until then.
- **FIX: the installer and the app don't ask for a PATH line that is there already** (#171). They asked, and then said that your shell profile has it.
- **FIX: the `embeddington` command finds a folder with a `"`, `$`, backquote or backslash in its name** (#171). The next install, update or repair rewrites it. A folder that has a space as well may still not work: Python's own start script can fail there.
- **FIX: Claude Desktop is optional in `embeddington status` too** (#171). Without it, status showed a red ✗ where `embeddington check` called it optional.
- **FIX: the nightly update gives a container runtime that is still starting ten minutes** (#300). It gave up after two. An update that the computer catches up on right after you log in, or after a Mac wakes, could find Docker Desktop still starting, and then there was no update until the next day. Other runs keep their two minutes. A `docker` that hangs while it starts no longer holds the nightly update up for good, and the time it takes to answer counts toward the wait in every run.
- **FIX: an update from an older version no longer breaks off halfway** (#299). Up to v0.14.63 an update went on with its old code after it had brought the new files, and the two didn't fit together: it could end with an unexpected error (a Python traceback, or EMB-99 in the app) before it updated the data. Now the new version takes over as soon as the old code loads one of the new files. It says so and starts the same command again, also in the nightly run and in the app. If yours broke off like this, the next update brings the data.
- **NEW: on WSL2, Windows runs the nightly update** (#214). WSL2 stops when nothing uses it, and the crontab line with it, so many nights had no update. Now a task in Windows' Task Scheduler starts WSL2 for it while you are logged in to Windows, and Windows is told to run a missed update as soon as it can, once you are logged in again. An install that is still on cron gets the offer to move once, in Pending; a no is kept. `embeddington status` shows `task-scheduler 06:00`, or `unknown` when Windows doesn't answer, and `embeddington uninstall` removes the task or says how to. Where Linux can't start Windows programs, cron goes on. A task you made in Windows yourself for this can go once the update is there. [On WSL2](docs/updates.md#on-wsl2).
- **FIX: an update right after the computer starts brings the new code** (#214). The databases were still loading then, and an update that nobody watches took that for a computer without an install: it brought no new code and said nothing about it. Now it waits for the databases. If they stay silent it still brings the new code, and ends with an error.
- **DOCS: one version, and who builds the search index** (#70, #71). The version is the git tag that `embeddington status` shows; `pyproject.toml` and `mcp/RESPONSE_SHAPES.md` no longer name an old one. The docs said that the MCP server builds the lexical index when it starts. The install and the updates do, and `embeddington update` repairs a missing one.
- **FIX: every update finishes the search index, also when there is no new data** (#71). On an older install, one that was cut off stayed incomplete until new data arrived.
- **FIX: an uninstall notices an install in another terminal** (#281). An install, update or repair holds a lock from its start to its end, also outside the background. Beside it, `embeddington uninstall`, `approve`, the app and a second install or update change nothing and say what is running (EMB-94).
- **FIX: an install from answers says rightly what waits for you** (#274). A step ended as "done" though its change waited in Pending: turning nightly updates back on, a new update time, turning them off, the command on your PATH and Claude Desktop's config. And a run that stopped could say in `embeddington history` that something waited when nothing did.
- **FIX: the app no longer waits for good for a program that hangs** (#271). When git, `crontab` or another program it asks never answered, a screen could stay empty until you closed the app. Now each question has a time limit, 30 seconds for most, and then the screen says what didn't answer. Settings that couldn't be read show "unknown" and not "off". When closing the app takes a moment because a database is still being asked, the terminal says so.
- **FIX: you hear about Qdrant's new key also when a run stopped** (#272). An install from before Qdrant had a key gets one, and is told once that a script or dashboard of yours needs it. When the containers couldn't start in that run, or a later step stopped the update, no run ever said so. Now the first one whose containers start does.
- **NEW: nightly updates on a Mac that doesn't allow `crontab`** (#270). embeddington couldn't look for an old line there, so it never turned them on (EMB-62). Now you can say that there is none, and macOS's own scheduler runs the update. Only a yes in your own terminal or in the app counts, never `--yes` or an answers file, and the preview says what happens if you are wrong: the update runs twice every night.
- **FIX: a second copy no longer takes over the first one's containers** (#268). With embeddington cloned twice on one computer, an install, an update or `embeddington start` from the second folder could restart the first one's containers with another password, and the first one stopped working. Now it stops before anything changes, names the other folder and says what to do. If a second copy has already done this to you, `embeddington start` from the first folder gets it back. A folder you moved or copied keeps working. [EMB-39](docs/troubleshooting.md#emb-39).
- **FIX: a release whose data is gone is noticed, and Repair brings it back** (#266). When a container runtime's volume was removed, an install could hold a release with nothing of it in the databases. Every update called it "already current", and a Repair did too or failed with the same error each time. Now **Repair**, **Update now** and `embeddington update` in a terminal download that release again and leave the others alone. The nightly update downloads nothing for it: it fails with [EMB-44](docs/troubleshooting.md#emb-44) and leaves the change in Pending. The same goes for a release whose last add stopped part way. `embeddington status`, `embeddington check`, `embeddington releases list` and the app name the release and what to do, and no longer call such an install healthy. For scripts, `embeddington status --json` has `emptied`, `incomplete`, `unfinished`, `running` and `advice` under `releases`, each held release in `embeddington releases list --json` has `emptied`, and an error card has `repair`.
- **NEW: stop an install or update that runs in the background** (#257). `embeddington stop --background` ends it the way Ctrl-C would and leaves your containers running. `embeddington status` then has the command that goes on with it.
- **FIX: the command that goes on with a stopped install works in another terminal too** (#257). It was refused with EMB-73 when that terminal had another PATH or didn't find Claude Code. An answer that isn't asked there is left out now, and the receipt says so.
- **FIX: the installer leaves a run that goes on in the background alone** (#257). Without `--background` it pulled new code and rebuilt the Python environment under that run. Now it says that a run is going, how to follow it and how to stop it.
- **FIX: the app starts nothing beside a run that goes on in the background** (#257). Home now says that one is going and which step it is on, and what became of it once it is over. **Update now**, **Repair**, an install, an uninstall, a new update time and the release changes wait until it is over. So does **Approve** in a review: until then you can read the change or reject it.
- **FIX: `embeddington uninstall` removes nothing while an install or update is running** (#257). It took the state folder and its locks away from under the run, which went on and wrote files back. Now it stops with EMB-94 and says how to stop the run, before it asks and again right before the first removal. With `--yes` it then exits 1. If the locks can't be read, it asks you whether to go on, and with `--yes` it stops.
- **FIX: `embeddington approve` applies nothing while an install or update runs in the background** (#257). Only the app looked for one. Now the command stops with EMB-94 too, and the change still waits for you.
- **FIX: an install that runs in the background names the defaults it used** (#257). When a stopped install went on in a terminal that asks more questions, those took their default without a word: it could connect Claude Code though nobody had been asked. Now the receipt names each question without an answer, with the default that was used.
- **FIX: `install --answers` with `mode: update` says when the new code didn't come** (#257). It said "Updated embeddington." also when the code had stayed as it was. Now the `receipt` starts with what stopped the code, and says what was updated.
- **FIX: a paused install in the app says when an approved change failed** (#257). It said "You rejected a change" for that too. Now it gives the reason, and how to try again.
- **FIX: `embeddington status` after a repair of a stopped update was killed** (#257). It said that the new code was here while it wasn't. It says so now only at the newest known version, and leaves an edit of yours that is in the way to the next update, which tells you what to do about it.
- **FIX: an update tells you when Claude's tools don't work** (#257). The error scrolled by in the middle of the update, and the app and `--json` had only a line without the reason. The card with the fix now comes with the receipt, in the app too, and `--json` has it in the new field `warnings`. The same goes for an update that can't move Claude's server to its own environment. The update still counts as done.
- **FIX: a container runtime that is gone is no longer called stopped** (#257). With only the `docker` command on Linux, or a context left behind by a runtime you removed, embeddington told you to start it. The install now offers to install one. When another runtime is on your computer, it says how to select that one instead, and to unset `DOCKER_HOST` where that is in the way. When only the `docker` command is missing, it says so and offers the install that brings it. When something still points to a runtime, such as a docker context for another computer, a rootless Docker or Podman, it names that and how to start it, and an install is only the other choice.
- **FIX: a user whom Docker refuses is told so everywhere** (#257). `embeddington status`, `logs`, `metrics` and the wizard said to start Docker, though it was running, and with Docker 20.10 the install did too. They now say how to join the `docker` group.
- **FIX: a Docker without root and Podman are told apart from Docker Engine** (#257). When docker is set to one of them and it is stopped, you get the command that starts that one, and not Docker Engine's or another install. A Mac without Homebrew is no longer told to use `brew`.
- **FIX: Docker Desktop and Rancher Desktop on WSL2 go by their own names** (#257). They were called Docker Engine, with `systemctl` as the way to start them. Now you are told to open the one you have on Windows and to check its WSL integration.
- **FIX: an OrbStack in the Trash doesn't count as installed** (#257). Homebrew only warns then, so the change you approved was called done with no app there. It now ends with EMB-22 and says how to get the app back.
- **FIX: two installers started together no longer build the same Python environment** (#257). One does, and the other says that it waits and goes on with the result. After 15 minutes it gives up with EMB-94.
- **FIX: a background run's output keeps long values in one piece** (#257). It was 80 columns wide, so a long password or path was broken over two lines, which the masking in the debug bundle can't always follow. It is 1000 wide now. The `last_line` in `embeddington status` is no longer the border of an error card.
- **FIX: an update no longer deletes a file of yours without a word** (#277, #279). When a new version had a file where you had one that git ignores, or turned a folder into a file while you had something staged in it, the update deleted yours and didn't say so. Now it brings no new code, names your file and says what to do; your data is still updated. The installer does the same. Two updates at the same moment now take turns, so a file no longer ends up marked as deleted. [When you edited files](docs/updates.md#when-you-edited-files-in-the-install-folder).
- **FIX: the next update finishes one that stopped halfway** (#265). When the disk was full, or a folder couldn't be written in, an update could stop with half of the new code in place. Every later update then refused, and said that you had edited files you never touched. Now it says what went wrong, and the next update goes on where that one stopped. Files you did edit are still yours. [When an update stopped halfway](docs/updates.md#when-an-update-stopped-halfway).
- **FIX: a slow install says that it still works** (#253). On a slow computer, adding a release could go 17 minutes without a word, so it looked stuck. Every 30 seconds it now says what it is still doing and for how long, and once when it takes much longer than the estimate. The backups that a move to per-release feeds makes first do so too.
- **FIX: a large data update applies much faster** (#283). An update asked the databases about every changed entry one at a time, so a large one took 20 to 40 minutes, or hours on a slow computer. It now reads and writes up to a thousand at once. Your data ends up exactly the same.
- **FIX: the app answers faster on a busy computer** (#203). On every refresh, each tab that shows their numbers asked the databases and the container runtime for itself, so they had to answer the same questions up to five times at once. The app now asks once per refresh. If one of them never answers, the app no longer waits for good: after two minutes at most for one question it says which one it was, and shows the rest. `embeddington status` does the same; for scripts, `embeddington status --json` has an error card under `unavailable` for each section (`stack`, `claude` or `updates`) with something that didn't answer in time; the key is there only then.
- **FIX: the app fits its window** (#204). It was one row too high, so it had a second scrollbar and its title could slip out of sight. The bar at the bottom cut a key's name in half; in a narrow window it now leaves out the ones without room, and every key still works. **Updates** no longer shows a time while nightly updates are off.
- **FIX: the notice that your release feed retires goes by your own date** (#204). It counted in UTC, so in the Americas it said "retired" the evening before. The app, the update's receipt and `embeddington check` now agree with your calendar.
- **FIX: a run says it waits for you only when the nightly update's change does** (#204). An unattended install or update marked its updates step as "your turn" also when nothing was waiting in Pending, because you had turned the change down or it was already in place.
- **FIX: a repair names all the newer data it brought** (#204). `embeddington-setup --repair` and **Repair** in the installer's menu said nothing about it on the single-release feed. A repair's receipt now also names a release it added because your install follows the current one, and a new baseline. The question whether to update or repair, the installer's menu and the help for `--repair` say that a repair brings your data up to date too. With `--force-baseline` the receipt says that your data was restored from the baseline.
- **FIX: the app closes at once, also while it is still reading** (#271). It waited for every program it had asked something, so the terminal could stay empty for a minute. It now stops them. Only a database that is being asked for its numbers is still waited for. `embeddington uninstall` no longer waits forever for a folder's size or the names of your volumes: after 30 seconds it says that they couldn't be read.
- **FIX: an unattended uninstall deletes only data it looked into** (#271, #275). `embeddington uninstall --yes --really-delete-data` deleted your data volumes without a look when the databases weren't running, also when they held data that isn't embeddington's. When it did keep them, it still deleted the install folder and the command, so nothing was left to remove them with. Now it deletes them only when it could look into them and all of it is embeddington's, so embeddington has to be running. It also keeps them when a database answers that your container runtime has no volume for, as after a move to another runtime. In those cases the containers, the state directory, the command and the folder stay too; the nightly update and the Claude registration are still removed. It says why and what to do.
- **NEW: repair embeddington from the app** (#216). Home has a **Repair** button that re-checks every part and fixes what is broken, without a command to look up. Your data stays and is brought up to date, as in an update. The **Errors** tab has it too, under each error that a repair can fix.
- **NEW: uninstall embeddington from the app** (#216). **Uninstall…** on the Paths tab shows what embeddington has on your computer. If you go on, the app closes and your terminal asks before it removes anything, as `embeddington uninstall` does.
- **FIX: a repair builds and starts the containers again, also when they are running** (#216). When a new version's image failed to build in an update, the old containers kept running, and a repair said it was finished without trying the build again.
- **FIX: in the app, `p` and the number keys work right after you press a button** (#216). The tab opened and closed again at once, so "Press p to open Pending" under a finished update did nothing.
- **FIX: closing the terminal right after you quit the app ends the app too** (#216). If it was still reading something, it stayed behind unseen and kept a processor busy until you stopped it.
- **NEW: the folder picker offers the folder it suggests** (#201). Pick a folder that already holds other files and the app now shows a **Use** button for the `embeddington` folder inside it, so you no longer have to type it.
- **NEW: your own edits no longer keep an install on old code** (#201). If you edited a file in the install folder that a new version changes too, no update could bring new code, and all you saw was one vague line. The update now says in how many files your edits are ([EMB-38](docs/troubleshooting.md#emb-38)), and leaves a change waiting that lists them and sets just those edits aside with `git stash`. Approve it, and the next update brings the new code. Your other edits stay in effect, and you can put these back. When something else in the folder keeps new code out, the update says what it is and what to do. `embeddington news`, `embeddington status` and the app say it too; in the app, **Review** opens the change. For scripts, `embeddington status --json` has `code_stuck` under `updates`, and `embeddington news --json` has `edits`. [When you edited files in the install folder](docs/updates.md#when-you-edited-files-in-the-install-folder).
- **FIX: updates bring new code when your git is set to rebase on a pull** (#201). With `pull.rebase` on in your git settings, one edited file in the install folder was enough to keep all new code out, even if the new version left that file alone. The update and the installer now pull without rebasing.
- **FIX: uninstall no longer deletes what is in git's stash without a word** (#201). It looked for edited and new files in the install folder, but not for edits set aside with `git stash`, whoever did that. A folder with nothing else in it counted as empty: `embeddington uninstall --yes --really-delete-data` deleted it with the stash in it, and the question at a terminal didn't mention it. The question now lists each entry, and an unattended uninstall keeps the folder. It also keeps one that git can't look through.
- **FIX: a waiting change shows what it would do today** (#201). When an update proposed a change again and your computer had changed in between, `embeddington pending` still showed the preview from the first time. It is now renewed.
- **NEW: see what a waiting version brings before you update** (#201). `embeddington news` names the version you have, the one that is out and the headlines of what is new in it. In the app it is the **What's new** button on the Updates tab. It asks GitHub only when you do, and installs nothing. [See what's new first](docs/updates.md#see-whats-new-first).
- **FIX: "Claude Desktop connected" means this install** (#173). With a second embeddington on the computer, a connection to that one counted too, so an install could say `connected` though Claude Desktop had never reached it. Each connection is now noted with the folder of the embeddington that answered, and the installer, `embeddington status`, the app and uninstall go by that. An `embeddington-local` entry in Claude Desktop's config that runs another folder now shows as `not wired`, and `embeddington-setup --desktop` points it here after it shows you the change. An older embeddington, or a server still running from before the update, doesn't say which it is; you're then told that embeddington can't tell. For scripts, `embeddington status --json` has it as `desktop_server`, under `claude`.
- **FIX: a relationship from the graph says which releases it holds in** (#156). On the current graphs `releases` was empty on every relationship, and the one source shown beside it can be from another release than the one you asked about. Claude now gets every docs release whose pages state the relationship, so it can tell you what holds in yours.
- **NEW: the Claude server's log says what it searches** (#125). Before it looks at the databases, it names the collection and the embed index it uses, and the collections it may use, so the line is there also when they then turn it away. If Claude's answers don't fit your data, that line shows where the server is looking.
- **NEW: a Mac that was asleep catches up on its nightly update** (#213). On a Mac, macOS's own scheduler, launchd, now runs the update instead of cron: if the Mac sleeps through the time, it runs when it wakes. It runs while you are logged in on the desktop. A new install gets this when you say yes to daily updates. An older one is asked once: the first update brings the new code, and the one after it puts the move to launchd in Pending, and if you say no, cron goes on as before. Linux and WSL2 keep cron. [The daily job](docs/updates.md#the-daily-job).
- **FIX: on a Mac, uninstall says when it couldn't read your crontab** (#213). A line for the nightly update could stay behind without a word. It now tells you to look with `crontab -e`.
- **FIX: on a slow computer, the install connects Claude Code too** (#259, #264). The install starts the Claude server once to test it, and the server gave the search model a few seconds to answer. Right after an install, the first answer can take 40 seconds, and once took over two minutes, on a slow computer, so the install ended with EMB-52 and Claude Code wasn't connected, though everything worked. The install, and every update, now asks the search model a question first and gives it up to five minutes.
- **FIX: a slow computer no longer loses an install while the graph is merged** (#262). ArangoDB had 60 seconds to answer, and reading a whole release's graph can take longer. The add then stopped with EMB-99 and had to start again from the download. ArangoDB now has 30 minutes per question.
- **SECURITY: the ArangoDB password is no longer on a command line** (#192). While ArangoDB's own tools restored the graph or backed it up, the password was one of their arguments, so any user of the computer could read it in the process list. The tools now read it from their input.
- **FIX: a failed restore or backup of the graph says why** (#192). The error named the command and `exited 1`; what ArangoDB's tool said about it got lost.
- **FIX: names in a published manifest are checked before they become files** (#191). The older single-release updates took them as they came, so a damaged manifest could have written, or deleted, outside the work folder. It now stops before the first download, as the newer per-release updates already did.
- **FIX: restoring the graph says that it replaces what is there** (#118). It always did, but only because that is the tool's default.
- **FIX: on a slow computer, the install connects Claude Code too** (#259). The install starts the Claude server once to test it, and the server gave the search model a few seconds to answer. Right after an install, the first answer can take 40 seconds on a slow computer, so the install ended with EMB-52 and Claude Code wasn't connected, though everything worked. The install, and every update, now asks the search model a question first and gives it up to two minutes.
- **FIX: the Claude server's framework can't jump to an untested version** (#121). `fastmcp` decides what Claude sees of embeddington's tools, and a fresh install took the newest one there was, even a new major. It now stays below 5. `embeddington check` names the installed version and flags one the server wasn't tested with, and `embeddington update` puts that right, also when an earlier update couldn't.
- **NEW: ask Claude to install or upgrade embeddington** (#212). Tell Claude Code to install it and give it the address of [the page written for it](docs/agents.md), or type `/embeddington-install` in a clone. It looks at your computer, asks you the install's questions with the recommended answer first, starts the install and tells you how it is going. For that, an install or update can now run in the background (`embeddington update --background`): it goes on when you close the terminal, and `embeddington status` says which step it is on, or what went wrong. What needs your OK still waits for you in Pending. `/embeddington-update` works this way too, and `embeddington update --json` now has the update's receipt, so a script can say what changed. An install you already have learns `--background` with its next update. [How to ask, and what stays yours](docs/claude.md#asking-claude-to-install-or-upgrade).
- **FIX: the command to approve a change is one you can run** (#212). After a first install, a receipt or an error card told you to run `embeddington approve ID`, but your terminal often couldn't find `embeddington` yet. It now names the full path when the short name wouldn't work. For scripts, `embeddington pending --json` gives each waiting change an `approve_with`: the exact command.
- **SECURITY: a command embeddington gives you to copy holds its values quoted** (#212). When an approved change didn't take, the error gives the command to propose it again, with the values of the first proposal in it. Those can come from an assistant, and a file name with a space broke the command, while one with `$(...)`, a backtick or `;` could have run something else in your shell. Every value is now quoted. A command your screen can't show exactly as it is (a file name with a line break, say) is no longer offered for copying.
- **NEW: the debug bundle holds a background run's output** (#212). When an install or update running in the background crashed, what it printed was in no file you'd send for help. `embeddington bundle` now has the end of it, masked like the rest.
- **FIX: the uninstall's "remove it yourself" command quotes the folder** (#212). When the uninstall couldn't delete the clone itself, it told you to run `rm -rf` with the folder unquoted, so a space in its path would have deleted other folders.
- **FIX: the command in an error card can be copied whole** (#212). In your terminal, a long command was broken over two rows of the card's box, so what you copied was cut off. It now also stands under the box, on a line of its own. A folder with `[...]` in its name is shown as it is; some such names broke the card altogether.
- **FIX: an update that couldn't get the new code says so in its result** (#212). When `git pull` failed, for example because of a file you changed in the clone, the update went on with the data and only mentioned it in passing. The line is now the first in the update's `receipt`. So are the lines about Python packages it couldn't refresh.
- **FIX: the install uses the container runtime you have before it offers another** (#212). With OrbStack or Docker Desktop installed but closed, the suggested answer was to install a second one, and an install with `--answers` put that in Pending. The one you have is now suggested, and you're asked to start it. A Docker on Linux or WSL2 that runs but refuses your user is no longer listed as not running.
- **FIX: installing a container runtime isn't called a failure when it worked** (#212). After you approved OrbStack or Docker Engine, embeddington reported EMB-82, because the new runtime didn't answer yet: OrbStack has to be opened once, and Docker on Linux lets only the `docker` group in. It now says that it is installed and what is left to do, asks you to open OrbStack before it waits for it, and doesn't install it a second time. With Docker 23 to 28.0, one that was off, or refused your user, was taken for one that answers; it no longer is.
- **FIX: a Docker that doesn't let you in is told apart from one that is off** (#212). On a fresh Linux or WSL2 install your user isn't in the `docker` group yet. An install that couldn't ask you said that Docker didn't answer and told you to start it, though it was running. It now says that Docker refuses your user, and how to join the group.
- **FIX: the run history says who ran it, and shows a run you stopped** (#202). An install or update you started in the app was "an unattended run", and so were the changes it put in Pending; both now say you. A run that was stopped, with Ctrl-C, the app's Stop or `kill`, left nothing in the history; it is now there as `□ stopped`.
- **FIX: closing the terminal stops the app's run** (#202). The install or update it had started went on with nobody to see it. To let one go on without a terminal, start it with `embeddington update --background`.
- **FIX: an update that changes nothing leaves everything running** (#247). Every update restarted the search model's container, and search didn't work until the model had loaded again. The image is now built without the time in it, so only a real change to the search model replaces its container. It happened with Docker's newer image store and a Docker Compose older than 5.5. Your next update restarts it one last time.
- **FIX: the update's receipt no longer claims an upgrade every time** (#248). It said "registration repointed at this clone" after every update for anyone with Claude Code connected, because the registration was removed and added again each time. One that is right is now left alone, with any settings of your own in it, and the receipt says that everything is current.
- **FIX: a "no" in the installer stays a no** (#246). If you left a release out, turned nightly updates down or didn't want `~/.local/bin` on your `PATH`, the next unattended update put each of those in Pending again, every time. Updates now remember what you turned down, and only offer what is new. The same goes for a release you drop later and for an offer you reject in Pending, which used to come back as soon as something else about your install changed. Each question says how to change your mind: `embeddington releases add NAME`, or `embeddington settings set updates.enabled on`. In the app, the line under a question is now about the answer you picked; it always described the recommended one. An install you already have learns this from the next "no": reject an offer that is waiting, or drop the release, and it stays away.
- **FIX: the Claude server starts every time, also on a busy computer** (#251). Now and then it refused to start, or lost the first search of a session, with everything running. It asks Qdrant without the key first and again with it when Qdrant says no, and on a busy computer Qdrant had closed the connection in between. Such a request is now asked once more, on a new connection. A Qdrant or search model that is still starting could also be taken for a mistake in the settings; the server now waits for it.
- **FIX: when an install pauses for you, Review is always selected.** On a slow or busy machine the app could look for the button before it was there and give up, so pressing Enter did nothing.
- **TEST: a full install, for real** (#209). Every test so far played the machine. `scripts/ci_full_install.py` takes a checkout and does what a new user does: it installs with one release, runs `embeddington check`, searches the docs and the graph through the MCP server, updates, and uninstalls with nothing left behind. It runs on GitHub's own runners only.
- **SECURITY: Qdrant now asks for a key.** It had no login, so any program on your computer, and any computer you let connect, could read, change or delete what it holds. The installer now makes a key and keeps it in `consumer/.env`, next to the ArangoDB password. You don't type it anywhere: embeddington, its updates and Claude read it there, and a Claude session that is open picks it up by itself. An older install gets its key with an update, which says so; your data stays. Your own scripts, Qdrant's dashboard and other computers need the key from you: [the key and the password](docs/configuration.md#the-key-and-the-password).
- **SECURITY: your databases now answer only your own computer.** The ports of Qdrant (6333, 6334), ArangoDB (8529) and the search model (8100) were open to every computer on your network, and Qdrant and the search model have no login, so anyone there could read, change or delete what Qdrant holds. New installs keep the ports to the computer they run on, and **your next update closes them on an existing install.** If you use the databases from another computer, turn on "Let other computers connect" in the app (Containers), or run `embeddington settings set stack.network_access on`; it says what that exposes and asks first. `embeddington status`, the update's receipt and the app's Home say what changed until you choose, `embeddington check` has a new `network` row, and a Claude on the other computer is told which setting to change ([who can connect](docs/configuration.md#who-can-connect)). An `EMBEDDINGTON_BIND_ADDRESS` exported in your shell doesn't open them; the line in `consumer/.env` decides.
- **FIX: embeddington's own tools ask `127.0.0.1`, not `localhost`.** `localhost` can also mean `::1`, where an SSH tunnel to another server can be the one that answers. The defaults of the installer, `embeddington-consume` and the MCP server now name the address the containers listen on. An address you set yourself is used as it is.
- **FIX: somebody else's database on your ports is no longer taken for yours** (#210). Anything on `localhost:6333` that answered like Qdrant counted as "already ours": a tunnel to another server, or another project's container. Qdrant has no login here, so an install or update could have written into it. The first checks now ask your container runtime whether embeddington's own containers are running, and stop with EMB-24 when they aren't. Right before anything is written, installs, updates and release changes also check that the Qdrant on `localhost` is the one in embeddington's container, because on a Mac a tunnel can sit in front of it while both run. If that can't be checked, nothing is written either. Uninstall no longer takes such a server's contents for your own data's, and with `--yes` it then keeps your data volumes. It also keeps them when a running database wouldn't let it look inside; before, a wrong password in `consumer/.env` could make it forget data it had just found that wasn't embeddington's, and delete it. `embeddington releases list` still works, without counts.
- **FIX: too little memory for the containers is noticed** (#210). On a Mac the containers get the memory of the container runtime's virtual machine, and Colima makes one with 2 GB unless told otherwise, less than the search model needs. The installer looked at the Mac's own memory and said all was well. It now reads the runtime's, warns under 6 GB with the commands that raise it, sizes the graph database's limit (`ARANGO_MEMORY_CAP`) from it, on a first install too, and says so when the search model keeps stopping. The Colima steps now ask for 8 GB, and install `docker-buildx`, which `docker compose` builds with.
- **FIX: nightly updates work when embeddington keeps its files somewhere else** (#172). If you set `EMBEDDINGTON_HOME` or `XDG_DATA_HOME`, the nightly run didn't know it, because cron doesn't see your shell's variables. It looked in the default folder, found no record of your install and stopped at EMB-43 every night, with only a log to say so. The crontab line now names the folder. **If you set either variable, re-run the one-line installer in your own terminal and choose Update** (or run `embeddington update` twice: the first run only brings the new code), and an existing line gets it. Anyone else's line stays as it is.
- **FIX: nightly updates stay off once you turn them off** (#183). The next unattended update put turning them on back in Pending. Now it leaves them off, and when the installer asks in your terminal, Enter means no. If you change the time while turning them on is still waiting for your approval, the new time replaces the old one in Pending, where both used to wait. `embeddington pending --all` shows the replaced one as withdrawn.
- **SECURITY: the Claude Desktop preview never shows a secret** (#210). Before it changes Claude Desktop's config, the installer shows what will change. It hid other servers' entries and the environment values in ours, but not the rest of ours: a password someone had put in its arguments, headers or address was printed. It now shows only values the installer writes itself, and "(hidden)" for everything else.
- **FIX: failures that were silent, or said the wrong thing** (#210). A setup of the Claude server that stopped half way looked healthy: `embeddington check` now shows it in red with the fix, `embeddington-setup --repair` can finish one that was cut off early, and the server starts from the older environment if that one works. When the stack comes back but refuses the login, Claude is told that, and that waiting won't help, not that the data isn't restored yet. A `consumer/.env` that isn't UTF-8 text gets a message (EMB-33) in place of a crash, and the Claude server says which file it can't read. After an interrupted install, a real error while adding the remaining releases is reported as a failure, not as "the next run adds them", and releases already added keep their line in the receipt. The commands in EMB-51 and EMB-52 work from any folder. An update no longer ends in a crash when it can't look for the note that you declined Claude Desktop.
- **FIX: the app's install screens say what they mean** (#223). On the first screen a healthy machine showed red: "Existing install: MISSING" on a first install, or a second container runtime that was off. Red now means it stops the install, yellow means it needs you, and the rest is a note. Each container runtime is listed once, by the name people know (it could show twice, or as "unknown"), and a line under the table explains the row you're on, in place of a cut-off column of technical text. The screen has a title and says that Next installs nothing. In the release picker, a release that isn't picked has an empty box; it used to have a dimmer X. While the install runs, a sentence says what the current step does, and the log says what it's waiting for: the longest wait, for the search model's 2 GB, used to print nothing at all. The same goes for any install whose output isn't a terminal. The app's Claude tab gives one question to try first.
- **FIX: the memory meters show real limits, and Macs get no false cron alarm** (#223). The app drew qdrant and embed against a limit neither has: the container runtime's whole memory, so each seemed to have been given all of it. A service without a limit now shows what it uses and "no limit", and the runtime's memory is shown once, as shared. In `embeddington metrics --json`, `mem_limit_bytes` is `null` for a service without a limit, and `mem_total_bytes` is new. On a Mac, turning on nightly updates no longer warns that no cron daemon was detected: macOS starts cron by itself once a crontab exists.
- **FIX: the debug bundle no longer says who you are** (#225). The help tells people to attach it to a public issue, but it held your home folder's path, and with it your account name. Your home folder now shows as `~` and your account name as `<user>`, in every section and in the service logs. It also stopped calling embeddington's own ports "taken by something that isn't arango" (or embed) while they were running, and "Open errors" is now "Recent errors": each one says whether an install or update has finished since, so a finished install no longer looks broken.
- **FIX: the "stop this run?" windows never have Yes selected as they open** (#234). They are meant to open on No, so a stray Enter never stops an install or an update. For a moment after opening they had Yes selected. The safe button is now the first thing selected, and the window that asks before dropping a release works the same way.
- **NEW: embeddington says where to find it in Claude, and what to do when it isn't there** (#223). It is an MCP server, so Claude Code lists it under `/mcp` in a new session, never under `/plugin`; the install receipt, `embeddington status` and the app now say so. Status also names the settings file it is registered in, says whether Claude Code can connect when Claude Code reports it, and, when it isn't registered, gives the command that adds it. `embeddington-setup` now works from any terminal, as `embeddington` does: much of the installer's advice names it, but only `embeddington` was put in `~/.local/bin`. An install you already have gets it on the next update with the one-line installer (with `embeddington update`, the one after). The [help page](docs/troubleshooting.md#i-installed-it-but-i-dont-see-embeddington-in-claude) is rewritten to match and covers Claude Desktop.
- **FIX: you can move the install folder** (#231). Moving it used to break the install: the one-line installer stopped with EMB-14, because it ran a script that still held the old folder's path, and it forgot there was an install and offered a new one. Now, when the recorded folder is gone, it says so and asks where the folder is. Then it sets the install up there and points Claude Code, the daily job and the `embeddington` command at it (`embeddington-setup --moved` is that last step on its own). A run that can't ask says the folder is gone and how to name the new one, and the `embeddington` command says what to do when its folder isn't there. `docs/updates.md` has the steps.
- **NEW: installs work on a network that re-signs HTTPS with its own certificate** (#222). Many company networks do, and the search model's container couldn't download its model there: the installer waited 30 minutes and blamed a stalled download. It now stops within two minutes with EMB-36, finds the certificate your computer already trusts for that network, shows it and asks. On a yes, only the search model's container trusts it, and the install carries on. Nothing is trusted without a yes from a person at a terminal, and certificate checks are never turned off. If it can't find the certificate, EMB-37 says what to ask your IT team for. In the app, an install that waits for your approval now says so next to its button, and **Continue install** finishes it. The next update rebuilds the search model's container once.
- **FIX: a first install on a Mac asks for the disk it really takes** (#224). It needs 15 GB free to start and warns under 35 (it was 3 and 12, still the limits elsewhere and for updates), because a container runtime's virtual disk on a Mac grows well past the size of the data. A disk that fills up while the graph loads is now reported as that (EMB-91), with how much is free.
- **FIX: Macs register and read Claude Code correctly** (#226). Started with the one-line installer, every `claude` command it ran crashed on a Mac, so Home said "not registered" about a good registration. When registering fails, the wizard now prints the command to run.
- **SECURITY: embeddington no longer runs Python code from the folder you happen to be in.** The app's actions, the checks and setup of the MCP server's environment, the debug bundle and the one-line installer's `--plan` each start a second Python, and Python looks for modules in the current folder first. Running one of them inside a downloaded project that held, say, a `fastmcp.py` or an `installer` folder ran that project's code as you, and a harmless file with one of those names could break the command. They now start Python with `-P`, which leaves the current folder out. A test runs each of the installer's commands from a folder full of look-alikes, and another fails if a new one leaves `-P` out.
- **FIX: an install on the single-release feed now hears that the feed stops on 2027-03-10** (#208). The update's receipt, `embeddington check`, the app's Home tab, `embeddington_status` and every Claude tool response were built to say it, but they waited for the feed's own manifest to name the day, and it never has. They now say 2027-03-10 unless the manifest names another day, which wins. An install that has moved to per-release feeds, and a machine with nothing installed, see nothing. To move: `embeddington releases migrate`.
- **FIX: `--plan` works again on a machine with no install** (#218). Since v0.14.22 the one-line installer's `--plan --json` crashed there with `No module named 'embeddington'`: the planner started using a package the launcher didn't put on its path. A normal install, `--yes` and `--answers` were not affected.
- **NEW: the embeddington app** (#199). `embeddington` on its own now opens a terminal app instead of printing text: on a machine with no install it walks you through the install in four screens (what the installer found, your choices, the install running step by step, and a receipt), and on an install it opens a control center with nine tabs: Home, Data, Updates, Claude, Containers, Paths, Releases, Errors and Pending. Each tab reads from the same engine the commands use. Anything that changes your computer is shown first and happens only when you press **Approve** in the review; the app never answers a confirmation for you, and uninstall, moving the install folder and switching container apps in place stay in the command line for now. The Releases tab adds, drops, pins and migrates releases and sets the default, which closes #180. Keys: `1` to `9` switch tabs, `t` picks one of five colour themes (`lane-oil`, `synthwave`, `pastel-pop`, `phosphor`, `high-contrast`; your pick is saved as the `ui.theme` setting), `Ctrl+P` opens the command palette, `q` quits (and asks first while an install is running). Every state is also a word, `NO_COLOR` is honoured, and the window needs to be at least 80 by 24. The plain wizard is still there: `--plain` on `embeddington`, on `embeddington install` and on the one-line installer, or `EMBEDDINGTON_PLAIN=1`, asks for it, and a terminal that can't draw the app (an empty or `dumb` `TERM`, or no Textual) gets it too; with no terminal on both sides you still get the status text, and `--yes`, `--plan` and `--answers` never open the app. `python -m installer.tui.demo` shows the app on made-up data without installing anything. The screens, keys and the command behind each one are in `docs/app.md`, and the README now shows the app's Home. Textual (`textual>=8.2,<9`) is in the `setup` extra, so the installer's own environment has it; the MCP server's environment does not. Two new verbs feed it, and work on their own: `embeddington metrics` prints what the graph and the containers hold right now (vectors, entities and edges per release, each service's state, memory and CPU, each volume's size and the free disk; a part it can't read is left out with its error code and fix, and the command still exits 0), and `embeddington history` prints your recent installs and updates, newest first, with whether each worked and how long it took (`--limit N` caps the list; `history --json` also says whether a run left a change waiting in Pending). Both take `--json` and print exactly one document (`kind` `metrics` and `history`); `docs/commands.md` has the fields.
- **FIX: Arango takes its password from `consumer/.env`, never from your shell** (#193). If your shell exported `ARANGO_ROOT_PASSWORD`, `docker compose up` created the Arango store with that value instead of the one in `consumer/.env`, which the installer, the updates and Claude's tools read, so every Arango call got HTTP 401. The compose file now hands Arango the password through `env_file`, which a shell export can't override. A missing `consumer/.env` still stops compose. An empty or missing `ARANGO_ROOT_PASSWORD` in it makes the installer (install, update, `embeddington start` and the memory-cap setting) stop with EMB-33 before compose runs, and a hand-run `docker compose up` gets an arango container that prints why and exits before Arango creates a store, restarting until you set the password. `embeddington check` (and `--json`) now says on its `stores` row when Arango refuses `consumer/.env`'s password, and, when your shell exports a different `ARANGO_ROOT_PASSWORD`, that the export may have set the store's password and how to fix it; it never shows either value ([troubleshooting](docs/troubleshooting.md#arango-401)). A store created with an exported password keeps it, so set the same value in `consumer/.env`. **The next update recreates the Arango container once**, because its compose settings changed; its data and its password stay as they are.
- **NEW: several ServiceNow releases in one install: Zurich, Australia and Brazil** (#179). Each release now has its own feed, and a fresh install asks which to hold (all three by default, which is what `--yes` takes; `embeddington install --answer releases=...` chooses without asking). `embeddington releases` lists what you hold and what's on offer (offline too, from the list the last update saved); `releases add` and `releases drop` show what they'll download, remove and need on disk and then ask (with no one to ask, they wait in Pending), `releases default` picks the release searches use, and `releases pin` keeps one on its own feed. Each release updates on its own, and one that fails stops only itself. The newest follows the current release: when ServiceNow ships the next one, the update adds it and then proposes dropping the old one; a pinned release is never dropped. A drop writes a journal first and puts everything back from it if a check fails, keeping that journal as `...-rolled-back.jsonl.zst` until you delete it. The Claude tools search the install's default release when no release is named, say so when you don't hold the newest one, treat a half-added release as absent, and pick up a new default with no restart; `embeddington_status` reports the releases. `embeddington status` gains a releases section, and `embeddington check` gains advisory `feed` and `store disk` rows (`check --json` marks a row it couldn't check `"unknown": true`). New error codes EMB-46 to EMB-49 and EMB-91 to EMB-97 cover the release commands. The README's "By the numbers" table now gives each release's counts, kept equal to `docs/release-counts.json` by a test. **An install made before this follows the single-release feed, which stops updating on 2027-03-10.** It keeps working after that day. Its update receipt, `embeddington check` and every Claude tool response name the day, and say the feed "stopped" once it has come. `embeddington releases migrate` moves it to per-release feeds: it backs up your stores first, and `embeddington releases migrate --undo` puts the old install back for 14 days afterwards. `docs/updates.md` has the details.
- **FIX: the debug bundle hides the URL credentials run.log does** (#187). `embeddington bundle` now hides every URL credential that `run.log` hides, so these no longer show in a bundle: a token followed by a later `@` (`git+https://TOKEN@host/repo.git@v1.0`, `?x=y@z`), a URL glued straight after another, a password holding a no-break space, and a token sent as the user name (`https://TOKEN:x-oauth-basic@github.com`). A URL's whole userinfo is now hidden, its user name included, as in `run.log`, because a token can sit where the user name goes. A password with an ordinary space in it, and a token or user name with a raw `/` in it, still show, in `run.log` too; `docs/commands.md` lists them with the other shapes to check before you share a bundle.
- **FIX: `run.log` and the launcher hide more credentials, and the bundle says what to check before you share it** (#184). A URL's password is now hidden when it holds a raw `/`, `'` or `"`, or a raw `/` and then an `@`, when the user name before it holds an `@`, and when the URL comes straight after something like `12://x,`; the launcher and the wizard now hide the same part of every line, except that the launcher measures a long password in bytes rather than characters, so one with many non-ASCII characters before a `://` can show in the launcher's own lines; `docs/troubleshooting.md` says so, and names the few shapes neither can tell from the rest of a URL. The wizard's own notes in `run.log` go through the same masking as the commands it runs, and so do the launcher's. The launcher creates `run.log` readable only by you (and tightens one an older run left readable), and it masks a log before cutting it to size, so the cut can't separate a password from its URL. The one-line installer now refuses an answers file or install folder written `~name/...` (another user's home) with EMB-73, instead of turning it into a mangled path such as `/home/youbob/x`. `docs/commands.md` lists what the bundle's masking can't catch, to check before you share one.
- **DOCS: the README is a short landing page** (#175). It says what embeddington is and why it helps, what's in it, how to install it, how to use it with Claude, and how to stay current and uninstall, in 300 lines or fewer (a test holds it there, and another checks that every relative link between the README, `CONTRIBUTING.md`, `SECURITY.md` and `docs/` lands, anchors included). The reference material moved to its own pages: `docs/updates.md` (Update and Repair, the daily job and its `PATH`, the platform notes, re-baselines, what each run prints, how updating works), `docs/claude.md` (Claude Code and Claude Desktop in depth, the tools, the slash commands, more example prompts), `docs/configuration.md` (flags, pointing it at other services, the ArangoDB settings, storage), `docs/licenses.md` (license, data provenance, third-party components) and `CONTRIBUTING.md` (running the tests). The shipped slash commands that pointed at a README section now name the page instead, and the installer's messages name it by its URL, section included, since they print from whatever folder you ran them in. The README and the docs now say "container runtime" (and "containers" for the running stack) instead of Docker, except where Docker is the product (Docker Desktop, Docker Engine) or the command (`docker compose`).
- **NEW: the engine's verbs, change levels and debug bundle** (#176). `embeddington settings` shows your settings and `settings set KEY VALUE` changes one. `embeddington propose` puts a change in Pending (it is what Claude uses), `embeddington pending` lists the waiting ones, and `embeddington approve ID` shows the exact before and after and applies it, in your own terminal only. `embeddington reject ID` drops one. Every change has one of three levels: **Just do it** (runs at once and is logged), **Preview first** (a person approves it) and **Type to confirm** (a person types a confirmation word; never Claude, never plain `--yes`). Approval needing a terminal is a guardrail against accidents, not a security boundary. `embeddington stop` stops the containers and keeps your data; `embeddington errors` and `embeddington logs` show recent errors and container logs (secrets masked); `embeddington bundle` writes one file for your own Claude, with passwords, tokens and keys masked. The verbs, their flags and exit codes (0 done, 1 failed with an error card, 2 usage, 3 waiting for a person) are in `docs/commands.md`; with `--json` each prints exactly one JSON document.
- **NEW: look before you install, and install with answers** (#176). `embeddington install --plan` prints what an install would do and changes nothing; `--answers FILE` (or `--answer KEY=VALUE`) installs with your answers, running what is Just do it and leaving the rest in Pending. The one-liner takes the same through `bash -s -- --plan --json`, `--answers FILE`, `--yes` and `--help`. New error codes (EMB-71 to EMB-74, EMB-81, EMB-82) cover settings, answers, the bundle and Pending, and an unexpected failure now shows EMB-99 with a way to report it.
- **NEW: Python is no longer a prerequisite** (#176). On a machine without Python 3.12 the launcher fetches uv and has it install Python 3.12 into uv's own folder, touching no shell profile. `embeddington-setup --repair` runs Repair directly, and the `embeddington-setup` flags now live in `docs/commands.md`.
- **UPGRADING: the simplest upgrade is to re-run the one-line installer** (`curl -fsSL https://raw.githubusercontent.com/whiffernet/embeddington/main/install.sh | bash`) and choose Update. It pulls the new code, reinstalls, then runs the new wizard, so one run does everything: an install that already uses the MCP server moves it to its own `.mcp-venv` (and repoints an existing Claude Code registration at it), and the `embeddington` command is put in place. A plain update (`embeddington-setup` → Update, or the nightly job) also works, but that run is still the previous release's code: Claude keeps working (the in-clone `.mcp.json` falls back to the old `.venv` until `.mcp-venv` exists), and the next update finishes the move and adds the `embeddington` command. From then on, `embeddington update` does the same job from any directory.
- **NEW: the `embeddington` command** (#164). `embeddington status` shows what is running, how fresh the data is and who has connected; `embeddington check` is the health check and changes nothing; `embeddington update` and `embeddington start` (brings the local stack up, starting Docker where it can) do what they say; run with no terminal (as Claude does when it suggests `embeddington start`), they run unattended, as with `--yes`, and say so. `status` and `check` take `--json` and print exactly one JSON document. The installer puts a small launcher at `~/.local/bin/embeddington` (re-installing the clone's package first if the command it points at is missing; the receipt names the command only when it is really there) and, if that folder isn't on your `PATH`, offers to append a marked two-line block to your shell profile, after saving a backup. It only edits a profile when you say yes. Unattended runs (`--yes`, the nightly cron) never edit a shell profile, and uninstall removes only the launcher and that exact block. `embeddington-setup` and `embeddington-consume` work as before.
- **NEW: MCP limited mode** (#164). When the stack isn't answering, Claude still lists embeddington's tools, and a tool call gets a plain answer ("the local stack isn't answering yet... run `embeddington start`") instead of the server dying and Claude reporting a closed connection. The server re-checks at most once every 20 seconds (`EMBEDDINGTON_LIMITED_REPROBE_SECONDS`, kept between 15 and 30), so once the stack is up the next call works with no Claude restart. It is opt-in: only `EMBEDDINGTON_LIMITED_MODE=1` turns it on, and the installer writes that into the configs it creates for local installs. Without it, startup behaves as before, and a missing `ARANGO_PASSWORD` or a refused remote `root` login stays a hard stop either way.
- **NEW: the `embeddington_status` tool** (#164). It always answers, even in limited mode. It reports the mode, each service's state (Qdrant, embed, Arango), the install path, version, last update and how stale it is, and the commands that fix what is down. The server also notes each client that connects in `mcp_clients.json` in the install's state directory, best effort, which `embeddington status` reads to show the last connection (at most 20 clients, the least recently seen dropped first). The install fields, the client record and the "updates have stopped" notice on `enrich` apply only to a clone the installer manages; any other deployment of the server reads none of the installer's records and writes nothing.
- **NEW: the MCP server has its own `.mcp-venv`** (closes #122). Its dependencies no longer share the installer's `.venv`. The Claude Code registration and the Desktop entry name `<clone>/.mcp-venv/bin/python` and `<clone>/mcp/server.py` by absolute path. The in-clone `.mcp.json` names `mcp/run-server`, a small launcher (a relative path, resolved from the clone) that runs the server with `.mcp-venv/bin/python` when that is executable, and otherwise with the old `.venv/bin/python`, whatever either one has installed; it prints one line naming `embeddington-setup` if it finds neither. `embeddington-setup --check` says which one the launcher would use. A `.mcp-venv` you made by hand is adopted, never recreated or upgraded. An existing install that already had the MCP dependencies (in the old `.venv`, or in a hand-made `.mcp-venv`) gets one on its next update, and the update refreshes only the `embeddington-local` registration that already exists, and only once the server passes its startup check (a failed check, other than the stack being down, leaves the registration exactly as it was). An install that never set up the MCP server gets nothing from an update; the interactive wizard's Claude step offers it.
- **NEW: updates now check the MCP server really answers, and the doctor checks the wiring** (#164). After an update the installer runs a real MCP handshake against the server under `.mcp-venv` and prints MCP tools as ok or shows EMB-52 (it never changes the update's exit code); a handshake that never answers is reported as `handshake-timeout`, with its own fix. `embeddington-setup --check` adds rows for the interpreter Claude is actually wired to, `.mcp.json`, and the tool list. The check identifies itself as `embeddington-smoke`, so it leaves no fake client record.
- **NEW: Claude Desktop on macOS** (#164). On a Mac with Claude Desktop the Claude step offers a one-click extension: it writes `embeddington-local.mcpb` and opens it in Desktop's own install window, then waits for Desktop to connect. If your organization blocks extensions, Desktop's Install button is greyed out ("contact your organization owner"); the installer tells you what to do if it is, and pressing Enter then answering no to "did you click Install?" adds embeddington through the config file instead. If that window can't open or the extension file can't be written (EMB-53), the fallback shows you the exact change to `claude_desktop_config.json`, saves a backup, writes the file atomically and asks separately before restarting Desktop. If Desktop hasn't connected when the wait ends (it timed out, or you pressed Enter to stop waiting), the installer asks whether you clicked Install: on yes it adds no config entry (that would register embeddington twice), and shows EMB-55 if the wait timed out; on no it falls back to the config file. It only adds or updates its own `embeddington-local` entry and never edits any other entry; a file that isn't valid JSON is left alone (EMB-54). If your state directory isn't the default one (`EMBEDDINGTON_HOME` or `XDG_DATA_HOME` is set), the Desktop entry and the Claude Code registration carry it as `EMBEDDINGTON_HOME`, because Desktop started from the Dock doesn't see your shell's variables. An interactive update on a Mac where Desktop is installed but not wired offers it once, after the server passes its handshake; a "no" is remembered and updates stop asking. `embeddington-setup --desktop` makes the offer on request (it sets up the server's `.mcp-venv` first if needed), and `embeddington status` suggests it while Desktop is not wired. Nothing in the Desktop flow runs unattended. Uninstall names Claude Desktop when it still has embeddington and prints the steps to remove it there (Settings > Extensions, and the `embeddington-local` entry in its config file if there is one); it never edits Desktop's config itself. **macOS only** for now; Linux and Windows Desktop are not wired.

- **DATA: the public feed now serves the ServiceNow Brazil docs release** (#165). New root baseline `baseline-2026-12`, cut on 2026-12-04 from branch `brazil` at `08d5adb69e2906e0d6c498db7e06a864fd422ffb`: 77,488 vectors, 393,448 entities and 700,408 edges. The manifest declares `current_release=brazil`. Existing installs re-restore the new baseline in one step on their next `embeddington-consume update` (a restore replaces, never merges). Run the update with this version or later, which creates the search view's analyzer (#162).
- **FIX: entity search works after a baseline restore that carries a search view** (#162). The producer's `entities_v3_search` view indexes names with a custom analyzer, `norm_en`. `arangodump` does not export custom analyzers and `arangorestore` does not create them, so the restored view rejected every `kg_find_entities` call with HTTP 400 ("Unable to look up analyzer 'technology_kg::norm_en'"). The baseline restore now creates every custom analyzer the dump's view files define before running `arangorestore`. Separately, when the view query fails but the plain scan succeeds, `kg_find_entities` answers from the scan and keeps using it, which also repairs installs restored before this fix.
- **FIX: release-scoped graph calls keep the Zurich data** (#160). Since #154 a public install's default call scoped the graph to its one docs release and dropped the Zurich edges and entities that the feed publishes alongside it. A release scope now matches the publish rule: an edge is in scope when a provenance entry is that release or Zurich; an entity is in scope when it is tagged with that release, tagged Zurich, or untagged. `EMBEDDINGTON_LEGACY_RELEASES` (comma-separated, default `zurich`; empty for none) sets the legacy releases.
- **FIX: release scoping now applies to the configured default collection**, not only a collection named `technology` (#158). A deployment serving `technology_v2` got no release filtering from #154. `EMBEDDINGTON_RELEASE_COLLECTIONS` (comma-separated) marks additional release-bearing collections.
- **NEW: optional `release` on `enrich`, `vector_search`, `kg_find_entities`,
  `kg_neighbors` and `kg_path`** (#154). **Behavioural default change:** an unfiltered
  call now means the *current* release, not every release. Callers that relied on seeing
  all releases need `release="all"` (or the `EMBEDDINGTON_DEFAULT_RELEASE=all` override
  to keep the old cross-release default for an install).
- `current` is declared, never guessed: the producer's `current_release` (saved by the
  updater beside the cursor as `current_release`), else `EMBEDDINGTON_DEFAULT_RELEASE`,
  else the only release present. Several releases with nothing declared makes a default
  call fail with an error naming both fixes; it never picks one and never sorts names.
- Release names that are unknown or empty return no results plus a warning listing the
  releases present; they never raise. Responses report `release_applied` and
  `release_source` (`explicit`, `env`, `manifest`, `sole-release`); `enrich` also reports
  `release_lanes`.
- The release condition is composed into the Qdrant `must` array next to the lexical
  condition, and into the KG (entities by `releases`, v3 edges by `provenance[].release`,
  v2 edges by `releases`; a path needs every edge in the release).
- The updater creates a keyword index on `release` (best-effort) so scoped searches and
  release discovery are indexed; without it they still work, by scanning.
- Single-release installs (every public install) behave as before.

## v0.14.3 — 2026-09-16
README refreshed for KG schema v3 and `baseline-2026-09c` (#143, #144). Docs only.

- The README described the v2 graph: v2 collection names in the intro and the
  attribution clause, the previous baseline's counts, `baseline-2026-09` as the chain
  root, and a troubleshooting entry for a `SchemaVersionError` no published manifest can
  raise any more. All corrected against the `manifest.json` on the `diffs` release.
- **NEW troubleshooting entry** for `manifest schema major 4 exceeds supported 3;
  re-baseline`, the message a pre-v0.13.0 install now gets. The entry it replaces
  documented the 3-vs-2 gate and explained it in terms of replace-vs-merge semantics,
  which is true of schema 3 and is not the reason for schema 4.

## v0.14.2 — 2026-09-11
- **NEW: `EMBEDDINGTON_MCP_TRANSPORT`** (`mcp/server.py`, default `stdio`) — selects the
  FastMCP transport. Set it to `streamable-http` for a network-exposed deployment, with
  `EMBEDDINGTON_MCP_HOST` (default `0.0.0.0`) and `EMBEDDINGTON_MCP_PORT` (default
  `9000`). Consumers launching the server over stdio, which is every install the wizard
  wires, are unaffected: the default path is the one they already took.
- Transport dispatch is split into `_run_server()` so it can be unit-tested without
  running the startup sanity checks.

## v0.14.1 — 2026-09-11
- `mcp/requirements.txt`: fastmcp `>=3.4.7` → `>=4.0.2`. An install carrying an old
  fastmcp is one of the ways the server dies at import and surfaces to the client as a
  bare `CONNECTION_CLOSED`, so the floor moving matters more than a dependency bump
  usually would. See #121 — the requirement is still unbounded above.

## v0.14.0 — 2026-09-07

Forward-sync of the vendored MCP server (`mcp/`) from upstream: the KG cutover's third
part, following the schema knob shipped consumer-side in v0.12.3.

- **NEW: `EMBEDDINGTON_KG_SCHEMA`** (`mcp/.env`, default `v2`) — selects which Arango
  collection/named-graph generation `mcp/server.py` reads. Set to `v3` only when the
  graph this server points at is a `v3` generation; a consumer-managed install writes
  this automatically after a `v3` re-baseline. See `mcp/README.md`'s "Schema
  generations" section.
- **NEW: per-edge `origins` / `best_provenance`.** Under `v3`, every edge in a
  `kg_neighbors`/`kg_path`/`enrich` response carries both keys; under `v2` neither key
  is present (no provenance model yet, not stripped).
- **NEW: `coverage_only`.** Excludes an edge whose only origin is the pre-`v3`
  `pdf-legacy` corpus. Defaults to `True` on `enrich`, `False` on `kg_neighbors` and
  `kg_path`. A no-op under `v2`.
- `sync_mcp.sh`'s `SYNCED` list gained `probe.py` (the startup-probe module
  introduced in v0.12.2, now formally tracked so it re-syncs like everything else)
  and `tests/test_no_collection_literals.py`, a new guard test that keeps the
  vendored suite from hardcoding Arango collection names outside `config.py`.

## v0.13.0 — 2026-09-06

Schema-aware consumer: the KG cutover's second half. This release only teaches the
consumer to recognize and route by a new manifest field — it does not itself move the
public diff chain (see the cutover's own notes for when that lands and why installs
need this release merged first).

- **BREAKING: `SUPPORTED_SCHEMA_MAJOR` 3 → 4.** An install still on this code stops
  with `SchemaVersionError` on a manifest at chain major 4, rather than applying a
  re-rooted chain against collections it doesn't understand. Fix is
  `embeddington-setup --yes` (or the install one-liner). The gate is
  `major > supported`, so older manifests still apply unchanged.
- **NEW: `kg_schema` on a manifest baseline entry.** Absent means today's collections
  (byte-identical behavior for every manifest published before this field existed).
  When present (`"v2"` or `"v3"`), it selects which physical ArangoDB
  collections/named-graph a baseline restore, a diff apply, and this install's doctor
  checks all target — resolved in one place, `embeddington.apply.schema_names`, so a
  writer/restore adapter/uninstall inventory never has to know the mapping itself.
  `embeddington-consume update` also gained `--kg-schema` (default:
  `$EMBEDDINGTON_KG_SCHEMA`) for the same reason.
- A restore onto a NEW schema generation now drops the previous generation's
  now-orphaned collections and named graph afterward, so an install never carries two
  full copies of the KG side by side.
- The active schema is recorded in `consumer/.env` as `EMBEDDINGTON_KG_SCHEMA` right
  after a baseline restore lands, and read back before the next update's writers are
  built — the same file `mcp/server.py` already falls back to for the Arango
  password, kept to one install-owned fact per place on disk.
- Package version 0.3.0 → 0.4.0 (tracked separately from the release tag above — see
  `installer/update_record.py`'s `clone_version` for why — to mark that this consumer
  package now understands chain schema major 4 / `kg_schema`).

**The diff chain was re-rooted.** `baseline-2026-09c` (published 2026-09-17) is the current
root with zero diffs, on schema 4.0.0. The diffs that chained onto `baseline-2026-09` were
dropped, not compacted — they described the old corpus on the old graph schema.

**Corpus counts** (`baseline-2026-09` → `baseline-2026-09c`):

|          |      09 |     09c |
| -------- | ------: | ------: |
| vectors  |  70,102 |  70,699 |
| entities | 355,523 | 271,274 |
| edges    | 809,806 | 561,618 |

The entity and edge counts fall because v3 is a **re-derivation, not a migration**. The
markdown half of the graph was extracted fresh from the pinned corpus and the PDF-era edges
were carried across under an explicit provenance marker: of 561,618 edges, 317,700 are
freshly derived and 243,918 are seeded. A further 15,015 edges on 2,087 markdown paths that
had left the corpus were deliberately not seeded — v3's deletion path removes exactly such
edges going forward, so seeding them would have contradicted the design on day one.

What the smaller number buys is provenance. A v2 edge was unique on
`(_from, _to, predicate)` with a single scalar `source_document`, so the second and
subsequent documents asserting the same triple were discarded at write time — an edge
recorded only its first asserter, forever. A v3 edge carries a `provenance` array keyed on
`(source_document, release)`: 561,618 edges hold 636,347 provenance entries, and 51,105
edges are corroborated by more than one document. The vector count is unaffected, because
chunking never depended on the graph schema.

## v0.12.7 — 2026-09-03
- The installer records **which revision actually ran**, so the run journal names the
  code that produced a failure rather than whatever is checked out when someone reads it
  afterward.
- A failed `git pull` now says what failed and what it means for the run, instead of
  letting the wizard continue silently against stale code.

## v0.12.6 — 2026-09-03
- **One log file.** `install.sh`'s bootstrap log is unified into `run.log` (#128). Two
  logs in two places meant the half holding the failure was reliably the half nobody
  sent.
- The `ensurepip` probe is scoped to the current run, so an earlier run's result can no
  longer decide this one.

## v0.12.5 — 2026-09-03
- **The adopted PATH is pinned to the cron chain.** When the wizard finds a container
  runtime that is not on `PATH` (OrbStack at `~/.orbstack/bin`, Colima under Homebrew),
  it records that location in the nightly job. That chain held only because
  `ensure_docker` happens to run before `install_cron`; reorder them and the nightly job
  silently stops finding docker, failing every night into a log nobody reads. Now pinned
  at the seam and mutation-checked — stub out the environment mutation and both new
  tests fail.
- **Adoption appends to `PATH` rather than prepending.** It resolves the same binary
  either way (adoption only happens when `shutil.which("docker")` came back empty, so
  there is nothing to order against), but prepending put a directory the user does not
  own ahead of all of theirs for the rest of the process. OrbStack's own shell init
  appends; this now matches.

## v0.12.4 — 2026-09-02
- **The stack failing to come up now leaves evidence.** EMB-31's fix text said "the
  error is in the output just above" — and above was the only place it existed.
  `docker compose up` streams, so `runner.run` returns empty `out`/`err` by contract and
  the run journal recorded the command and its return code with no body; a container
  that started and then died left no trace at all. On failure only, compose is now asked
  two read-only questions — `ps` for which services are up or exited, `logs --tail=100`
  for why one died — and the answers go to the journal. The low-RAM case where Arango
  will not stay up, which EMB-31 names by hand, was previously invisible after the fact.

## v0.12.3 — 2026-09-02
- Docs only: CHANGELOG entries for v0.12.1 and v0.12.2.

## v0.12.2 — 2026-09-02

The fatal startup probes are now bounded, retried only where retrying can help, and say
what actually failed (PR #110). The prompting incident: the MCP refused to start while
Qdrant was still coming up, and the message named neither the host nor the reason.

- BEHAVIORAL: the `/embed` probe is now **fatal**, alongside Qdrant — it was warn-only.
  Both dependencies live on the same host in the common deployment, so a host restart
  takes them down together; giving only one of them a retry would make that retry
  pointless. An unreachable `/embed` now refuses startup rather than exposing an
  `enrich` that cannot work.
- Startup wall-clock is bounded. The per-attempt timeout is 5s
  (`STARTUP_PROBE_TIMEOUT`), no longer inherited from `HTTP_TIMEOUT` (30s, sized for
  real queries), and total retry time per probe is capped at 15s
  (`STARTUP_PROBE_DEADLINE`). Measured against an unresponsive host, the worst case
  fell from ~134s to **12.1s**. That is the number that matters: MCP clients enforce an
  initialization timeout, and exceeding it replaces a clear `Refusing to start` with an
  opaque client-side disconnect carrying no diagnostic at all. The fatal probes run
  concurrently, so the worst case is the deadline plus one probe timeout — not the sum
  across probes.
- Only transport failures are retried. `RETRYABLE_TRANSPORT_ERRORS` is
  `(httpx.TimeoutException, httpx.NetworkError)`; a typo'd scheme, a redirect loop or a
  decoding error fails on the first attempt, because no number of retries fixes them.
- The refusal carries its own diagnosis — `no response from … after 2 attempt(s) in
12.0s — last error: ConnectTimeout` for an outage, `answered HTTP 401 — the collection
is missing, or the credential was rejected` for a rejection, and `failed and cannot be
retried (UnsupportedProtocol: …)` for a bad URL.
- NEW: `mcp/probe.py`, the shared retry policy both fatal probes use.
- The four `EMBEDDINGTON_STARTUP_*` knobs are documented in `mcp/.env.example`. The one
  trade-off: a genuine misconfiguration against an unreachable host now surfaces in ~12s
  instead of instantly. Set `EMBEDDINGTON_STARTUP_RETRIES=0` to restore fail-on-first.

## v0.12.1 — 2026-09-02

Installer: find a container runtime that is already installed, say why a daemon will not
answer, and keep a log of the run. Closes #119 (OrbStack report).

- Runtime sensing runs **before** any install offer. A `docker` that exists but is not on
  this shell's `PATH` read as "no container runtime found", and the user was offered an
  install of the runtime they already had. OrbStack is the case that bites: its CLI lives
  in `~/.orbstack/bin` and reaches `PATH` through a shell-init edit that a non-login shell
  never reads. A binary found — via `EMBEDDINGTON_DOCKER_BIN`, a known location, or typed
  at the new menu option — has its directory prepended to _this process's_ `PATH`. The
  user's shell profile is never touched.
- An unreachable daemon now reports the endpoint it dialed, the active context, the other
  configured contexts, and docker's own message — shown **before** the wait rather than
  after it times out. A Docker-Desktop-to-OrbStack migration leaves a `desktop-linux`
  context dialing a socket nothing owns, and telling that user to start their
  already-running daemon burned the full 120s for nothing. `docker info` is bounded at
  20s, so a cold-starting daemon reads as a timeout rather than as a frozen installer.
- NEW: a run journal at `<state dir>/run.log`, wrapping `runner.run` — the installer's
  only subprocess chokepoint. The nightly update job runs through the same entry point,
  so it previously failed silently by construction. Trimmed to its trailing 1 MB on open,
  and it degrades to a no-op rather than failing an install when the state dir is
  unwritable. argv is recorded verbatim, which is only acceptable because no installer
  subprocess carries a secret on its command line; a test pins that so it cannot regress.
- EMB-20/21/22/23 keep their exact meanings. No new error code was needed: once a sensed
  binary is adopted rather than dead-ended, the "installed but unreachable" terminal
  state no longer exists.

## v0.12.0 — 2026-09-02

Read-path Track 1 (KG v3 spec §6; whiffernet/llamaindex #117), re-synced from upstream
claudegraph. `sync_mcp.sh` is now the only way `mcp/` changes.

- BEHAVIORAL: `kg_path` may now return `{nodes: [], edges: [], abstained: true, reason, hubs}`
  — release-mediated candidates are suppressed and hub-mediated ones (an intermediate
  vertex above degree 1000) are refused instead of narrated. `no_path` unchanged.
- `kg_find_entities` seeds from the `entities_v2_search` view when it exists (prod:
  522 ms full scan → tens of ms); consumer installs without the view keep the scan.
- `kg_neighbors` tie-breaks within a confidence band by provenance count then
  per-predicate rank before the row cap.
- `enrich` chunks its `/embed` call at 100 quotes; large pools no longer degrade to
  confidence order.
- Measurement apparatus: `fetch_paths()` records `abstained` as its own outcome.
- Consumer-facing `mcp/requirements.txt` floors `python-arango>=8.3.3`.

## v0.11.27 — 2026-09-01
- Docs only: README rewritten for the 2026-09 corpus rebuild — the corpus stated as it
  is, with the history moved into this file.

## v0.11.26 — 2026-09-01

Schema **3.0.0**. Baseline `baseline-2026-09` re-roots the diff chain.

> _"Strikes and gutters, ups and downs."_ Two breaking changes here — read them before you update.

- **BREAKING: a baseline restore now REPLACES the local collection.** It drops
  and recreates before applying. Previously `create_collection` was a no-op when
  the collection already existed and the restore path was create+upsert only, so
  a baseline applied to a populated install landed _beside_ what was already
  stored — two generations of every document. A fresh-scratch restore could
  never surface this, because the no-op branch only runs when the collection
  exists.
- **BREAKING: `SUPPORTED_SCHEMA_MAJOR` 2 → 3.** An install still on schema 2
  stops with `SchemaVersionError` rather than applying a 3.0.0 baseline under
  merge semantics. Fix is `embeddington-setup --yes`. The gate is
  `major > supported`, so older manifests still apply.
- **The diff chain was re-rooted.** `baseline-2026-09` is the new root with zero
  diffs. The eight diffs that chained onto the previous baselines were dropped,
  not compacted — they described the corpus this baseline replaces, and applying
  them on top would have layered old deltas onto new content.
- **Corpus counts** (`baseline-2026-07c` → `baseline-2026-09`):

  |          |     07c |      09 |
  | -------- | ------: | ------: |
  | vectors  | 171,733 |  70,102 |
  | entities | 338,804 | 355,523 |
  | edges    | 759,923 | 809,806 |

  The vector count falls because the previous corpus carried multiple
  generations of the same document — 37 of 40 sampled documents held more than
  one version of their content (producer-side issue). Fewer vectors, same
  documents: the corpus lost the duplicates, not the content. The 2026-09 corpus uses
  deterministic chunk ids plus a post-ingest prune, so each document is present
  exactly once. Measured on the frozen query set, stale-citation rate went
  0.7963 → 0.0000 and duplicate generations within a `top_k` went 35 → 0.

- **NEW: `EXTRA_QDRANT_COLLECTIONS`** (`mcp/config.py`), empty by default so
  consumers are unaffected. Adds `collection:embed_index` pairs to the allowlist
  for deployments holding the corpus under a different name. The two halves are
  different things — the right is the `/embed` index token that selects the
  encoder — and a mismatch raises nothing, since both encoders are 1024-dim.
  A score collapse is the only symptom.

## v0.9.0 — 2026-07-19

Closes #44 (response-ceiling gate re-tune) and delivers issue #37's
outstanding monotonicity criterion.

- BEHAVIORAL: `enrich`'s `edge_budget` default is now **60** (was 40). Final
  re-tune sweeps (`mcp/tests/battery_results/2026-07-20-pr6-final-sweep.{md,json}`
  and the identifier-cohort counterpart, `SWEEP_REPS=5`, both cohorts,
  v0.8.0 grounding-era envelope) measured mean gold-recall@budget (frozen
  cross-family labels, `top_k=5`, `dedup=on`) by `edge_budget`: 20→0.186,
  40→0.268, **60→0.281**, 80→0.248, 120→0.225. 60 is the best measured
  point (+0.013 over the previous default of 40) and the smallest
  `edge_budget` at the peak.
- Issue #37 (`raising edge_budget never decreases mean gold-recall`) is
  recorded **PARTIALLY MET**: monotone non-decreasing through
  `edge_budget=60`, then decreasing past it. This is consistent with a
  ceiling-mediated effect rather than a selection regression — the falloff
  coincides with `edge_budget` values where the response-ceiling trim is
  known to engage on essentially every query — but the committed data pins
  the correlation, not a proven mechanism. See
  `mcp/tests/gold/PR6-EVIDENCE.md` for the full monotonicity table.
- Calibration finding (informs the headroom bar, does not change shipped
  behavior): `budget.estimate_tokens`'s ÷3 heuristic was calibrated against
  a real tokenizer (tiktoken `cl100k_base` proxy) over every committed
  worst-case response dump. Result: the heuristic **overestimates** tokens
  by 19–26% on all 17 dumps (never underestimates) — `e = 0`, calibrated
  bar unchanged at 9000 estimated tokens. Separately, 0/15 `dedup=on` grid
  combos land at or under that 9000-token headroom bar (across the full
  grid, both cohorts, worst-case tokens range ~10,300–12,013; restricted
  to `edge_budget ≥ 40` it tightens to ≥11,900, essentially the 12,000
  ceiling) — the response-ceiling trim fills to just under the ceiling at
  `edge_budget ≥ 40` regardless of `top_k`, so the ≥25%-headroom bar is
  unmeetable there and cannot discriminate between grid points. This
  restates PR 1's Finding-1 with calibrated numbers (maintainer-authorized
  amendment, not a new deviation): headroom is a ceiling/chunk-size lever
  (`EMBEDDINGTON_MAX_RESPONSE_TOKENS`, `source_quote`/text length), not an
  `edge_budget` one — real payloads (~9.5–10k real tokens per the
  calibration) sit comfortably under the nominal ceiling even though the
  estimated-token headroom bar can't be met.
- Sweep-template honesty fixes (carried from the PR 1 final review):
  `battery_sweep.py`'s knee narration now recommends a default change
  rather than claiming one was applied when the shipped defaults are
  unchanged by a run (M1); the generated report title uses the run's
  actual `SWEEP_TAG` instead of a hardcoded date (M2); `CALL_COUNTS` now
  wraps `embed_batch` as well as `embed` (M3).
- Docs: `enrich`'s tool docstring, `mcp/RESPONSE_SHAPES.md`, and
  `mcp/server.py`'s `edge_budget` parameter description are rewritten with
  the measured v0.9.0 behavior (productive up to ~60, reduces relevance
  past it under the ceiling) in place of the pre-relevance-selection
  0.282→0.200 dilution phrasing from PR 2, which described a different,
  now-superseded selector.
- Committed alongside: the final fixed-11 sweep
  (`2026-07-20-pr6-final-sweep.{md,json}`), the final identifier-cohort
  sweep (`2026-07-20-pr6-final-identifier-sweep.{md,json}`), and both
  sweeps' worst-response calibration dumps.

## v0.8.0 — 2026-07-19

Closes #47 (empty/weak-retrieval guard: an explicit `grounding` signal so a
confident-looking `enrich` response can be told apart from one that didn't
actually find what was asked).

- BEHAVIORAL: `enrich`'s envelope gains a new `grounding` key — `tier`
  (`"ok"` / `"weak"` / `"none"`) plus `reasons` — classified from the FINAL
  (post-ceiling-trim) response content by the pure `mcp/grounding.py`
  classifier, not the pre-trim intermediate. `none` is zero post-threshold
  chunks AND zero KG edges (both reason constants); `weak` is not-none plus
  either a query-extracted identifier absent from every chunk/edge quote or
  exactly one retrieval half empty (reasons name the identifier(s)/empty
  half); `ok` is otherwise (`reasons: []`). See `mcp/RESPONSE_SHAPES.md`.
- Guards the issue #47 incident class, reproduced and live-verified in
  `mcp/tests/gold/PR5-EVIDENCE.md`: "What is the sn_zz_fake_table used for?"
  returns 5 on-topic chunks and 0 KG edges — a full-looking result — but the
  asked-for table doesn't exist anywhere in the content. `grounding` now
  classifies this `weak`, with reasons "identifier(s) sn_zz_fake_table not
  found in any returned content" and "KG returned nothing for this query",
  instead of silently handing back a padded-looking envelope. Live gates
  (battery stack, shipped defaults, warm cache): the nonsense-query probe
  classifies `none` (0/0 chunks/edges); fixed-11 and the identifier cohort
  (`pm_project`) stay `ok` (`reasons: []`, no fake identifiers in payload).
- The `enrich` tool description now instructs callers directly: 'On
  grounding.tier "none" or "weak", say what was not found rather than
  answering from prior knowledge — never present an identifier that is not
  in the returned content.'
- Regression tests pin the incident class
  (`test_enrich_grounding_weak_when_asked_identifier_absent`) and that
  classification happens on what the caller actually receives, not an
  earlier intermediate (`test_grounding_reflects_post_trim_not_pre_trim_content`
  — an order-swap mutant fails it).
- Scope: classification is observation-only — no selection, threshold, or
  lane behavior changed (diff touches enrich envelope assembly, the
  classifier module, the tool description, and tests only). `vector_search`
  is unchanged: no `grounding` key, no warnings channel — recorded follow-up
  from PR 4's review.

## v0.7.0 — 2026-07-19

Closes #38 (hybrid vector retrieval: a lexical MatchText lane for
identifier-style tokens, fused with the dense lane by reciprocal-rank
fusion, plus a minimum-score floor on the dense lane).

- Vector retrieval (`vector_search`'s `results`, `enrich`'s `vector_chunks`)
  is now hybrid: the dense (cosine) lane is merged via reciprocal-rank
  fusion with a lexical lane per identifier-like token found in the query
  (snake_case or dotted, e.g. `cmdb_rel_ci`, `com.snc.discovery`, capped at
  3 tokens). Qdrant's word tokenizer splits identifiers on
  underscores/punctuation, so the lexical lane post-filters to chunks
  containing the **literal** token (case-insensitive) before fusion.
  Measured: the identifier query cohort gets a literal-match chunk in its
  fused top-5 **4/4** live. See `mcp/tests/gold/PR4-EVIDENCE.md`.
- New `EMBEDDINGTON_SCORE_THRESHOLD` env knob (default `0.50`, measured —
  legitimate battery queries bottom out around 0.56, nonsense probes top
  out around 0.45): the dense lane drops chunks scoring below it instead of
  padding weak matches in to hit `top_k`/`limit`. BEHAVIORAL:
  `vector_search`/`enrich` can now legitimately return **fewer** results
  than requested. Measured: a nonsense-query probe went from 5 padded
  chunks at threshold `0.0` to 0 at the shipped `0.50`.
- Lexical lane depth is `max(top_k*2, 25)`, not just `top_k*2` — measured:
  common-subtoken identifiers (`pm_project` → `{pm, project}`) push a
  literal-token chunk as deep as rank 14–23 in the subtoken-filtered lane,
  so a shallower fetch was post-filtering to empty for them.
- New consumer-local `chunk_text` full-text index (never part of the
  published baseline/diff snapshots): the server ensures it at every start
  and lazily re-checks (at most once per 60s per process) when not yet
  `"ready"`, self-healing after a baseline restore recreates the Qdrant
  collection and drops it. New standalone `ensure-index` command
  (`embeddington-consume ensure-index`), and a baseline import now warms it
  automatically as part of the restore (measured: 152,191/152,194 points
  materialized in ~3m30s on the reference stack). _Later changed: the server
  only looks at the index now. The install and the updates build it._
- BEHAVIORAL: when the `chunk_text` index isn't `"ready"` (`"building"`,
  `"absent"`, or `"unavailable"`) and the query itself contains identifier
  tokens, the lexical lane is skipped for that call. `enrich`'s `warnings`
  gets the exact string `"lexical lane degraded — chunk_text index not
ready"` — never a silent drop when the caller might have expected a
  literal-token hit. `vector_search` has no `warnings` channel; it signals
  the same degradation only implicitly, via a dense-lane-only `results`
  list.
- Fixed-11 gold-recall, paired against v0.6.0: 10/11 non-worse (mean
  0.283→0.268). The one dip, `control_no_hints_snake`, is explained in
  `PR4-EVIDENCE.md`: the query's own identifier token changed its fused
  chunk mix, which shifted which KG edges the response-ceiling trim kept —
  a KG-side dip that buys a vector-side gain the KG metric doesn't see.
- `hub_discovery`/`hub_cmdb` (deferred from `v0.6.0` on the thesis that the
  lexical lane would fix them) are recorded **FAILED, not re-deferred**:
  their phrasing carries no identifier tokens, so PR 4's mechanism
  structurally cannot reach them. Maintainer-accepted measured limit;
  follow-up filed as
  [#52](https://github.com/whiffernet/embeddington/issues/52) (hub-entity
  queries need a relevance signal neither dense cosine nor lexical matching
  provides).

## v0.6.0 — 2026-07-19

Closes #36 (relevance-aware edge selection: two-phase diversity quota +
cosine relevance replaces confidence-only selection in `enrich`'s KG half).

- `match.edges[]` selection is now two-phase: a diversity quota (default
  `0.40` of a concept's slots, `EMBEDDINGTON_DIVERSITY_QUOTA`) picks the
  best edge per distinct predicate ranked by query relevance, then the
  remaining slots fill by relevance. Relevance is bge-m3 cosine similarity
  between each edge's `source_quote` and the query. Measured lift: mean
  gold-recall 0.130 -> 0.283 (2.2x) on the frozen gold set
  (`mcp/tests/gold/`), reviving four formerly-zero queries (`c1`,
  `hub_incident`, `control_no_hints_snake`, `hub_cmdb_rel_ci`); mean
  per-predicate recall 0.977. See `mcp/tests/gold/PR3-EVIDENCE.md`.
- New `EMBEDDINGTON_DIVERSITY_QUOTA` env knob (default `0.40`) — server
  config, not a tool parameter, same posture as
  `EMBEDDINGTON_MAX_RESPONSE_TOKENS`.
- Quote embeddings are fetched with one batched `embed_batch()` call per
  `enrich` (order-preserving, validated), served from a bounded in-process
  LRU cache. Honest cost: cold (CPU embed sidecar, no cache hits) 188ms ->
  ~12.2s at the shipped combo (~45ms/quote, up to ~300 pool quotes
  batch-embedded); warm (cache hit, or a GPU-backed embed service) back
  down to ~200ms, at or below the pre-change baseline.
- BEHAVIORAL: any embed failure degrades loudly to the legacy predicate-floor + confidence-fill order (byte-identical to `v0.5.1`) and adds the warning `"relevance scoring unavailable — selection degraded to confidence order"` to `warnings` — never a silent fallback.

## v0.5.0 — 2026-07-18

Closes #46 (measurement foundation: `updated_at` envelope surfacing, battery
instrumentation, frozen gold set, pre-change baseline).

- `updated_at` surfaced on KG nodes and edges in `enrich`/`kg_neighbors`/`kg_find_entities`
  (recency visible, not ranked; see RESPONSE_SHAPES.md).
- Battery instrumentation: JSON results, sub-call counts, repeated-run latency
  (median/IQR); frozen cross-model-validated gold set (`mcp/tests/gold/`, 121
  relevant of 2,765 pool edges, cross-family 2-of-3 majority) + committed
  pre-change baseline (mean gold-recall 0.130) with the PR 3 acceptance floor
  (≥0.280) pinned.

## v0.3.0 — 2026-07-17

Fixes #28 (enrich payloads exceeded the MCP client tool-result cap).

- `enrich`: response-level `edge_budget` (default 40 total — the sweep knee;
  see `mcp/tests/battery_results/2026-07-17-sweep.md`) with
  relevance-weighted allocation, concept dedup (same-name entity variants
  expand once, all facets merged), predicate-diversity selection,
  explicit `truncation`/`suggest`, per-concept error scoping, `predicates`
  filter (validated, case-insensitive), snake_case regex fallback.
- Server-side response ceiling `EMBEDDINGTON_MAX_RESPONSE_TOKENS`
  (default 12000 est-tokens) trims the WHOLE response deterministically
  with per-concept floors. The trim prunes orphan nodes: dropping an edge
  also removes any node it leaves without a surviving edge, so `match.nodes`
  always equals the endpoints of `match.edges` and the freed node-tokens are
  reused for edges — fixing an edge-count inversion where a larger
  `edge_budget` overshot the ceiling and returned FEWER edges.
- `kg_neighbors`: explicit `truncation` object.
- `kg_find_entities`: entities now carry `degree`.
- BEHAVIORAL: `top_k` default 10→5; default edge volume ~10× smaller.
  See RESPONSE_SHAPES.md callout.
