#!/usr/bin/env bash
# embeddington one-line installer — the thin bootstrap.
#
#   curl -fsSL https://raw.githubusercontent.com/whiffernet/embeddington/main/install.sh | bash
#
# Deliberately boring: check prerequisites, clone, venv, pip install, then exec the
# app (`embeddington`; --plain: the plain wizard), which owns everything interesting. Errors print a
# stable EMB-nn code; docs/troubleshooting.md is keyed on them.
# Options go after `bash -s --` when piped (`--help` lists them): --yes (unattended, the
# same as EMBEDDINGTON_YES=1), --plan --json (the plan as JSON; changes nothing) and
# --answers FILE (install with those answers; the result as JSON), --background (with
# --answers: leave the install running and come back) and --plain (the plain text wizard,
# not the app). Install dir:
# EMBEDDINGTON_INSTALL_DIR (default ~/embeddington). Clone source override (CI):
# EMBEDDINGTON_CLONE_URL.
set -euo pipefail

CLONE_URL="${EMBEDDINGTON_CLONE_URL:-https://github.com/whiffernet/embeddington.git}"
# A URL's scheme and userinfo (user:password@ or token@), for `sed -E`, which reads it the
# same on BSD (macOS) and GNU: bracket classes only, no \s, no bound over 255 (BSD's
# RE_DUP_MAX). redact_secrets and CLONE_URL_SHOWN both use it, and installer/runlog.py
# is the same reading but for one count, below (one table and thousands of generated
# lines in tests/test_install_sh.py go through both). The userinfo is pieces that each
# end at an @, as many in a row as sed can match, and only a space ends a piece. A piece
# is any of:
#   - text with no / in it (a user, a token, user:password, or one of several @s);
#   - text with a : before its first /, then URL_PASSWORD: a password holding a raw /
#     (user:pa/ss@host) at any length, with no : followed by // (the start of the next
#     URL), so it never runs on into it;
#   - text with a : before its first /, then URL_SHORT_PASSWORD: up to 256 bytes, ://
#     included (255 and one more, to stay within RE_DUP_MAX). Bytes, since sed runs
#     under LC_ALL=C (an é is two), where runlog counts 256 characters. That is the one
#     place the two part: a password of many non-ASCII characters holding :// can show
#     here and be hidden there (tests/test_install_sh.py, _LAUNCHER_COUNTS_BYTES).
# So a path@ref (host/repo.git@v1) ends the userinfo, its / coming before any :, and a
# port with a later @ in the path (host:8080/x@y) reads as a password with a raw /, so
# it is hidden too. Not hidden, on purpose (tests/test_install_sh.py, _KNOWN_LIMITS): a
# password holding a space, a token or user holding a raw /, a password holding a raw @
# and then a raw /, and a password over 256 bytes that holds :// or starts with // (the
# : before it making a ://).
URL_PASSWORD='((:|/:)*/?[^:/@[:space:]][^:@[:space:]]*:)*(:|/:)*/?([^:/@[:space:]][^:@[:space:]]*)?'
URL_SHORT_PASSWORD='[^@[:space:]]{0,255}[^@[:space:]]?'
URL_USERINFO="([A-Za-z][A-Za-z0-9+.-]*://)(([^/@[:space:]]*|[^/:@[:space:]]*:${URL_PASSWORD}|[^/:@[:space:]]*:${URL_SHORT_PASSWORD})@)+"
# The clone URL as it may be printed. A CI mirror's URL can carry credentials, and the
# EMB-13 cards name the URL: on stderr and, with --plan --json or --answers, in the
# document on stdout. The userinfo shows as ***. LC_ALL=C, as in redact_secrets: only an
# ASCII space ends the URL, and a byte that isn't UTF-8 can't stop BSD sed (and with it,
# under set -e, the script).
CLONE_URL_SHOWN="$(printf '%s' "$CLONE_URL" | LC_ALL=C sed -E "s#^$URL_USERINFO#\\1***@#")"
# Must match installer/errors.py's ANCHOR_BASE (pinned by tests/test_readme_pins.py).
ANCHOR="https://github.com/whiffernet/embeddington/blob/main/docs/troubleshooting.md#"
# The uv release fetched to install Python 3.12 when the machine has no 3.12+ (and no uv).
UV_VERSION="0.13.13"
# Plan mode may download uv, a Python and the planning code here, and nowhere else.
CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/embeddington"
# The documented one-liner: the README, --help and the no-terminal guidance all show it.
ONE_LINER="curl -fsSL https://raw.githubusercontent.com/whiffernet/embeddington/main/install.sh | bash"

say()  { printf '%s\n' "$*"; }
# In the JSON modes the card also goes out as the run's one document (json_error).
fail() { # fail EMB-nn "friendly" "fix"
  printf '\n  ✗  %s\n\n     Fix: %s\n\n     [%s]  %semb-%s\n' \
    "$2" "$3" "$1" "$ANCHOR" "${1#EMB-}" >&2
  if [ -n "${JSON_KIND:-}" ]; then json_error "$1" "$2" "$3"; fi
  exit 1
}

# way_out DIR: the fix for a clone that git can't update. -u: a pull that stopped halfway
# leaves new files, too, and git refuses while they are there. DIR is quoted, so that the
# command can be pasted: the replacement in quotes and the assignment without, as in
# json_string. No git pull: it deletes ignored files without a word.
way_out() {
  local dir="$1" quote="'" escaped="'\\''"
  case "$dir" in
    *[!a-zA-Z0-9_./-]*)
      dir=${dir//$quote/"$escaped"}
      dir="'$dir'"
      ;;
  esac
  printf '%s %s %s %s %s' \
    "cd $dir && git stash push -u && git fetch &&" \
    "git merge --ff-only --no-overwrite-ignore FETCH_HEAD, then re-run the installer." \
    "Your own edits and added files are then in git's stash;" \
    "how to get them back:" \
    "${ANCHOR}embeddington-doesnt-start-since-an-update-stopped-halfway"
}

# newest_code DIR: git pull --ff-only, unless it would delete a file of theirs without a word.
# As installer/engine/pull.py, which says why; tests/installer/engine/test_pull.py runs both
# through one table. The lock is the one an update holds while it writes.
newest_code() {
  local git_dir heads new name how=literal below=() lost
  git_dir=$(git -C "$1" rev-parse --absolute-git-dir) || return 1
  for name in 1 2 3; do # again when another fetch emptied the file, or added to it
    git -C "$1" fetch || return 1
    heads=$(cat "$git_dir/FETCH_HEAD" 2>/dev/null) || heads=""
    new=$(LC_ALL=C sed -n $'s/\t\t.*//p' <<< "$heads" | sort -u) || return 1
    [ -n "$heads" ] || new="none, or several"
    case "$new" in *[!0-9a-f]*) ;; *) break ;; esac
  done
  case "$new" in
    *[!0-9a-f]*)
      say "git found no version or several. Try again: something else may be fetching in $1."
      say "If it stays, this shows more than one for a branch:"
      say "  git config --get-regexp '^branch.*merge$'"
      return 1 ;;
    "") # git says why it can't. With an index that it can't write to, and no cleaning up, it
      # changes nothing.
      GIT_INDEX_FILE="$git_dir/embeddington-nowhere/index" git -C "$1" -c gc.auto=0 \
        -c maintenance.auto=false pull --ff-only --no-rebase
      return ;;
  esac
  [ "$(git -C "$1" config --type=bool core.ignoreCase)" = true ] && how=icase,literal
  while IFS= read -r -d '' name; do below+=(":($how)$name/"); done \
    < <(git -C "$1" diff-tree -r -z --no-renames --diff-filter=AD --name-only HEAD "$new")
  {
    "$PY" -I -c 'import fcntl, os, signal
signal.signal(signal.SIGALRM, lambda *_: os._exit(75)); signal.alarm(60)
fcntl.flock(9, fcntl.LOCK_EX)' \
      || [ $? -ne 75 ] || { say "Another update is still writing in $1."; return 1; }
    # .git is never in the index: without a name git would list all that is staged.
    lost=$(git -C "$1" diff-index --cached --no-renames --diff-filter=d --name-only HEAD \
      -- .git ${below[@]+"${below[@]}"}) || return 1
    [ -z "$lost" ] || { say "The new version would delete what you staged:" "$lost"; return 1; }
    git -C "$1" merge --ff-only --no-overwrite-ignore "$new" 9<&-
  } 9< "$git_dir"
}

