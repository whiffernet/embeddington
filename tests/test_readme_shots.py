"""The README's install pictures are the wizard's real output, and stay that way.

scripts/readme_shots.py drives the real installer on a simulated Mac and saves each part
of a first install as an SVG in docs/images/. These tests run it into a scratch folder and
compare: the same set of pictures, each of the demo machine, and each showing exactly the
words the committed picture shows. Change what the wizard prints and the last test fails
until the pictures are regenerated:

    python scripts/readme_shots.py
"""

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_readme_pins import identifying_text, visible_text

_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "scripts" / "readme_shots.py"
_COMMITTED = _ROOT / "docs" / "images"
# The app's Home, drawn from the demo's app, beside the install pictures.
_APP_PICTURE = "app-home.svg"


def _committed_names():
    """The pictures the script is expected to draw: the install walkthrough and the app's Home."""
    names = [path.name for path in _COMMITTED.glob("install-*.svg")]
    return sorted([*names, _APP_PICTURE])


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
    assert list(_COMMITTED.glob("install-*.svg")), "docs/images/ has no install-*.svg pictures"
    assert _names(out) == _committed_names()


def test_it_writes_nothing_under_home(generated):
    """Every effect goes through the demo machine: the scratch HOME stays empty."""
    _out, home = generated
    assert _names(home) == []


def test_each_picture_is_an_svg_of_the_demo_machine(generated):
    out, _home = generated
    for still in sorted(out.iterdir()):
        text = still.read_text(encoding="utf-8")
        assert text.lstrip().startswith("<svg"), f"{still.name} isn't an SVG"
        if still.name != _APP_PICTURE:  # the app's Home shows no path: it is the demo's data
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
    assert _names(out) == _committed_names()
    _assert_matches_committed(out)


# The ops the wizard narrates (release_changes.narrated_add_ops): each says one phase.
_NARRATED = frozenset(
    {
        "download",
        "decompress",
        "restore_arango_dump",
        "ensure_named_graph",
        "ensure_payload_indexes",
        "ensure_lexical_index",
    }
)


def _narrated_ops(source, function, *, after_call=None):
    """The narrated ``ops.<name>`` a function uses, in source order, repeats run together.

    Args:
        source: the module's source text.
        function: the name of the function (or method) to read.
        after_call: when given, only what comes after the first call to this function.
    """
    tree = ast.parse(source)
    body = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == function
    )
    start = (0, 0)
    if after_call is not None:
        call = next(
            node
            for node in ast.walk(body)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == after_call
        )
        start = (call.end_lineno, call.end_col_offset)
    used = sorted(
        ((node.lineno, node.col_offset), node.attr)
        for node in ast.walk(body)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "ops"
        and node.attr in _NARRATED
        and (node.lineno, node.col_offset) > start
    )
    names = [name for _where, name in used]
    return [name for i, name in enumerate(names) if i == 0 or names[i - 1] != name]


def test_the_demo_adds_say_their_phases_in_the_real_adds_order():
    """The generator calls each add's narrated ops itself (no add is run), so pin their order
    to consumer/releases/add.py: reorder the real add's phases and this fails until the
    generator and the pictures follow.
    """
    add = (_ROOT / "consumer" / "releases" / "add.py").read_text(encoding="utf-8")
    real = _narrated_ops(add, "_baseline_into_live") + _narrated_ops(
        add, "_add_release_locked", after_call="_baseline_into_live"
    )
    demo = _narrated_ops(_SCRIPT.read_text(encoding="utf-8"), "add_release")
    assert real == [
        "download",
        "decompress",
        "restore_arango_dump",
        "ensure_named_graph",
        "ensure_payload_indexes",
        "ensure_lexical_index",
    ], f"the real add's narrated phases changed: {real}"
    assert demo == real, f"the pictures' adds say {demo}; the real add says {real}"


def test_the_first_install_shows_the_picker_and_a_releases_line_per_release(shots):
    """The walkthrough is a fresh install of every release measured in
    docs/release-counts.json (the README's table): the picker with its default, All three,
    each release's add, and one Releases line per release in the receipt. The proof-of-life
    totals agree with the same counts: vectors add up, and the shared entities are the
    README's "about 512,000".
    """
    measured = json.loads((_ROOT / "docs" / "release-counts.json").read_text(encoding="utf-8"))
    _the_picker_and_a_line_per_release(
        shots,
        measured["releases"],
        visible_text((_COMMITTED / "install-2-graph.svg").read_text(encoding="utf-8")),
        visible_text((_COMMITTED / "install-4-receipt.svg").read_text(encoding="utf-8")),
        (_ROOT / "README.md").read_text(encoding="utf-8"),
    )


def _the_picker_and_a_line_per_release(shots, releases, graph, receipt, readme):
    """The pins of the test above, on any measured releases (R118 #1, #2): a fourth release,
    a name with a digit or a dash, or a label that isn't the name capitalised all still pass
    when the pictures agree, and fail when they don't."""
    from installer import release_choice

    names = sorted(releases)
    assert "Which releases?" in graph, "the first install doesn't show the release picker"
    every = f"All {release_choice.count_word(len(names))}"
    assert re.search(rf"\ba {every}: [^()]* \(default\)", graph), f"{every} isn't the default"
    for name in names:
        label = shots.INDEX_ENTRIES[name]["label"]
        assert f"Adding {label} ({name}):" in graph, f"no add of {name}"
    points = sum(counts["points"] for counts in releases.values())
    assert f"{points:,} vectors · {shots.ENTITIES:,} entities" in graph
    # Releases share entities, so all of them in one store hold at least the largest
    # release's and at most their sum.
    entities = [counts["entities"] for counts in releases.values()]
    assert max(entities) <= shots.ENTITIES <= sum(entities), "ENTITIES isn't these releases'"
    assert f"about {round(shots.ENTITIES, -3):,} entities" in " ".join(readme.split())
    assert receipt.count("Releases:") == 1, "the receipt has no Releases section, or two"
    added = sorted(re.findall(r"\b([a-z0-9-]+): added \(", receipt))
    assert added == names, f"the receipt's Releases lines name {added}, not {names}"


