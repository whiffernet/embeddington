"""The README's install pictures are the wizard's real output, and stay that way.

scripts/readme_shots.py drives the real installer on a simulated Mac and saves each part
of a first install as an SVG in docs/images/. These tests run it into a scratch folder and
compare: the same set of pictures, each of the demo machine, and each showing exactly the
words the committed picture shows. Change what the wizard prints and the last test fails
until the pictures are regenerated:

    python scripts/readme_shots.py
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_readme_pins import identifying_text, visible_text

_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "scripts" / "readme_shots.py"
_COMMITTED = _ROOT / "docs" / "images"


# Variables that change how Rich draws: whether it thinks it's writing to a terminal (and so
# animates spinners into the recording), its colours, and its width.
_TERMINAL_VARS = ("FORCE_COLOR", "NO_COLOR", "TTY_COMPATIBLE", "TTY_INTERACTIVE", "COLUMNS")


def _draw(tmp_path_factory, **extra_env):
    """Run the generator with HOME and the state dir pointed at scratch folders.

    Args:
        tmp_path_factory: pytest's factory, for the scratch folders.
        **extra_env: variables to set on top of a copy of the environment with every
            _TERMINAL_VARS entry removed.

    Returns:
        (the output folder, the scratch HOME), for the tests to inspect.
    """
    out = tmp_path_factory.mktemp("stills")
    home = tmp_path_factory.mktemp("home")
    env = {k: v for k, v in os.environ.items() if k not in _TERMINAL_VARS}
    env.update(HOME=str(home), EMBEDDINGTON_HOME=str(home / "state"), **extra_env)
    result = subprocess.run(
        [sys.executable, str(_SCRIPT), "--out", str(out)],
        cwd=home,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"readme_shots.py failed:\n{result.stdout}\n{result.stderr}"
    return out, home


@pytest.fixture(scope="module")
def generated(tmp_path_factory):
    """One run of the generator, shared by the tests below."""
    return _draw(tmp_path_factory)


def _names(folder):
    return sorted(path.name for path in folder.iterdir())


def test_it_draws_exactly_the_committed_pictures(generated):
    out, _home = generated
    committed = sorted(path.name for path in _COMMITTED.glob("install-*.svg"))
    assert committed, "docs/images/ has no install-*.svg pictures"
    assert _names(out) == committed


def test_it_writes_nothing_under_home(generated):
    """Every effect goes through the demo machine: the scratch HOME stays empty."""
    _out, home = generated
    assert _names(home) == []


def test_each_picture_is_an_svg_of_the_demo_machine(generated):
    out, _home = generated
    for still in sorted(out.iterdir()):
        text = still.read_text(encoding="utf-8")
        assert text.lstrip().startswith("<svg"), f"{still.name} isn't an SVG"
        assert "/Users/you" in text, f"{still.name} doesn't show the demo machine"


def test_each_picture_carries_nothing_from_this_machine(generated):
    out, _home = generated
    for still in sorted(out.iterdir()):
        found = identifying_text(still.read_text(encoding="utf-8"))
        assert not found, f"{still.name} contains machine-identifying text {found}"


def _assert_matches_committed(out):
    """Fail, showing where, unless every still in ``out`` shows the committed words."""
    for still in sorted(out.iterdir()):
        committed = _COMMITTED / still.name
        assert committed.is_file(), f"docs/images/{still.name} is missing"
        now = visible_text(still.read_text(encoding="utf-8"))
        then = visible_text(committed.read_text(encoding="utf-8"))
        if now == then:
            continue
        at = next(
            (i for i, (a, b) in enumerate(zip(now, then, strict=False)) if a != b),
            min(len(now), len(then)),
        )
        pytest.fail(
            f"docs/images/{still.name} no longer shows what the wizard prints.\n"
            f"  wizard now: …{now[max(0, at - 60) : at + 60]}…\n"
            f"  picture:    …{then[max(0, at - 60) : at + 60]}…\n"
            "Regenerate the pictures: python scripts/readme_shots.py"
        )


def test_the_committed_pictures_show_what_the_wizard_prints(generated):
    """The drift guard: the README's pictures must match the wizard's current words."""
    out, _home = generated
    _assert_matches_committed(out)


@pytest.mark.parametrize(
    "variable, value",
    [
        ("FORCE_COLOR", "1"),
        ("TTY_COMPATIBLE", "1"),
        ("TTY_INTERACTIVE", "1"),
        ("NO_COLOR", "1"),
        ("COLUMNS", "40"),
    ],
)
def test_the_pictures_do_not_depend_on_the_terminal(tmp_path_factory, variable, value):
    """CI and developer shells set these; the pictures must come out the same anyway.

    With FORCE_COLOR or TTY_COMPATIBLE, Rich takes the recording for a terminal and
    animates the wizard's spinners into it, frames the person never sees in a picture.
    """
    out, _home = _draw(tmp_path_factory, **{variable: value})
    committed = sorted(path.name for path in _COMMITTED.glob("install-*.svg"))
    assert _names(out) == committed
    _assert_matches_committed(out)


def test_the_importer_lines_in_the_pictures_are_the_importers_own():
    """The generator prints the importer's two lines itself (the importer isn't run), so pin
    them to the source that really prints them: reword either one there, and this fails
    until the generator and the pictures follow.
    """
    source = (_ROOT / "consumer" / "restore_ops.py").read_text(encoding="utf-8")
    for printed in (
        "print(f\"search analyzers created: {', '.join(created)}\")",
        "print(f\"chunk_text index: {result['chunk_text_status']}\")",
    ):
        assert printed in source, f"consumer/restore_ops.py no longer has {printed}"
    shots = _SCRIPT.read_text(encoding="utf-8")
    assert "f\"search analyzers created: {', '.join(['norm_en'])}\"" in shots
    assert "f\"chunk_text index: {'ready'}\"" in shots


# --- the guard that keeps the demo from touching the machine -----------------------------


@pytest.fixture(scope="module")
def shots():
    """The generator, imported (it installs nothing until a run starts)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("readme_shots_under_test", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_guard_refuses_writes_outside_the_output_folder(shots, tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    with shots.guarded(out):
        (out / "ok.txt").write_text("fine")  # inside: allowed
        (out / "sub").mkdir()
        for target in (Path("/Users/you/x.txt"), tmp_path / "elsewhere.txt"):
            with pytest.raises(shots.DemoError):
                open(target, "w")
        with pytest.raises(shots.DemoError):
            os.makedirs("/Users/you/.local/share/embeddington")
        with pytest.raises(shots.DemoError):
            os.mkdir(tmp_path / "newdir")
    assert len(shots.violations()) == 4, "each refused attempt is recorded"
    assert not (tmp_path / "elsewhere.txt").exists() and not (tmp_path / "newdir").exists()
    assert (out / "ok.txt").read_text() == "fine"
    open(tmp_path / "after.txt", "w").close()  # the guard is off outside the run


def test_the_guard_refuses_subprocesses_and_connections(shots, tmp_path):
    import socket

    with shots.guarded(tmp_path):
        with pytest.raises(shots.DemoError):
            subprocess.Popen(["true"])
        with pytest.raises(shots.DemoError):
            with socket.socket() as sock:
                sock.connect(("127.0.0.1", 9))
    assert len(shots.violations()) == 2


def test_a_clean_run_records_nothing(shots, tmp_path):
    with shots.guarded(tmp_path):
        (tmp_path / "ok.txt").write_text("fine")
        (tmp_path / "ok.txt").read_text()  # reading is never refused
    assert shots.violations() == []


def test_a_swallowed_violation_is_still_recorded(shots, tmp_path):
    """Code with a broad `except` can't hide an attempt: draw() fails on what was recorded."""
    with shots.guarded(tmp_path):
        try:
            open("/Users/you/x", "w")
        except Exception:
            pass
    assert any("/Users/you/x" in v for v in shots.violations())


def test_it_runs_with_a_cold_bytecode_cache(tmp_path_factory):
    """Importing writes .pyc files; the guard must not take that for the demo writing."""
    cache = tmp_path_factory.mktemp("pycache")
    _draw(tmp_path_factory, PYTHONPYCACHEPREFIX=str(cache))