# --- Flags ----------------------------------------------------------------------
# Read before anything prints: --help and a usage error show no logo, and with
# --plan --json even the logo has to go to stderr.
usage() {
  printf 'Usage: %s -s -- [options]\n' "$ONE_LINER"
  cat <<'EMB_USAGE'

With no options it installs, asking a few questions in your terminal.

  --yes            Install with the recommended answers, asking nothing
                   (the same as EMBEDDINGTON_YES=1).
  --plan --json    Print what it would do as one JSON document. Changes nothing
                   but its cache: it may download uv, a Python, the planning code
                   and rich into ~/.cache/embeddington
                   ($XDG_CACHE_HOME/embeddington when that is set).
  --answers FILE   Install with your answers to the plan's questions (a JSON object
                   in FILE), then print the result as one JSON document.
  --background     With --answers: start the install, leave it running and print a
                   JSON document that says how to ask after it.
  --plain          Use the plain text wizard instead of the app.
  --help           Show this help.
EMB_USAGE
}

usage_error() {
  printf 'install.sh: %s\n\n' "$1" >&2
  usage >&2
  exit 2
}

# expand_home PATH — print PATH with a leading ~ that no shell expanded (a typed answer, a
# quoted variable, or the file in --answers=~/a.json) made $HOME: ~ alone, or ~/... .
# ~name/... (another user's home) is refused, printing nothing and returning 1: looking
# that home up would take eval, so the callers stop and say so instead. Defined here
# because parse_flags uses it, at the top level.
expand_home() {
  case "$1" in
    "~" | "~"/*) printf '%s' "$HOME${1#\~}" ;;
    "~"*) return 1 ;;
    *) printf '%s' "$1" ;;
  esac
}

# parse_flags [args...] — sets PLAN, JSON, YES, PLAIN, ANSWERS and BACKGROUND. Exits 0 after
# --help, 2 on a usage error. --plan wins over --answers and --yes, as it does for
# `embeddington install`.
parse_flags() {
  PLAN=0
  JSON=0
  ANSWERS=""
  PLAIN=""
  BACKGROUND=""
  YES="${EMBEDDINGTON_YES:-}"
  # Read by fail and on_exit: this run's own, never whatever the environment held.
  JSON_KIND=""
  JSON_SENT=""
  BOOTSTRAP_LOG=""
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --plan) PLAN=1 ;;
      --json) JSON=1 ;;
      --yes) YES=1 ;;
      --plain) PLAIN=1 ;;
      --background) BACKGROUND=1 ;;
      --answers)
        if [ "$#" -lt 2 ]; then usage_error "--answers needs a file: --answers FILE"; fi
        case "$2" in "" | -*) usage_error "--answers needs a file: --answers FILE" ;; esac
        ANSWERS="$2"
        shift
        ;;
      --answers=*)
        ANSWERS="${1#--answers=}"
        if [ -z "$ANSWERS" ]; then usage_error "--answers needs a file: --answers FILE"; fi
        ;;
      -h | --help)
        usage
        exit 0
        ;;
      *) usage_error "unknown option: $1" ;;
    esac
    shift
  done
  if [ "$PLAN" = 1 ] && [ "$JSON" != 1 ]; then
    usage_error "--plan prints JSON, so it needs --json too: --plan --json"
  fi
  if [ -n "$BACKGROUND" ] && { [ -z "$ANSWERS" ] || [ "$PLAN" = 1 ]; }; then
    usage_error "--background goes with --answers FILE, and not with --plan"
  fi
  if [ "$JSON" = 1 ] && [ "$PLAN" != 1 ] && [ -z "$ANSWERS" ]; then
    usage_error "--json goes with --plan or --answers"
  fi
  # The launcher moves into the clone before it hands the file on: keep the name usable.
  # A ~name/ file stays as typed, for answers_dir to refuse.
  ANSWERS="$(expand_home "$ANSWERS" || printf '%s' "$ANSWERS")"
  case "$ANSWERS" in "" | /* | "~"*) ;; *) ANSWERS="$PWD/$ANSWERS" ;; esac
}

# JSON modes (--plan, --answers): the real stdout moves to fd 3, kept for the one document
# at the end, and fd 1 becomes stderr, so the banner, the notes and every subprocess's
# output land there. Only the final exec writes to fd 3, unless the launcher itself stops
# first: then its card is the document (fail, json_error), and a stop with no card (a
# set -e stop) is EMB-99's (on_exit).
json_streams() {
  exec 3>&1 1>&2
  if [ "$PLAN" = 1 ]; then JSON_KIND="install-plan"; else JSON_KIND="install-result"; fi
  trap on_exit EXIT
}

# json_string TEXT — set JSON_STRING to TEXT as a JSON string, quotes included. Pure bash,
# 3.2 too: backslash and double quote are escaped, and every control character becomes
# \n, \r, \t or \u00XX. Each replacement is quoted, or bash 5.2 reads a backslash in it as
# an escape (patsub_replacement); the assignments are unquoted, or bash 3.2 keeps those
# quotes in the result.
json_string() {
  _js=$1
  _jb=\\
  _js=${_js//"$_jb"/"$_jb$_jb"}
  _js=${_js//\"/"$_jb\""}
  _js=${_js//$'\n'/"${_jb}n"}
  _js=${_js//$'\r'/"${_jb}r"}
  _js=${_js//$'\t'/"${_jb}t"}
  _ji=1
  while [ "$_ji" -lt 32 ]; do
    case "$_ji" in
      9 | 10 | 13) ;;
      *)
        _jc=$(printf '%b' "\\0$(printf '%03o' "$_ji")")
        _jr=$(printf '%su%04x' "$_jb" "$_ji")
        _js=${_js//"$_jc"/"$_jr"}
        ;;
    esac
    _ji=$((_ji + 1))
  done
  JSON_STRING=\"$_js\"
}

# json_error EMB-nn "friendly" "fix" — the error document on fd 3 (the real stdout). Its
# error is the engine's card (installer/engine/cards.py card()), field for field; the
# launcher has no fix command or evidence to give.
json_error() {
  json_string "$2"
  _summary=$JSON_STRING
  json_string "$3"
  JSON_SENT=1
  printf '{"schema": 1, "kind": "%s", "error": {"code": "%s", "summary": %s, "fix": %s, ' \
    "$JSON_KIND" "$1" "$_summary" "$JSON_STRING" >&3
  printf '"fix_command": null, "repair": null, "evidence": null, "anchor": "%semb-%s"}}\n' \
    "$ANCHOR" "${1#EMB-}" >&3
}

# on_exit — the EXIT trap. Removes this run's bootstrap log, if there is one. In the JSON
# modes, a run that stopped without a card still leaves its one document: EMB-99's. (A
# failed exec skips EXIT traps, so plan_mode checks what it execs first.) The exit status
# is otherwise left as it was.
on_exit() {
  _status=$?
  if [ -n "${BOOTSTRAP_LOG:-}" ]; then rm -f "$BOOTSTRAP_LOG"; fi
  if [ "$_status" != 0 ] && [ -n "${JSON_KIND:-}" ] && [ -z "${JSON_SENT:-}" ]; then
    fail EMB-99 "The installer stopped before it finished (exit status $_status)." \
      "The lines above say what went wrong. Fix that, then re-run."
  fi
}

# --- TTY: prompts must come from the terminal, not the curl pipe -------------
# Attempt a real open: permission bits ([ -r /dev/tty ]) pass in containers and
# daemons that have no controlling terminal, where any actual open fails (ENXIO)
# and a later `< /dev/tty` redirect would kill the script.
has_terminal() {
  { : < /dev/tty; } 2>/dev/null
}

# check_terminal — sets INTERACTIVE. With no terminal and nothing saying what to do, there
# is nobody to answer the questions, so say how to run it instead and stop with exit 2,
# like any usage error. (This used to be EMB-10, which stays registered for old links.)
check_terminal() {
  INTERACTIVE=0
  if has_terminal; then
    INTERACTIVE=1
    return 0
  fi
  if [ -n "$YES" ] || [ "$PLAN" = 1 ] || [ -n "$ANSWERS" ]; then return 0; fi
  printf '%s\n' \
    "No terminal here, so I can't ask you anything. Pick one:" \
    "" \
    "  See what I'd do (changes nothing):" \
    "    $ONE_LINER -s -- --plan --json" \
    "" \
    "  Install with the recommended answers:" \
    "    $ONE_LINER -s -- --yes" \
    "" \
    "  AI assistants: https://raw.githubusercontent.com/whiffernet/embeddington/main/docs/agents.md" >&2
  exit 2
}
# NOTE: this script must stay bash-3.2 clean (stock macOS) — in particular, never
# expand a possibly-empty array with "${ARR[@]}" under set -u (aborts before bash 4.4).

# --- Banner ---------------------------------------------------------------------
# Printed FIRST, before any check runs. With `curl | bash` the whole script is
# downloaded before execution, so this appears the instant the command is accepted —
# previously the first thing a user saw was a bare location prompt, and the logo only
# arrived after the venv build, which is the slowest step in the run.
#
# The art is duplicated from installer/ui.py because install.sh runs before the clone
# exists and has nothing to read it from. tests/test_install_sh.py pins the two copies
# against each other; a quoted heredoc keeps the backslashes and the backtick in row 3
# literal.
QUOTES=(
  "The Dude abides."
  "Careful, man, there's a beverage here!"
  "New information has come to light, man."
  "This is a very complicated case. A lotta ins, a lotta outs."
  "Yeah, well, that's just, like, your opinion, man."
)

show_banner() {
  cyan=""; dim=""; off=""
  if [ -t 1 ]; then cyan=$'\033[1;36m'; dim=$'\033[2m'; off=$'\033[0m'; fi
  printf '%s' "$cyan"
  cat <<'EMB_BANNER'

  ___ __  __ ___ ___ ___  ___ ___ _  _  ___ _____ ___  _  _
 | __|  \/  | _ ) __|   \|   \_ _| \| |/ __|_   _/ _ \| \| |
 | _|| |\/| | _ \ _|| |) | |) | || .` | (_ | | || (_) | .` |
 |___|_|  |_|___/___|___/|___/___|_|\_|\___| |_| \___/|_|\_|
EMB_BANNER
  printf '%s\n' "$off"
  printf '  embeddington — the knowledge graph that ties the room together\n'
  # Rotate on the PID, exactly as the wizard does. The array is a non-empty literal, so
  # indexing it is safe under `set -u` on stock macOS bash 3.2.
  printf '  %s"%s"%s\n\n' "$dim" "${QUOTES[$(( $$ % ${#QUOTES[@]} ))]}" "$off"
}

# --- The top level, part one: flags, streams, terminal, banner -------------------
parse_flags ${1+"$@"}
if [ "$PLAN" = 1 ] || [ -n "$ANSWERS" ]; then json_streams; fi
check_terminal
show_banner

# --- Prerequisites ------------------------------------------------------------
# installed_uv — where uv's own installer puts uv when told nothing more (its order:
# UV_INSTALL_DIR, XDG_BIN_HOME, XDG_DATA_HOME/../bin, ~/.local/bin). Prints the path, or
# fails when none of them has one.
installed_uv() {
  for _uv_dir in "${UV_INSTALL_DIR:-}" "${XDG_BIN_HOME:-}" \
    "${XDG_DATA_HOME:+$XDG_DATA_HOME/../bin}" "$HOME/.local/bin"; do
    if [ -n "$_uv_dir" ] && [ -x "$_uv_dir/uv" ]; then
      printf '%s' "$_uv_dir/uv"
      return 0
    fi
  done
  return 1
}

# ensure_uv — sets UV to a uv binary, downloading the pinned release when there is none.
# Installing, uv goes where its installer puts it (~/.local/bin), and UV_NO_MODIFY_PATH=1
# keeps it out of every shell profile. Planning, it goes into $CACHE/uv instead, with the
# rest of what plan mode downloads (UV_UNMANAGED_INSTALL also skips profiles and the
# installer's receipt). Never fails the run itself: the caller turns failure into EMB-12.
ensure_uv() {
  if UV="$(command -v uv)"; then return 0; fi
  if UV="$(installed_uv)"; then return 0; fi
  if [ "$PLAN" = 1 ] && [ -x "$CACHE/uv/uv" ]; then
    UV="$CACHE/uv/uv"
    return 0
  fi
  say "  No Python 3.12+ here, so fetching uv $UV_VERSION from astral.sh to install one ..."
  if [ "$PLAN" = 1 ]; then
    mkdir -p "$CACHE" || return 1
    curl -LsSf "https://astral.sh/uv/${UV_VERSION}/install.sh" \
      | env UV_UNMANAGED_INSTALL="$CACHE/uv" UV_NO_MODIFY_PATH=1 sh || return 1
    UV="$CACHE/uv/uv"
  else
    curl -LsSf "https://astral.sh/uv/${UV_VERSION}/install.sh" \
      | env UV_NO_MODIFY_PATH=1 sh || return 1
    UV="$(installed_uv)" || return 1
  fi
  [ -x "$UV" ]
}

# find_python — sets PY to a Python 3.12+: the machine's own when it has one, otherwise
# 3.12 installed by uv. Installing, that lands in uv's usual folder, so the venv built on
# it outlives any cache cleanup; planning, plan_env has pointed uv at $CACHE. With
# UV_PYTHON_INSTALL_BIN=0 uv doesn't also put a python3.12 command in ~/.local/bin, which
# nobody asked for (and which plan mode must not write).
find_python() {
  PY=""
  for _candidate in python3.13 python3.12 python3; do
    if command -v "$_candidate" >/dev/null 2>&1 \
      && "$_candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,12) else 1)'; then
      PY="$_candidate"
      return 0
    fi
  done
  ensure_uv || return 1
  UV_PYTHON_INSTALL_BIN=0 "$UV" python install 3.12 || return 1
  PY="$("$UV" python find 3.12)" || return 1
  [ -n "$PY" ]
}

# Announced, because `git ls-remote` below can sit silently for a second or two on a slow
# link and dead air after a piped command reads as a hang.
check_prerequisites() {
  say "  Checking prerequisites ..."
  command -v git >/dev/null 2>&1 || fail EMB-11 "git is not installed." \
    "Install git (xcode-select --install on macOS; apt/dnf install git on Linux), re-run."
  find_python || fail EMB-12 "Python 3.12+ not found." \
    "Install Python 3.12+ (or let the installer fetch it through uv: check your network to astral.sh)"
  if ! git ls-remote --heads "$CLONE_URL" >/dev/null 2>&1; then
    fail EMB-13 "Can't reach the embeddington repository ($CLONE_URL_SHOWN)." \
      "Check your connection / proxy, then re-run."
  fi
}

# --- Where an existing install lives --------------------------------------------
# Mirrors consumer/state_paths.resolve_state_dir. Two implementations of one ladder is
# a drift risk, so tests/test_install_sh.py runs both and compares.
state_dir() {
  if [ -n "${EMBEDDINGTON_HOME:-}" ]; then printf '%s' "$EMBEDDINGTON_HOME"; return; fi
  if [ -n "${XDG_DATA_HOME:-}" ]; then printf '%s/embeddington' "$XDG_DATA_HOME"; return; fi
  printf '%s/.local/share/embeddington' "$HOME"
}

# --- The bootstrap journal ------------------------------------------------------
# This script's output used to go to <clone>/install.log while everything after it went
# to the wizard's own <state dir>/run.log (installer/runlog.py). Two files, in two
# places, written in two languages: a re-clone destroyed the first, EMB-14 named only
# the first, and asking a user for "the log" meant asking twice and usually getting the
# wrong one. There is now one file, and it lives where the nightly job writes and where
# a re-clone cannot reach it.
#
# Must match installer/runlog.py's SESSION_MARKER — tests/test_install_sh.py pins the
# two against each other, exactly as it does for the state_dir ladder above.
JOURNAL_MARKER="=== embeddington run"
JOURNAL_MAX_BYTES=200000

# Strip credentials embedded in URLs: user:password@ and a bare token@ alike.
#
# [CRITIC] run.log is documented as safe to share and users are told to send it when
# reporting a problem. pip echoes the index URL it was using when a resolve fails, and a
# corporate PIP_INDEX_URL / PIP_EXTRA_INDEX_URL routinely carries basic-auth — so this
# content cannot be appended raw. It has to happen here rather than in runlog.py: the
# wizard's Python does not exist yet at this point in the run. `sed -E` is the portable
# spelling across BSD (macOS) and GNU.
#
# LC_ALL=C: bytes are read as bytes, so only an ASCII space ends a URL, as in runlog.py,
# and a line that isn't valid UTF-8 can't stop BSD sed.
redact_secrets() {
  LC_ALL=C sed -E "s#$URL_USERINFO#\\1***REDACTED***@#g"
}

# None of the helpers below fails the run. This script is `set -euo pipefail`, so an
# unwritable state dir would otherwise abort an install over a log nobody had asked for;
# losing the journal is acceptable, losing the install is not (installer/runlog.py holds
# the same rule).

# journal_path — print the journal's path, the file made owner-only (0600) before anything
# is written to it, as runlog.py makes it: people are told to send it, and made under the
# usual umask it would be readable by everyone on the machine. One an older run left
# readable is tightened too. Returns 1, printing nothing, when the file can't be made.
journal_path() {
  _jdir="$(state_dir)"
  mkdir -p "$_jdir" 2>/dev/null || return 1
  (umask 077 && : >> "$_jdir/run.log") 2>/dev/null || return 1
  chmod 600 "$_jdir/run.log" 2>/dev/null || : # someone else's file: usable, not ours
  printf '%s' "$_jdir/run.log"
}

# journal_session — open this run's section. Once per run: the wizard writes its own
# header when it starts, and a header per line would make the file unreadable.
journal_session() {
  _jlog="$(journal_path)" || return 0
  printf '\n%s %s ===\n' "$JOURNAL_MARKER" "$(date +%Y-%m-%dT%H:%M:%S%z)" \
    >> "$_jlog" 2>/dev/null || return 0
}

# journal_note <text> — one line inside the current session. Same shape as runlog.note(),
# which masks a URL's userinfo too.
journal_note() {
  _jlog="$(journal_path)" || return 0
  printf '%s  %s\n' "$(date +%Y-%m-%dT%H:%M:%S%z)" "$1" | redact_secrets \
    >> "$_jlog" 2>/dev/null || return 0
}

# journal_append <file> <label> — record a file's tail under a labelled heading. Redacted
# first, then cut to size: a cut can land inside a URL, and what it keeps could start
# past the scheme the redaction looks for.
journal_append() {
  _jlog="$(journal_path)" || return 0
  {
    printf '%s\n' "--- $2 ---"
    redact_secrets < "$1" | tail -c "$JOURNAL_MAX_BYTES"
  } >> "$_jlog" 2>/dev/null || return 0
}

# clone_revision <dir> — the release this clone is on, a short SHA, or "unknown".
#
# Mirrors installer/update_record.clone_version(): `git describe --tags --always`, and
# deliberately not package metadata, which reports pyproject's version rather than the
# shipped release. `--depth 1` still fetches the tag pointing at HEAD, so a fresh clone
# describes as a real release rather than a bare SHA.
clone_revision() {
  _rev="$(git -C "$1" describe --tags --always 2>/dev/null || true)"
  _rev="$(printf '%s' "$_rev" | tr -d '\r\n')"
  if [ -n "$_rev" ]; then printf '%s' "$_rev"; else printf 'unknown'; fi
}

# journal_clone_state <dir> <pull-outcome> — record WHICH CODE this run is about to run.
#
# The gap this closes: a support report could not answer "what version were they
# running?" on its own. A stale clone was established by diffing an error string in the
# user's paste against main — which worked, and is not a method. Every report now
# identifies its own revision, whether or not anything went wrong.
journal_clone_state() {
  journal_note "clone $1 at $(clone_revision "$1") — code update: $2"
}

# pointer_install_dir — the folder the wizard recorded for this install, there or not.
pointer_install_dir() {
  pointer="$(state_dir)/install_path"
  [ -r "$pointer" ] || return 0
  head -n 1 "$pointer" 2>/dev/null | tr -d '\r\n'
}

# cron_install_dir — the folder in the nightly job's own `cd <path>`, there or not. It is
# all that installs from before the pointer have.
cron_install_dir() {
  cron_line="$(crontab -l 2>/dev/null \
    | grep -E 'embeddington-(setup|consume)' | head -n 1)" || cron_line=""
  # Parameter expansion rather than sed: the scheduled line is `… cd <path> && …`, and a
  # path may contain spaces (an iCloud Drive install lives under "Mobile Documents"), so
  # the field cannot be cut at the first space. `#* cd ` trims to the FIRST " cd " and
  # `%% &&*` keeps everything before the FIRST " &&" — spaces in between survive.
  case "$cron_line" in
    *" cd "*)
      from_cron="${cron_line#* cd }"
      printf '%s' "${from_cron%% &&*}"
      ;;
  esac
}

# The clone root of an existing install, or empty. Never fails the run.
recorded_install_dir() {
  recorded="$(pointer_install_dir)"
  if [ -n "$recorded" ] && [ -d "$recorded/.git" ]; then printf '%s' "$recorded"; return; fi
  recorded="$(cron_install_dir)"
  if [ -n "$recorded" ] && [ -d "$recorded/.git" ]; then printf '%s' "$recorded"; return; fi
  printf ''
}

# gone_install_dir — the folder an install was recorded in when there is no install there
# now (it was moved or deleted), or empty.
gone_install_dir() {
  if [ -n "$(recorded_install_dir)" ]; then return 0; fi
  recorded="$(pointer_install_dir)"
  if [ -z "$recorded" ]; then recorded="$(cron_install_dir)"; fi
  printf '%s' "$recorded"
}

# macOS blocks background jobs (cron, launchd) from reading these folders, so a clone here
# updates by hand forever while the nightly job silently does nothing. Case-folded: the
# default macOS filesystem is case-insensitive, so ~/documents is the same folder as
# ~/Documents.
is_protected_macos_path() {
  [ "$(uname -s)" = "Darwin" ] || return 1
  _lower="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
  _home="$(printf '%s' "$HOME" | tr '[:upper:]' '[:lower:]')"
  case "$_lower" in
    "$_home"/documents|"$_home"/documents/*) return 0 ;;
    "$_home"/desktop|"$_home"/desktop/*) return 0 ;;
    "$_home"/downloads|"$_home"/downloads/*) return 0 ;;
    "$_home"/library/mobile\ documents|"$_home"/library/mobile\ documents/*) return 0 ;;
  esac
  return 1
}

# --- Install location ----------------------------------------------------------
# default_install_dir — sets DEFAULT_DIR (EMBEDDINGTON_INSTALL_DIR, else the existing
# install, else ~/embeddington) and DEFAULT_NOTE, which says when it's the existing one.
# GONE_DIR is the folder an install was recorded in, when it isn't there any more.
default_install_dir() {
  DEFAULT_NOTE=""
  GONE_DIR="$(gone_install_dir)"
  if [ -n "${EMBEDDINGTON_INSTALL_DIR:-}" ]; then
    DEFAULT_DIR="$EMBEDDINGTON_INSTALL_DIR"
    return 0
  fi
  RECORDED="$(recorded_install_dir)"
  if [ -n "$RECORDED" ]; then
    DEFAULT_DIR="$RECORDED"
    DEFAULT_NOTE=" — your existing install"
  else
    DEFAULT_DIR="$HOME/embeddington"
  fi
}

# is_install FOLDER — is there an embeddington clone in it? A clone of anything else isn't.
is_install() { [ -d "$1/.git" ] && [ -f "$1/consumer/docker-compose.yml" ]; }

# ask_where_it_went — the recorded install folder is gone: ask where it is now, and set DIR
# to it. Fails when the person says it was deleted (Enter). Offering the default folder
# instead would make a second install, whose new password doesn't open the first one's data.
# `mv embeddington ~/tools` puts it in ~/tools/embeddington, so ~/tools finds it too.
ask_where_it_went() {
  {
    printf '\n  embeddington was installed in %s, but it is not there now.\n' "$GONE_DIR"
    printf '  If you moved it, type the folder it is in now. If you deleted it, press Enter.\n'
    printf '  (On a drive that is not connected? Stop with Ctrl-C, connect it, run this again.)\n'
  } > /dev/tty
  while :; do
    printf 'Where is it now? ' > /dev/tty
    read -r answer < /dev/tty || answer=""
    if [ -z "$answer" ]; then return 1; fi
    if _there="$(expand_home "$answer")"; then
      for _place in "$_there" "$_there/${GONE_DIR##*/}"; do
        if is_install "$_place"; then DIR="$(cd "$_place" && pwd)"; return 0; fi
      done
    fi
    printf '  There is no embeddington install in %s.\n' "$answer" > /dev/tty
  done
}

