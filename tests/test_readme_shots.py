"""The README's install pictures are the wizard's real output, and stay that way.

scripts/readme_shots.py drives the real installer on a simulated Mac and saves each part
of a first install as an SVG in docs/images/. These tests run it into a scratch folder and
compare: the same set of pictures, each of the demo machine, and each showing exactly the
words the committed picture shows. Change what the wizard prints and the last test fails
until the pictures are regenerated:

    python scripts/readme_shots.py
"""

import html
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_readme_pins import identifying_text

_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "scripts" / "readme_shots.py"
_COMMITTED = _ROOT / "docs" / "images"


@pytest.fixture(scope="module")
def generated(tmp_path_factory):
    """Run the generator once, with HOME and the state dir pointed at scratch folders.

    Returns:
        (the output folder, the scratch HOME), for the tests to inspect.
    """
    out = tmp_path_factory.mktemp("stills")
    home = tmp_path_factory.mktemp("home")
    env = {**os.environ, "HOME": str(home), "EMBEDDINGTON_HOME": str(home / "state")}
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


def visible_text(svg):
    """The words an SVG shows: its text with the markup, styles and spacing taken out.

    Args:
        svg: the SVG document.

    Returns:
        The text content, entities unescaped and runs of whitespace collapsed to one space.
    """
    body = re.sub(r"(?s)<style\b.*?</style>|<!--.*?-->", "", svg)
    text = html.unescape(re.sub(r"<[^>]*>", "", body))
    return re.sub(r"\s+", " ", text).strip()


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


def test_the_committed_pictures_show_what_the_wizard_prints(generated):
    """The drift guard: the README's pictures must match the wizard's current words."""
    out, _home = generated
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
