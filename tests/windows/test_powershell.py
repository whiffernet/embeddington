"""Both PowerShells are there, and pass on the exit code of what they run."""

import os
import subprocess

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="needs Windows")


def test_both_powershells_pass_on_the_exit_code():
    for shell in ("powershell.exe", "pwsh"):
        done = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", "exit 3"],
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
        assert done.returncode == 3, shell