# note_gone_install — what a run that can't ask says instead, unless DIR is where it went.
note_gone_install() {
  if [ -z "$GONE_DIR" ] || is_install "$DIR"; then return 0; fi
  say "warning: embeddington was installed in $GONE_DIR, but it isn't there now."
  say "         If you moved it, stop and run this again with EMBEDDINGTON_INSTALL_DIR set to"
  say "         the folder it is in now. Going on makes a new install in $DIR."
}

# finish_move — after a move, point Claude, the nightly job and the embeddington command at
# the new folder. The app opens on an install that looks finished and never touches them, and
# an unattended install leaves Claude's entry alone. Never fatal. stdin is closed off: in a
# piped install it is the rest of this script.
finish_move() {
  if [ -z "$GONE_DIR" ] || [ ! -f consumer/.env ]; then return 0; fi
  _moved=0
  EMBEDDINGTON_BANNER_SHOWN=1 .venv/bin/embeddington-setup --moved < /dev/null || _moved=$?
  case "$_moved" in
    0) ;;
    # Only Claude Code on Windows is left. An update can't do that either.
    3) say "  !  Claude Code on Windows doesn't use $PWD yet. To finish, do what the lines above say." ;;
    *) say "  !  Not everything points at $PWD yet. To finish, run: embeddington update" ;;
  esac
}

