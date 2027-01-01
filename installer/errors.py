"""Single registry of every EMB-nn error the installer can raise.

The code is the stable, greppable contract between a failing install and the
troubleshooting guide: every registered code has an `### EMB-nn` heading in
docs/troubleshooting.md (pinned by tests/test_readme_pins.py, which also pins the
anchor below to that file). install.sh hard-codes EMB-11..EMB-16 (the codes
reachable before Python exists; EMB-15 is raised by the Python preflight, and EMB-11
and EMB-13 by `embeddington news` too), EMB-73 for an --answers file or an install
folder it can't use, and EMB-99 when a --plan --json or --answers run stops without a
card; everything else is raised from this module's SetupError. In those two JSON modes
install.sh also prints each card as a document with the engine's card fields and anchor
(pinned by tests/test_install_sh.py).
EMB-10 stays registered, but install.sh now answers a missing terminal with guidance
and exit 2 rather than an error.
"""

from dataclasses import dataclass

DOCS_BASE = "https://github.com/whiffernet/embeddington/blob/main/docs/"
ANCHOR_BASE = DOCS_BASE + "troubleshooting.md#"

# code -> short internal description (the user-facing text lives at each raise site,
# where it can name the actual port/path/command involved).
CODES = {
    "EMB-10": "no terminal and no --yes, --plan or --answers (install.sh prints guidance)",
    "EMB-11": "git is not installed",
    "EMB-12": "python 3.12+ not found, and uv couldn't fetch one",
    "EMB-13": "cannot reach github.com",
    "EMB-14": "venv/pip bootstrap failed",
    "EMB-15": "not enough free disk to install",
    "EMB-16": "install dir exists but isn't an embeddington clone",
    "EMB-20": "no container runtime and every install offer was declined",
    "EMB-21": "docker daemon not reachable (down, start timed out, or socket permission denied)",
    "EMB-22": "a manual runtime install is required — re-run the installer after it",
    "EMB-23": "automatic docker install unavailable or failed on this distro — install manually",
    "EMB-24": "a required port is taken by something that is not embeddington",
    "EMB-31": "docker compose up failed",
    "EMB-32": "embed service did not come up",
    "EMB-33": "consumer/.env has no usable ARANGO_ROOT_PASSWORD, or Qdrant refuses its key",
    "EMB-34": "update/start asked for, but nothing is installed here yet",
    "EMB-35": "couldn't stop the stack",
    "EMB-36": "the network re-signs HTTPS and the embed container doesn't trust it",
    "EMB-37": "no certificate found for this network",
    "EMB-38": "your own edits keep new code out",
    "EMB-39": "the containers belong to another copy of embeddington",
    "EMB-41": "download failed (network)",
    "EMB-42": "asset checksum mismatch",
    "EMB-43": "populated store with no cursor — refusing to re-restore (guard)",
    "EMB-44": "a store is empty or can't be queried, or a held release is gone from it",
    "EMB-45": "updater error (chain gap, schema version, ...)",
    "EMB-46": "release not offered by the index, or not held by this install",
    "EMB-47": "refused to drop the only release this install holds",
    "EMB-48": "a release failed a check (staging, merge or drop)",
    "EMB-49": "single-release install: migrate before adding, dropping or choosing releases",
    "EMB-51": "MCP dependency install failed (Claude wiring is optional)",
    "EMB-52": "the MCP server did not start or answer when the installer probed it",
    "EMB-53": "Desktop extension couldn't be built or opened",
    "EMB-54": "Claude Desktop's config isn't valid JSON — left untouched",
    "EMB-55": "Claude Desktop never connected after wiring",
    "EMB-61": "could not inspect store contents before volume deletion",
    "EMB-62": "the nightly schedule couldn't be changed",
    "EMB-63": "clone self-delete handoff failed",
    "EMB-71": "settings file unreadable or not valid TOML",
    "EMB-72": "setting unknown, read-only, or value invalid",
    "EMB-73": "answers don't match the plan",
    "EMB-74": "debug bundle couldn't be written",
    "EMB-81": "no pending change with that id",
    "EMB-82": "an approved change failed while applying",
    "EMB-91": "not enough free disk for a release's download and staging",
    "EMB-92": "the release state file is damaged",
    "EMB-93": "a release change finished but its search defaults weren't published",
    "EMB-94": "another embeddington change holds the install lock",
    "EMB-95": "migrate or its undo refused, or the migrate's backup didn't check out",
    "EMB-96": "an add, migrate or undo didn't finish; only its own command may run",
    "EMB-97": "per-release install: the single-release updater refused",
    "EMB-99": "something unexpected went wrong (not one of the errors above)",
}

