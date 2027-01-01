"""The MCP server's own virtualenv, `.mcp-venv` (issue #122).

The server's dependencies (fastmcp and friends) live apart from the clone's `.venv`,
which holds the installer. Every config the installer writes names this interpreter by
absolute path, so the server starts the same way no matter who launches it. The
in-clone `.mcp.json` is the exception: it is committed, so it names `mcp/run-server`, a
launcher that picks the interpreter at start time (see `has_python`).

Real installs may already have a hand-made `.mcp-venv`. This module adopts it: an
existing interpreter is never recreated and its packages are never force-upgraded.
"""

import os
import re
from pathlib import Path

from consumer import state_paths
from installer import mcp_clients

MCP_ENV_DIR = ".mcp-venv"
LEGACY_ENV_DIR = ".venv"

# The launcher the committed .mcp.json names, relative to the clone root.
LAUNCHER = "mcp/run-server"

# Written into every config for a consumer-managed local install, so a stack that is
# still starting does not make the client report a closed connection.
LIMITED_ENV = {"EMBEDDINGTON_LIMITED_MODE": "1"}


def server_env(env=None, home=None):
    """The env block for every config the installer writes (Claude Code, Claude Desktop).

    `LIMITED_ENV`, plus `EMBEDDINGTON_HOME` when the installer's state dir is not the
    default. A client started outside the shell (Claude Desktop from the Dock gets
    launchd's environment) does not see the shell's `EMBEDDINGTON_HOME` or
    `XDG_DATA_HOME`, so its server would otherwise read and write a different state dir
    from the installer's. The value is a path, never a secret.

    Args:
        env: environment mapping the installer resolves its state dir from (default:
            os.environ).
        home: the user's home directory (default: Path.home()).

    Returns:
        A new dict: exactly `LIMITED_ENV` when the state dir is
        `<home>/.local/share/embeddington`, else that plus the absolute state dir.
    """
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    custom = state_paths.custom_state_dir(env, home)
    if custom is None:
        return dict(LIMITED_ENV)
    return {**LIMITED_ENV, "EMBEDDINGTON_HOME": str(custom)}


def mcp_python(repo_root: Path) -> Path:
    """Path to the MCP server's interpreter.

    Args:
        repo_root: the clone root.

    Returns:
        `<root>/.mcp-venv/bin/python` (it may not exist yet).
    """
    return repo_root / MCP_ENV_DIR / "bin" / "python"


def is_own_python(command: str | Path, repo_root: Path) -> bool:
    """Whether a registered interpreter is this clone's, also when its path goes through a link.

    Only the folder is followed. The python in it is itself a link, to the one program that
    every environment on the computer may share.

    Args:
        command: the interpreter as the registration names it.
        repo_root: the clone root.

    Returns:
        True when it is `mcp_python` of this clone. It may not exist.
    """
    found, own = Path(command), mcp_python(repo_root)
    return found.name == own.name and mcp_clients.same_folder(found.parent, own.parent)


def has_python(repo_root: Path, env_dir: str) -> bool:
    """Whether an environment in the clone has a python that can be run.

    `mcp/run-server` starts the server with `.mcp-venv`'s python when the server's packages
    are installed there (`mcp_deps_installed`), else with the older `.venv`'s when they are
    there (`legacy_mcp_deps`), else not at all. This says whether an environment that lacks
    them was at least begun.

    Args:
        repo_root: the clone root.
        env_dir: `MCP_ENV_DIR` or `LEGACY_ENV_DIR`.

    Returns:
        True when `<root>/<env_dir>/bin/python` is executable.
    """
    return os.access(Path(repo_root) / env_dir / "bin" / "python", os.X_OK)


def _imports_fastmcp(run, interpreter: Path) -> bool:
    return run([str(interpreter), "-P", "-c", "import fastmcp"]).rc == 0