# --- Plan mode (--plan --json) ----------------------------------------------------
# plan_env — plan mode may download, but only into $CACHE: uv's Pythons and cache, and
# pip's cache, follow it there instead of their usual homes in ~/.local/share and ~/.cache.
plan_env() {
  export UV_PYTHON_INSTALL_DIR="$CACHE/uv-python"
  export UV_CACHE_DIR="$CACHE/uv-cache"
  export PIP_CACHE_DIR="$CACHE/pip-cache"
  export PIP_DISABLE_PIP_VERSION_CHECK=1
}

# plan_mode — print the install plan on fd 3 (the real stdout) and change nothing at the
# install location. An existing install answers for itself. Otherwise the planning code is
# fetched into $CACHE/plan-src and run from a throwaway venv that holds only rich (all the
# engine's plan needs). -P, on every Python here, keeps the folder the user ran this from
# off sys.path, so nothing in it is imported. Never returns: it execs, or fails.
plan_mode() {
  default_install_dir
  install_folder "$DEFAULT_DIR"
  note_gone_install
  # Only an install that has the engine knows `install --plan --json`: an older one fails
  # with a usage error and prints nothing. And a venv whose Python is gone can't start
  # the command at all. Either way, plan from a fresh copy instead.
  if [ -d "$DIR/.git" ] && [ -f "$DIR/installer/engine/plan.py" ] \
    && [ -x "$DIR/.venv/bin/python" ] && [ -x "$DIR/.venv/bin/embeddington" ]; then
    say "  Found your install at $DIR, so asking it for the plan ..."
    exec "$DIR/.venv/bin/embeddington" install --plan --json 1>&3 3>&-
  fi
  if [ -d "$DIR/.git" ]; then
    say "  Your install at $DIR can't make a plan (it's older than the planner, or its Python is gone), so I'll use a fresh copy."
  fi
  plan_env
  check_prerequisites
  say "  Fetching the planning code into $CACHE (nothing else is changed) ..."
  mkdir -p "$CACHE"
  _src="$CACHE/plan-src"
  if ! { [ -d "$_src/.git" ] \
    && git -C "$_src" fetch --quiet --depth 1 "$CLONE_URL" HEAD \
    && git -C "$_src" reset --quiet --hard FETCH_HEAD; }; then
    rm -rf "$_src"
    git clone --quiet --depth 1 "$CLONE_URL" "$_src" \
      || fail EMB-13 "Can't download embeddington from $CLONE_URL_SHOWN." \
        "Check your connection / proxy, then re-run."
  fi
  _venv="$CACHE/plan-venv"
  if ! "$_venv/bin/python" -P -c 'import rich' >/dev/null 2>&1; then
    if ! { "$PY" -P -m venv --clear "$_venv" \
      && "$_venv/bin/python" -P -m pip install --quiet "rich>=13"; }; then
      fail EMB-14 "Couldn't set up the small Python environment the plan runs in ($_venv)." \
        "Fix the error shown above (often the python3-venv package is missing, or pypi.org can't be reached), then re-run."
    fi
  fi
  set -- -P -m installer.engine plan --json --launcher
  if [ "$DIR" != "$HOME/embeddington" ]; then set -- "$@" --install-dir "$DIR"; fi
  # The root holds installer and consumer; src holds the embeddington package they import.
  export PYTHONPATH="$_src:$_src/src"
  exec "$_venv/bin/python" "$@" 1>&3 3>&-
}

