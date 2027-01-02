#!/usr/bin/env python3
"""Run the tests that need real Windows, in tests/windows. For CI. Standard library only."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    """Run pytest on tests/windows.

    Returns:
        pytest's exit code.
    """
    # The other conftest.py files need packages that the Windows job doesn't install.
    command = [sys.executable, "-m", "pytest", "-q", "--confcutdir=tests/windows", "tests/windows"]
    return subprocess.run(command, cwd=ROOT).returncode


if __name__ == "__main__":
    sys.exit(main())