def mcp_deps_installed(run, repo_root: Path) -> bool:
    """True iff the server's dependencies import under `.mcp-venv`'s own interpreter.

    Deliberately not `find_spec` from the wizard: that tests the WRONG interpreter, and
    the repo's own `mcp/` directory is importable as a namespace package, so it can
    report success with no SDK installed at all.

    Args:
        run: runner.run-compatible callable.
        repo_root: the clone root.

    Returns:
        Whether `import fastmcp` succeeds there.
    """
    return _imports_fastmcp(run, mcp_python(repo_root))


def legacy_mcp_deps(run, repo_root: Path) -> bool:
    """True iff the clone's old `.venv` has the server's dependencies.

    That is how installs made before `.mcp-venv` existed look; they are migrated, not
    treated as having declined Claude wiring.

    Args:
        run: runner.run-compatible callable.
        repo_root: the clone root.

    Returns:
        Whether `import fastmcp` succeeds under `.venv`'s interpreter.
    """
    return _imports_fastmcp(run, repo_root / LEGACY_ENV_DIR / "bin" / "python")


# The one form mcp/requirements.txt gives fastmcp's versions in: a lowest one, and the major
# it stays below. tests/test_version_pins.py fails when the file no longer matches.
_FASTMCP = re.compile(r"^fastmcp(>=([\d.]+),<(\d+))\s*$", re.MULTILINE)
_ASK_VERSION = "import importlib.metadata as m; print(m.version('fastmcp'))"


def _numbers(version: str) -> tuple[int, ...]:
    """The version's leading numbers, so 4.10 is more than 4.9; `4.3.0a1` counts as 4.3.0."""
    return tuple(int(n) for n in re.match(r"[\d.]*", version).group().split(".") if n)


def fastmcp_version(run, repo_root: Path) -> tuple[str | None, str | None, bool | None]:
    """The fastmcp in `.mcp-venv`, and whether the server was tested with it.

    pip changes an environment only when it is run, so one that missed an update keeps its
    old fastmcp, and `import fastmcp` works with any version of it.

    Args:
        run: runner.run-compatible callable.
        repo_root: the clone root.

    Returns:
        (installed version, the versions `mcp/requirements.txt` allows, whether it is one of
        them). What can't be read is None, and so is the last one then.
    """
    res = run([str(mcp_python(repo_root)), "-P", "-c", _ASK_VERSION])
    installed = (res.out.strip() or None) if res.rc == 0 else None
    try:
        needs = _FASTMCP.search((repo_root / "mcp" / "requirements.txt").read_text())
    except (OSError, UnicodeDecodeError):
        needs = None
    if needs is None:
        return installed, None, None
    wanted, lowest, below = needs.groups()
    if installed is None or not _numbers(installed):
        return installed, wanted, None
    return installed, wanted, _numbers(lowest) <= _numbers(installed) < _numbers(below)


# What python says when an environment has no pip, or only part of one.
_NO_PIP = re.compile(r"No module named '?pip\b")


def ensure_mcp_env(run, repo_root: Path) -> str:
    """Create `.mcp-venv` if absent, then install the server's requirements into it.

    The env is built from the clone's `.venv` interpreter, the same base `install.sh`
    chose. An existing `.mcp-venv` is adopted as-is (never recreated), and pip is never
    run with `-U`, so a hand-tuned environment keeps its pinned versions. One that was cut
    off before pip arrived (its python comes first) is finished in place.

    Args:
        run: runner.run-compatible callable.
        repo_root: the clone root.

    Returns:
        "created", "synced" (existing env adopted) or "failed".
    """
    python = mcp_python(repo_root)
    created = not python.exists()
    base = repo_root / ".venv" / "bin" / "python"
    # Run on an environment that is there, `venv` adds what is missing and removes nothing.
    build = [str(base), "-P", "-m", "venv", str(repo_root / MCP_ENV_DIR)]
    if created and run(build).rc != 0:
        return "failed"
    requirements = repo_root / "mcp" / "requirements.txt"
    install = [str(python), "-P", "-m", "pip", "install", "-r", str(requirements)]
    res = run(install)
    if res.rc != 0 and not created and _NO_PIP.search(res.err) and run(build).rc == 0:
        res = run(install)
    if res.rc != 0:
        return "failed"
    return "created" if created else "synced"