# --- Answers mode (--answers FILE) ------------------------------------------------
# read_answers FILE — prints "ok:<install_dir>" (empty when the file names none) or
# "error:<what's wrong>". The same checks the engine makes (installer/engine/plan.py),
# made here because the folder has to be known before there is a clone to run them in.
# install_dir must also start with / or ~/ (or be ~): the launcher clones before the
# engine runs, and a relative folder would mean one place here and another in the clone.
read_answers() {
  "$PY" -I - "$1" <<'EMB_ANSWERS'
import json
import sys

path = sys.argv[1]
try:
    with open(path, encoding="utf-8") as handle:
        doc = json.load(handle)
except OSError as exc:
    print(f"error:Couldn't read the answers file {path}: {exc.strerror or exc}.", end="")
    sys.exit(0)
except ValueError:
    print(f"error:The answers file {path} isn't valid JSON.", end="")
    sys.exit(0)
if not isinstance(doc, dict) or not all(isinstance(v, str) for v in doc.values()):
    print(f"error:The answers file {path} isn't one JSON object of text answers.", end="")
    sys.exit(0)
folder = {key.strip(): value.strip() for key, value in doc.items()}.get("install_dir")
if folder == "":
    print("error:The answer to install_dir is empty.", end="")
elif folder is not None and not (folder == "~" or folder.startswith(("/", "~/"))):
    # A relative folder would be cloned relative to here, then read relative to the clone.
    print(
        "error:The answer to install_dir must be a full folder path, starting with / or ~/"
        f" (got {folder}).",
        end="",
    )
else:
    print(f"ok:{folder or ''}", end="")
EMB_ANSWERS
}

