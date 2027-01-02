#!/usr/bin/env python3
"""Prove embeddington on real Windows, from the Windows side. For CI only.

``--wanted BASE_SHA`` says whether the changes since BASE_SHA touch what the whole run tests. It
prints one line for GitHub, ``wanted=true`` or ``wanted=false``, and runs anywhere. Without
arguments it does the whole run, on GitHub's own Windows machines only. Standard library only.
"""

from __future__ import annotations

import os
import subprocess
import sys
from fnmatch import fnmatchcase
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from ci_wsl_nightly import refusal  # noqa: E402

# A pull request that changes one of these gets the whole run.
NEEDS_IT = (
    "installer/windows_*.py",
    "scripts/ci_windows_full.py",
    "scripts/ci_wsl_nightly.py",
)


def wanted(changed):
    """Whether these changed files call for the whole run.

    Args:
        changed: Paths from the repository root, with forward slashes.

    Returns:
        True when one of them matches a pattern in `NEEDS_IT`.
    """
    return any(fnmatchcase(path, pattern) for path in changed for pattern in NEEDS_IT)


def _wanted_since(base):
    """Whether the run is wanted. True whenever that can't be told."""
    if not base:  # a weekly run, or one started by hand
        return True
    # Without --no-renames, a file that was moved away shows under its new name only.
    command = ["git", "diff", "--name-only", "--no-renames", f"{base}...HEAD"]
    try:
        done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    except OSError as error:
        why = str(error)
    else:
        if done.returncode == 0:
            return wanted(done.stdout.splitlines())
        why = done.stderr.strip()
    # Not on stdout: GitHub reads that.
    print(f"git diff failed, so the whole run is wanted: {why}", file=sys.stderr)
    return True


def prove():
    """Do the whole run.

    Returns:
        The exit code.
    """
    print("nothing to prove yet")
    return 0


def main(argv=None, env=None, system=None):
    """Answer ``--wanted``, or do the whole run.

    Args:
        argv: The arguments. Default: this process's.
        env: The environment. Default: this process's.
        system: What `os.name` says; given in tests.

    Returns:
        The exit code.
    """
    argv = sys.argv[1:] if argv is None else argv
    env = os.environ if env is None else env
    if len(argv) == 2 and argv[0] == "--wanted":
        print(f"wanted={'true' if _wanted_since(argv[1]) else 'false'}")
        return 0
    why = refusal(env, system or os.name)
    if why:
        print(f"FAIL {why}")
        return 1
    if argv:
        print("usage: ci_windows_full.py [--wanted BASE_SHA]")
        return 2
    return prove()


if __name__ == "__main__":
    sys.exit(main())