# The errors an unattended repair clears once their cause is gone, each one shown by a test in
# tests/installer/engine/test_repair.py, which also shows why EMB-21 is not here: a repair doesn't
# start a container runtime. EMB-44 is not here either: only its card can say whether a repair
# helps (`SetupError.repair`), since a repair downloads a held release again, but not one that is
# no longer offered, nor the data of a single-release install.
# EMB-51 and EMB-52 are never kept in the errors list: an update warns of them.
REPAIRABLE: frozenset[str] = frozenset({"EMB-31", "EMB-32", "EMB-41", "EMB-42"})
# The runs whose steps a repair does again. A change to the releases, for one, is not in it.
_REPAIRED_FLOWS = frozenset({"install", "update", "repair", "start"})


def repair_helps(code, flow, said=None):
    """Say whether a repair can fix what one card of the errors list is about.

    Args:
        code: The card's code.
        flow: The run the card came from, as the errors journal names it.
        said: The card's own ``repair`` field. A card without a word on it, such as one that an
            older version wrote, goes by its code.

    Returns:
        True when a repair does the step that failed again.
    """
    helps = said if isinstance(said, bool) else code in REPAIRABLE
    return helps and flow in _REPAIRED_FLOWS


def anchor(code):
    """Return the troubleshooting-guide anchor URL for an EMB code."""
    return ANCHOR_BASE + code.lower()


def docs_url(page, section):
    """Return the URL of one section of a page under docs/, on main like the EMB cards.

    A message printed to someone who ran `embeddington` from their home folder can't name
    a path relative to the clone, so it names the page on GitHub instead (#175).

    Args:
        page: The file under docs/, e.g. "updates.md".
        section: The heading's anchor, without the "#".

    Returns:
        The full URL, e.g. ``…/docs/updates.md#auto-updates-on-your-platform``.
    """
    return f"{DOCS_BASE}{page}#{section}"


@dataclass(frozen=True)
class Evidence:
    """What a failing command said, kept with the error so a report can show it.

    Attributes:
        command: The command that failed, as a person would type it.
        exit_code: Its exit status, or None when it never produced one.
        output_tail: The last lines of its (already redacted) output.
    """

    command: str
    exit_code: int | None
    output_tail: str


class SetupError(Exception):
    """An installer failure with a stable code, a friendly line, and a concrete fix.

    Args:
        code: A key of CODES (e.g. "EMB-21"). Unregistered codes are a programming
            error and raise ValueError immediately.
        friendly: One plain-English sentence saying what happened.
        fix: The concrete next action for the user (a command, a URL, a choice).
        fix_command: A single command that carries out the fix, when there is one. It is text
            for a shell, which people paste: quote every value in it that isn't fixed.
        evidence: What the failing command said (must already be free of secrets).
        rerun: The fix starts by running the same command again. A caller that shows the
            card on another command's behalf names that command (R88).
        repair: Whether a repair helps, where the code alone doesn't tell; None when it does.
    """

    warning = False  # True for one that is only told: what ran goes on, and counts as done

    def __init__(
        self, code, friendly, fix, *, fix_command=None, evidence=None, rerun=False, repair=None
    ):
        if code not in CODES:
            raise ValueError(f"unregistered error code: {code}")
        self.code = code
        self.friendly = friendly
        self.fix = fix
        self.fix_command = fix_command
        self.evidence = evidence
        self.rerun = rerun
        self.repair = repair
        super().__init__(f"[{code}] {friendly}")


class NotAsShown(SetupError):
    """A change a person approved that would do something else now, so nothing was changed.

    The change goes on waiting: `pending.apply_prepared` says how to look at it again.
    """

    def __init__(self, friendly):
        """Say what is different.

        Args:
            friendly: One plain-English sentence, which also says that nothing was changed.
        """
        super().__init__(
            "EMB-72", friendly, "Look at the change again as it stands now, then approve it."
        )