# answers_dir — sets ANSWERS_DIR from the answers file (empty when it names no folder), or
# stops with EMB-73, the code the engine gives the same file, before anything is cloned.
# A file named ~name/... is refused here: parse_flags left it as typed (expand_home).
answers_dir() {
  case "$ANSWERS" in
    "~"*)
      fail EMB-73 "The answers file $ANSWERS is in another user's home (${ANSWERS%%/*}), which the installer doesn't look up." \
        "Give the file's full path, or start it with ~/ for a file in your own home, then re-run."
      ;;
  esac
  _reply="$(read_answers "$ANSWERS" 2>/dev/null)" || _reply=""
  case "$_reply" in
    ok:*) ANSWERS_DIR="${_reply#ok:}" ;;
    error:*)
      fail EMB-73 "${_reply#error:}" \
        'Write the file as one JSON object of text answers, like {"install_dir": "~/embeddington"}, then re-run.'
      ;;
    *)
      fail EMB-73 "Couldn't read the answers file $ANSWERS." \
        'Write the file as one JSON object of text answers, like {"install_dir": "~/embeddington"}, then re-run.'
      ;;
  esac
}

# install_folder FOLDER — sets DIR to the install folder, a leading ~ made $HOME
# (expand_home). A folder in another user's home (~name/...) stops with EMB-73, the code
# an answers file gets for an install_dir it can't use.
install_folder() {
  DIR="$(expand_home "$1")" || fail EMB-73 \
    "The install folder $1 is in another user's home (${1%%/*}), which the installer doesn't look up." \
    "Name the folder in full, or start it with ~/ for a folder in your own home, then re-run."
}

# --- A run that is already going ------------------------------------------------
# ask_run_is_going FOLDER — prints the run-started document when the install in FOLDER says
# a background run is going. The install's own Python and code answer, so the lock and the
# state folder are read in one place (installer/background.py, consumer/state_paths.py).
# For a run in a terminal or in the app it prints one whose "beside" names that run.
ask_run_is_going() {
  PYTHONPATH="$1:$1/src" "$1/.venv/bin/python" -P - <<'EMB_GOING'
import os
from pathlib import Path

from consumer import state_paths
from installer import background
from installer.engine import jsonout

state = state_paths.resolve_state_dir(os.environ, Path.home())
started = background.going(state)
if not started and hasattr(background, "going_in_front"):  # an older version has none
    beside = background.going_in_front(state)
    started = {"schema": 1, "kind": "run-beside", "beside": beside} if beside else None
if started:
    jsonout.emit(started)
EMB_GOING
}

# run_is_going FOLDER — is a background run going in the install in FOLDER? A second start
# must not pull code or rebuild the Python environment under that run. Sets RUN_STARTED to
# the document that says so. No when none is going, and also when it can't be asked (no
# environment yet, older code, a broken Python) or the answer isn't one JSON object.
run_is_going() {
  [ -x "$1/.venv/bin/python" ] || return 1
  RUN_STARTED="$(ask_run_is_going "$1" 2>/dev/null)" && [ -n "$RUN_STARTED" ] || return 1
  printf '%s' "$RUN_STARTED" | "$PY" -I -c \
    'import json, sys; sys.exit(not isinstance(json.load(sys.stdin), dict))' 2>/dev/null
}