def test_the_picker_pins_follow_the_measured_releases_not_three_capitalised_names():
    """R118 #1/#2: the pins aren't written for three releases named in lower-case letters,
    and the README's entity count may wrap onto the next line."""
    import types

    releases = {
        "au-2027": {"points": 2, "entities": 30_000},
        "brazil": {"points": 3, "entities": 40_000},
        "x9": {"points": 5, "entities": 20_000},
        "zurich": {"points": 7, "entities": 10_000},
    }
    labels = {"au-2027": "Australia 2027", "brazil": "Brazil", "x9": "X9", "zurich": "Zurich"}
    demo = types.SimpleNamespace(
        ENTITIES=61_000, INDEX_ENTRIES={n: {"label": label} for n, label in labels.items()}
    )
    adds = " ".join(f"Adding {label} ({n}): 1 MB to download." for n, label in labels.items())
    graph = (
        f"Which releases? a All four: 4 MB download (default) p Pick {adds} "
        "17 vectors · 61,000 entities"
    )
    receipt = "Releases: " + " ".join(f"{n}: added (pinned)" for n in releases)
    readme = "all four together come to about\n61,000 entities, not 100,000"

    _the_picker_and_a_line_per_release(demo, releases, graph, receipt, readme)

    more = types.SimpleNamespace(**{**vars(demo), "ENTITIES": 101_000})  # above the sum
    with pytest.raises(AssertionError, match="ENTITIES"):
        _the_picker_and_a_line_per_release(
            more,
            releases,
            graph.replace("61,000 entities", "101,000 entities"),
            receipt,
            readme.replace("61,000", "101,000"),
        )


# --- the guard that keeps the demo from touching the machine -----------------------------


@pytest.fixture(scope="module")
def shots():
    """The generator, imported (it installs nothing until a run starts)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("readme_shots_under_test", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_picker_that_never_shows_its_prompt_ends_the_run_with_a_clear_error(shots):
    """R118 #5: if the picker's wording changes, the keyboard answers it "y", which it
    rejects and asks again, forever. The answers are bounded the way ENTER_TIMEOUT bounds
    the Enter wait, and the error names the prompt the script looks for."""
    import io

    from rich.console import Console

    screen = shots.Screen()
    keyboard = shots.Keyboard(Console(file=io.StringIO()), screen)
    with pytest.raises(shots.DemoError, match=re.escape(shots.PICKER_PROMPT)):
        for _ in range(10_000):
            keyboard()
    assert keyboard.error is not None  # kept, for a wizard that catches what it raises


def test_the_keyboards_error_is_the_runs_error_even_if_the_wizard_caught_it(
    shots, tmp_path, monkeypatch
):
    def a_wizard_that_catches_everything(_argv, *, console, deps, input_fn):
        try:
            for _ in range(10_000):  # a re-asking picker; bounded, so a RED run ends
                input_fn()
        except Exception:  # noqa: BLE001 - as a wizard's own error card would
            pass
        return 1

    monkeypatch.setattr(shots.cli, "main", a_wizard_that_catches_everything)
    with pytest.raises(shots.DemoError, match=re.escape(shots.PICKER_PROMPT)):
        shots.draw_install(shots.DemoMachine(), shots.Stills(tmp_path))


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


def test_a_recorded_line_longer_than_the_console_is_an_error_not_a_cropped_picture(shots, tmp_path):
    """The SVG export crops a soft-wrapped line at the console width, so a picture can end a
    sentence mid-word. Saving a picture refuses one, and says which line (#195)."""
    console, _screen = shots._console()
    console.print("x" * (shots.WIDTH + 1), soft_wrap=True)
    with pytest.raises(shots.DemoError, match="wider than the 96-column console"):
        shots.Stills(tmp_path).save(console, "wide", "title")


def test_no_add_narration_in_the_pictures_is_cropped():
    """Every add line the pictures show ends its sentence: none is cut at the console width
    (#195). The generator's own check covers every line; this reads the committed picture."""
    graph = visible_text((_COMMITTED / "install-2-graph.svg").read_text(encoding="utf-8"))
    lines = re.findall(r"Adding [^.]*?to download[^.]*?\.", graph)
    assert len(lines) == 3, f"expected three add narrations, found {lines}"
    for line in lines:
        assert line.endswith(")."), f"cropped or reworded: {line!r}"


def test_the_longest_add_narration_fits_the_console_with_room_to_spare(shots):
    """The narration for every release the pictures add, in both its wordings
    (a first add, an add again), fits well inside the recording console (#195)."""
    from installer.engine.release_changes import download_words

    longest = 0
    for name, entry in shots.INDEX_ENTRIES.items():
        n = entry["baseline_size_bytes"]
        label = entry["label"]
        for lead in (f"Adding {label} ({name})", f"Adding {name} again"):
            longest = max(longest, len(f"{lead}: {download_words(n)}."))
    assert longest <= 90, f"the longest add narration is {longest} columns"