# --- Two launchers at once --------------------------------------------------------
# Only one gets the code and builds .venv at a time; another one waits for it, and then goes
# on with what it built. The lock is on fd 8, so it lasts as long as this script or a pip that
# it started, however they end. macOS has no flock command, hence the Python; a lock it takes
# on fd 8 stays when it exits.
BUILD_WAIT_MINUTES=15

# lock_build MINUTES — 0 when the lock is ours, 75 when another launcher still has it after
# that long, anything else when nothing can be locked there.
lock_build() {
  "$PY" -I -c '
import fcntl, sys, time
end = time.monotonic() + 60 * float(sys.argv[1])
while True:
    try:
        fcntl.flock(8, fcntl.LOCK_EX | fcntl.LOCK_NB)
        sys.exit(0)
    except BlockingIOError:
        if time.monotonic() >= end:
            sys.exit(75)
        time.sleep(0.5)
' "$1" 2>/dev/null
}

# stopped_waiting CODE — fail when the Python that waits was killed. It isn't known then
# whether another launcher is building, and going on could build beside it.
stopped_waiting() {
  if [ "$1" -gt 128 ]; then
    fail EMB-94 "The check for another installer was stopped, so I'm not going on beside one." \
      "Wait until no other installer is running, then re-run this one."
  fi
}

# take_build_lock DIR — returns once nobody else is building. Sets BUILD_LOCK, and BUILT when
# the launcher it waited for has set up DIR. A state folder that takes no lock stops nothing.
take_build_lock() {
  local file got=0 dir
  BUILD_LOCK=""; BUILT=""
  dir="$(state_dir)"; file="$dir/setup.lock"
  mkdir -p "$dir" 2>/dev/null || return 0
  { : >> "$file"; } 2>/dev/null || return 0
  exec 8>> "$file"
  lock_build 0 || got=$?
  stopped_waiting "$got"
  if [ "$got" = 75 ]; then
    say "Another installer is setting up embeddington. Waiting for it, for up to $BUILD_WAIT_MINUTES minutes ..."
    got=0
    lock_build "$BUILD_WAIT_MINUTES" || got=$?
    stopped_waiting "$got"
    if [ "$got" = 75 ]; then
      fail EMB-94 "Another installer is still setting up embeddington, after $BUILD_WAIT_MINUTES minutes." \
        "Wait until it is done, or stop it (Ctrl-C in its terminal). Then re-run the installer."
    fi
    if [ "$got" = 0 ] && [ "$(cat "$file" 2>/dev/null)" = "ready $1" ]; then BUILT=1; fi
  fi
  if [ "$got" != 0 ]; then exec 8>&-; return 0; fi
  BUILD_LOCK="$file"
  : > "$file"
}

# end_build_lock DIR — DIR is set up: say so to who waits, and let them go on. The unlock is
# needed beside the closing: git can leave a cleanup running that has fd 8, too.
end_build_lock() {
  if [ -z "$BUILD_LOCK" ]; then return 0; fi
  printf 'ready %s\n' "$1" > "$BUILD_LOCK" 2>/dev/null || :
  "$PY" -I -c 'import fcntl; fcntl.flock(8, fcntl.LOCK_UN)' 2>/dev/null || :
  exec 8>&-
}

# --- Handoff --------------------------------------------------------------------
# hand_off — exec what comes next, from the clone: with --answers, `embeddington install`
# applies them and prints the result on fd 3 (the real stdout), or with --background starts
# the run and prints how to ask after it; otherwise the app (or, with --plain, the plain
# wizard: ${PLAIN:+--plain} passes it on). The app only when stdout is a
# terminal too; with stdout piped or logged it is the plain wizard, as before the app.
# ${YES:+--yes} expands to nothing when unset — bash-3.2-safe (an empty array
# expansion under set -u would abort on stock macOS). Unattended mode never reads
# a prompt, so it never gets the /dev/tty redirect — headless boxes have none.
hand_off() {
  # The wizard prints the same banner when run on its own; it must not repeat it here.
  # Exported only into the exec'd process — a piped install leaves nothing behind in the
  # user's interactive shell.
  export EMBEDDINGTON_BANNER_SHOWN=1
  if [ -n "$ANSWERS" ]; then
    if [ -n "$BACKGROUND" ] && [ ! -f installer/background.py ]; then
      fail EMB-14 "The code in $PWD is too old to install in the background — your clone is probably outdated (did the git pull above fail?)." \
        "$(way_out "$PWD")"
    fi
    # Only a clone that has the engine takes --answers: an older one (its pull failed)
    # rejects the flag with a usage error and prints no document. The plan-mode check.
    if [ ! -f installer/engine/plan.py ]; then
      fail EMB-14 "The code in $PWD is too old to take answers — your clone is probably outdated (did the git pull above fail?)." \
        "$(way_out "$PWD")"
    fi
    exec .venv/bin/embeddington install --answers "$ANSWERS" ${BACKGROUND:+--background} --json 1>&3 3>&-
  fi
  if [ -z "$YES" ] && [ "$INTERACTIVE" -eq 1 ]; then
    # The app needs a terminal on stdout too: with stdout piped or logged (| tee, > file),
    # bare `embeddington` would only print the status report and install nothing.
    if [ -t 1 ]; then
      exec .venv/bin/embeddington ${PLAIN:+--plain} < /dev/tty
    fi
    exec .venv/bin/embeddington-setup < /dev/tty
  else
    exec .venv/bin/embeddington-setup ${YES:+--yes}
  fi
}

# --- The top level, part two -------------------------------------------------------
# Plan mode never comes back from here: it execs the plan, or fails.
if [ "$PLAN" = 1 ]; then plan_mode; fi

check_prerequisites

default_install_dir
DIR="$DEFAULT_DIR"
ASKED=""
if [ -n "$ANSWERS" ]; then
  answers_dir
  if [ -n "$ANSWERS_DIR" ]; then DIR="$ANSWERS_DIR"; fi
elif [ "$INTERACTIVE" -eq 1 ] && [ -z "$YES" ] && [ -z "${EMBEDDINGTON_INSTALL_DIR:-}" ]; then
  ASKED=1
  if [ -z "$GONE_DIR" ] || is_install "$DEFAULT_DIR" || ! ask_where_it_went; then
    printf 'Where should embeddington live? [%s%s] ' "$DEFAULT_DIR" "$DEFAULT_NOTE" > /dev/tty
    read -r answer < /dev/tty || answer=""
    if [ -n "$answer" ]; then DIR="$answer"; fi
  fi
fi
install_folder "$DIR"
if [ -z "$ASKED" ]; then note_gone_install; fi

# --- macOS: warn before a clone lands somewhere background jobs can't reach -------
if is_protected_macos_path "$DIR"; then
  if [ -d "$DIR/.git" ]; then
    # Already installed here. Offering to clone elsewhere would make a SECOND install,
    # which is worse than the problem — so explain and let them decide.
    say ""
    say "  !  $DIR is a macOS-protected folder."
    say "     Background jobs can't read it, so the nightly auto-update never runs — you"
    say "     will need to re-run this installer by hand to get updates. To fix it: move"
    say "     the folder somewhere like \$HOME/embeddington and run this installer again (it"
    say "     asks where the folder went)."
    say ""
  elif [ "$INTERACTIVE" -eq 1 ] && [ -z "$YES" ] && [ -z "$ANSWERS" ]; then
    say ""
    say "  !  macOS blocks background jobs from reading $DIR, so nightly auto-updates"
    say "     would silently never run from there."
    printf 'Install into %s/embeddington instead? [Y/n] ' "$HOME" > /dev/tty
    read -r relocate < /dev/tty || relocate=""
    case "$relocate" in
      [Nn]*) say "     Keeping $DIR — updates will need this installer run by hand." ;;
      *) DIR="$HOME/embeddington"; say "     Using $DIR." ;;
    esac
    say ""
  else
    say "warning: $DIR is a macOS-protected folder — nightly auto-updates will not run"
    say "         from there. Re-run this installer by hand to update, or reinstall to"
    say "         \$HOME/embeddington."
  fi
fi

# Before the next question, whose answer the launcher it waits for may change.
take_build_lock "$DIR"

# --- A second start ------------------------------------------------------------
# Answered here, at once: nothing in the running install is touched or needed again. An
# exit code of 0, with or without --background: what was asked for is being done.
if run_is_going "$DIR"; then
  # Nobody can follow or stop that one from here, so this isn't "being done" for a caller.
  BESIDE="$(printf '%s' "$RUN_STARTED" | "$PY" -I -c \
    'import json, sys; print(json.load(sys.stdin).get("beside") or "")' 2>/dev/null)" || BESIDE=""
  if [ -n "$BESIDE" ]; then
    fail EMB-94 "$BESIDE I'm leaving $DIR as it is." \
      "Wait until it has ended, then re-run. If it runs in another terminal, you can stop it there with Ctrl-C."
  fi
  say "An install or update is already running, so I'm leaving $DIR as it is."
  own_command="$(printf '%q' "$DIR/.venv/bin/embeddington")"
  say "  To see how it is going: $own_command status"
  # An older version can't stop it.
  if grep -q '^def stop(' "$DIR/installer/background.py" 2>/dev/null; then
    say "  To stop it: $own_command stop --background"
  fi
  if [ -n "$ANSWERS" ]; then printf '%s\n' "$RUN_STARTED" >&3; fi
  exit 0
fi

# --- Clone or refresh ----------------------------------------------------------
PULL_OUTCOME="cloned"
if [ -n "$BUILT" ]; then
  say "The other installer has set up $DIR, so I'm going on with that."
  PULL_OUTCOME="left to the installer that ran just before"
elif [ -d "$DIR/.git" ]; then
  if [ -n "$ANSWERS" ]; then
    say "Existing install found at $DIR — refreshing."
  else
    say "Existing install found at $DIR — refreshing (the wizard will offer update/repair/uninstall)."
  fi
  if newest_code "$DIR"; then
    PULL_OUTCOME="ok"
  else
    # Continuing is right — a clone that cannot fast-forward still installs and still
    # runs, and hard-stopping someone mid-debug is worse. But the old text said only
    # what happened, not what it MEANS, in one line that scrolls past inside a much
    # longer transcript. The consequence is that this run is not the code they think
    # they are getting: they re-run the documented fix, hit the identical bug, and
    # reasonably conclude it was never fixed. Wording tracks
    # update_record.code_is_stuck / cli._notice_if_stale, which say this for the
    # nightly path, rather than inventing a second vocabulary for one condition.
    PULL_OUTCOME="failed"
    say ""
    say "  !  Could not pull new code — this run uses the code already in $DIR,"
    say "     which is NOT the latest. Whatever is in the way (a local edit, an update"
    say "     that stopped halfway, a detached HEAD, a diverged branch) is named above or in:"
    say ""
    say "         git -C $DIR status"
    say ""
    say "     If embeddington no longer starts since an update stopped halfway:"
    say "     ${ANCHOR}embeddington-doesnt-start-since-an-update-stopped-halfway"
    say ""
  fi
elif [ -e "$DIR" ] && [ -n "$(ls -A "$DIR" 2>/dev/null)" ]; then
  fail EMB-16 "$DIR already exists, isn't empty, and isn't an embeddington clone." \
    "Pick a different location (EMBEDDINGTON_INSTALL_DIR=...), or move that directory aside."
else
  say "Cloning into $DIR ..."
  git clone --depth 1 "$CLONE_URL" "$DIR"
fi
cd "$DIR"

# Open this run's journal section and state, first thing, exactly which code follows.
journal_session
journal_clone_state "$DIR" "$PULL_OUTCOME"

# --- Venv + install -------------------------------------------------------------
if [ -z "$BUILT" ]; then say "Setting up the Python environment (a minute or two) ..."; fi
# TRUNCATED per run, deliberately. The old log was appended to across runs, and the
# ensurepip probe below grepped the whole thing — so a venv failure the user had already
# fixed kept matching, and any later pip error was misdiagnosed as a missing
# python3-venv forever after. Scoping the probe to this run's output is the fix.
# The template is required: bare `mktemp` is a usage error on BSD (macOS).
BOOTSTRAP_LOG="$(mktemp "${TMPDIR:-/tmp}/embeddington-bootstrap.XXXXXX")"
trap on_exit EXIT  # removes it; the one handler, so the JSON modes keep their fallback
# pip through the environment's python, never .venv/bin/pip: that script starts with the
# path the folder had when it was made, so it can't run once the folder has been moved.
if [ -z "$BUILT" ] && ! { "$PY" -m venv .venv \
       && .venv/bin/python -P -m pip install --quiet --upgrade pip \
       && .venv/bin/python -P -m pip install --quiet -e ".[setup]"; } > "$BOOTSTRAP_LOG" 2>&1; then
  journal_append "$BOOTSTRAP_LOG" "python environment bootstrap (failed)"
  tail -n 20 "$BOOTSTRAP_LOG" | redact_secrets >&2
  # Debian/Ubuntu/WSL2 ship python without the venv module — name the real fix.
  if grep -qi "ensurepip" "$BOOTSTRAP_LOG"; then
    fail EMB-14 "Python can't create a venv here — the python3-venv package is missing." \
      "sudo apt install python3-venv   (or python3.12-venv), then re-run the installer."
  fi
  fail EMB-14 "Python environment setup failed (last lines above; full log: $(state_dir)/run.log)." \
    "Fix the pip error shown, then re-run the installer."
fi
journal_append /dev/null "python environment bootstrap: ok"

# pip exits 0 even when the [setup] extra doesn't exist (stale clone after a failed
# pull) — verify the wizard actually landed before exec'ing into nothing.
if [ ! -x .venv/bin/embeddington-setup ]; then
  fail EMB-14 "The setup wizard wasn't installed — your clone is probably outdated (did the git pull above fail?)." \
    "$(way_out "$DIR")"
fi
if [ -n "$ANSWERS" ] && [ ! -x .venv/bin/embeddington ]; then
  fail EMB-14 "The embeddington command wasn't installed — your clone is probably outdated (did the git pull above fail?)." \
    "$(way_out "$DIR")"
fi

# exec REPLACES this process, so the EXIT trap never runs — clean up by hand or the
# bootstrap temp file leaks on every successful install.
rm -f "$BOOTSTRAP_LOG"
trap - EXIT
end_build_lock "$DIR"
finish_move
hand_off
