"""The three pickers behind the review screen's Change… buttons."""

import os
import stat

import pytest
from textual.app import App
from textual.widgets import (
    Button,
    DirectoryTree,
    Input,
    OptionList,
    RadioSet,
    SelectionList,
    Static,
)
from textual.worker import WorkerCancelled, WorkerFailed

from installer.tui.bridge import PathCheck
from installer.tui.demo import FakeBridge
from installer.tui.install.choices import ChoicesScreen
from installer.tui.install.pickers import (
    DEBOUNCE_SECONDS,
    FolderPicker,
    ReleasePicker,
    RuntimePicker,
)
from tests.installer.tui.conftest import press_within, run_app


class Host(App):
    """Opens one screen and records what it dismissed with."""

    def __init__(self, make):
        super().__init__()
        self.make, self.results = make, []

    def on_mount(self):
        self.push_screen(self.make(), self.results.append)


async def settle(pilot):
    """Wait for the picker's own workers (the folder tree's loader never finishes)."""
    for _ in range(3):
        pending = [w for w in pilot.app.workers if w.group != "_loader" and not w.is_finished]
        for worker in pending:
            try:
                await worker.wait()
            except (WorkerCancelled, WorkerFailed):
                pass
        await pilot.pause()


async def after_debounce(pilot):
    await pilot.pause(DEBOUNCE_SECONDS + 0.2)
    await settle(pilot)


def texts(app):
    return "\n".join(str(s.render()) for s in app.screen.query(Static))


def folder_host(bridge, start="~/embeddington", root=None):
    return Host(lambda: FolderPicker(bridge, start, root=root))


def checks_calls(bridge):
    return [c for c in bridge.calls if c[0] == "check_dir"]


# ---- folder picker ---------------------------------------------------------------


def test_folder_refusal_disables_use_button():
    bridge = FakeBridge()
    bridge.dir_checks["~/embeddington"] = [
        PathCheck("writable", "ok", "You can write here."),
        PathCheck("empty", "refuse", "That folder already has other files in it."),
    ]
    app = folder_host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        use = app.screen.query_one("#use-folder", Button)
        assert use.disabled
        shown = texts(app)
        assert "REFUSE" in shown and "OK" in shown  # a word for each, never colour alone
        assert "already has other files" in shown
        await press_within(pilot, "escape")
        await pilot.pause()
        assert app.results == [None]

    run_app(app, scenario)


def test_folder_warning_relabels_button():
    bridge = FakeBridge()
    bridge.dir_checks["~/embeddington"] = [PathCheck("disk", "warn", "Only 8 GB free.")]
    app = folder_host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        use = app.screen.query_one("#use-folder", Button)
        assert not use.disabled
        assert str(use.label) == "Use it anyway"
        assert "WARN" in texts(app)
        use.focus()
        await press_within(pilot, "enter")
        await pilot.pause()
        assert app.results == ["~/embeddington"]

    run_app(app, scenario)


def test_folder_ok_button_says_use_this_folder():
    bridge = FakeBridge()
    app = folder_host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        use = app.screen.query_one("#use-folder", Button)
        assert not use.disabled
        assert str(use.label) == "Use this folder"

    run_app(app, scenario)


def test_folder_typing_is_debounced():
    bridge = FakeBridge()
    app = folder_host(bridge, start="/a")

    async def scenario(pilot):
        await settle(pilot)
        before = len(checks_calls(bridge))
        app.screen.query_one(Input).focus()
        await press_within(pilot, "b", "c", "d", "e", "f")  # five keystrokes in a blink
        await pilot.pause()
        assert len(checks_calls(bridge)) == before  # nothing yet
        assert app.screen.query_one("#use-folder", Button).disabled  # not checked yet
        await after_debounce(pilot)
        calls = checks_calls(bridge)
        assert len(calls) == before + 1
        assert calls[-1][1] == ("/abcdef",)  # typing appends to the start path

    run_app(app, scenario)


def test_folder_refocus_keeps_the_typed_path():
    bridge = FakeBridge()
    app = folder_host(bridge, start="~/embeddington")

    async def scenario(pilot):
        await settle(pilot)
        field = app.screen.query_one(Input)
        app.screen.query_one("#cancel-folder").focus()
        field.focus()
        await press_within(pilot, "x")
        await pilot.pause()
        assert field.value == "~/embeddingtonx"  # appended; nothing was wiped

    run_app(app, scenario)


def test_folder_late_result_for_old_text_is_dropped():
    bridge = FakeBridge()
    bridge.dir_checks["/old"] = [PathCheck("empty", "refuse", "OLDWORDS")]
    app = folder_host(bridge, start="/old")

    async def scenario(pilot):
        await settle(pilot)
        assert "OLDWORDS" in texts(app)
        picker = app.screen
        picker.query_one(Input).value = "/new"
        await after_debounce(pilot)
        assert "OLDWORDS" not in texts(app)
        assert not picker.query_one("#use-folder", Button).disabled

    run_app(app, scenario)


def test_folder_check_failure_shows_card_and_blocks_use():
    bridge = FakeBridge().queue("check_dir", "EMB-41")
    app = folder_host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        assert app.screen.query_one("#use-folder", Button).disabled
        await press_within(pilot, "escape")
        await pilot.pause()
        assert app.results == [None]

    run_app(app, scenario)


def test_folder_late_result_after_escape_is_harmless():
    bridge = FakeBridge()
    app = folder_host(bridge)

    async def scenario(pilot):
        await press_within(pilot, "escape")  # leave before the first check lands
        await settle(pilot)
        await pilot.pause(DEBOUNCE_SECONDS + 0.2)
        assert app.results == [None]

    run_app(app, scenario)


def test_folder_tree_pick_fills_the_input_and_lists_only_directories(tmp_path):
    (tmp_path / "alpha").mkdir()
    (tmp_path / "afile.txt").write_text("x")
    bridge = FakeBridge()
    app = folder_host(bridge, start="/start", root=tmp_path)

    async def scenario(pilot):
        await settle(pilot)
        tree = app.screen.query_one(DirectoryTree)
        await pilot.pause(0.3)
        await settle(pilot)
        names = [str(n.label) for n in tree.root.children]
        assert names == ["alpha"]
        tree.post_message(
            DirectoryTree.DirectorySelected(tree.root.children[0], tmp_path / "alpha")
        )
        await pilot.pause()
        assert app.screen.query_one(Input).value == str(tmp_path / "alpha")

    run_app(app, scenario)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every folder")
def test_unreadable_directory_does_not_crash(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    (tmp_path / "open").mkdir()
    bridge = FakeBridge()
    app = folder_host(bridge, start="/start", root=tmp_path)
    locked.chmod(0)

    async def scenario(pilot):
        await settle(pilot)
        tree = app.screen.query_one(DirectoryTree)
        await pilot.pause(0.3)
        await settle(pilot)
        node = next(n for n in tree.root.children if str(n.label) == "locked")
        node.expand()
        await pilot.pause(0.3)
        await settle(pilot)
        assert [str(n.label) for n in node.children] == ["(can't read)"]
        # picking the placeholder changes nothing
        tree.post_message(
            DirectoryTree.DirectorySelected(node.children[0], locked / "(can't read)")
        )
        await pilot.pause()
        assert app.screen.query_one(Input).value == "/start"
        await press_within(pilot, "escape")
        await pilot.pause()
        assert app.results == [None]

    try:
        run_app(app, scenario)
    finally:
        locked.chmod(stat.S_IRWXU)


# ---- runtime picker --------------------------------------------------------------

RUNTIME_OPTIONS = [
    {
        "value": "use",
        "label": "Use OrbStack",
        "recommended": True,
        "reason": "it's running and answered in 41 ms",
        "evidence": {"runtime": "OrbStack", "answered_in": "41 ms"},
    },
    {
        "value": "install:colima",
        "label": "Install Colima",
        "recommended": False,
        "reason": "a free runtime from Homebrew",
        "evidence": {},
    },
]


def test_runtime_recommended_first_and_other_entry():
    app = Host(lambda: RuntimePicker(RUNTIME_OPTIONS))

    async def scenario(pilot):
        await settle(pilot)
        options = app.screen.query_one(OptionList)
        assert options.option_count == 3
        first = str(options.get_option_at_index(0).prompt)
        assert "Use OrbStack (Recommended)" in first
        assert "it's running and answered in 41 ms" in first
        assert "answered_in: 41 ms" in first  # the evidence
        second = str(options.get_option_at_index(1).prompt)
        assert "(Recommended)" not in second
        assert str(options.get_option_at_index(2).prompt).startswith("Other…")
        # the engine's answer for a row comes back as its value
        await press_within(pilot, "down", "enter")
        await pilot.pause()
        assert app.results == ["install:colima"]

    run_app(app, scenario)


def test_runtime_other_passes_text_through_unchanged():
    app = Host(lambda: RuntimePicker(RUNTIME_OPTIONS))

    async def scenario(pilot):
        await settle(pilot)
        other = app.screen.query_one("#other-input", Input)
        assert not other.display  # hidden until Other… is chosen
        await press_within(pilot, "down", "down", "enter")
        await pilot.pause()
        assert other.display and app.screen.focused is other
        other.value = " /var/run/[bold]docker.sock "
        await press_within(pilot, "enter")
        await pilot.pause()
        assert app.results == [" /var/run/[bold]docker.sock "]

    run_app(app, scenario)


def test_runtime_other_empty_is_not_accepted():
    app = Host(lambda: RuntimePicker(RUNTIME_OPTIONS))

    async def scenario(pilot):
        await settle(pilot)
        await press_within(pilot, "down", "down", "enter")
        await pilot.pause()
        await press_within(pilot, "enter")
        await pilot.pause()
        assert app.results == []
        assert isinstance(app.screen, RuntimePicker)

    run_app(app, scenario)


def test_runtime_picker_survives_odd_options():
    odd = [{"value": "x"}, {"label": None, "evidence": ["not", "a", "dict"]}]
    app = Host(lambda: RuntimePicker(odd))

    async def scenario(pilot):
        await settle(pilot)
        await press_within(pilot, "escape")
        await pilot.pause()
        assert app.results == [None]

    run_app(app, scenario)


# ---- release picker --------------------------------------------------------------


def release_picker(bridge=None):
    bridge = bridge or FakeBridge()
    options = bridge.plan()["questions"][2]["options"]
    return Host(lambda: ReleasePicker(options, bridge.offered_releases()))


def test_release_default_all_and_subset_answer():
    app = release_picker()

    async def scenario(pilot):
        await settle(pilot)
        radios = app.screen.query_one(RadioSet)
        assert radios.pressed_index == 0  # All releases is the default
        assert "All releases" in texts(app) or any(
            "All releases" in str(b.label) for b in radios.children
        )
        assert not app.screen.query_one(SelectionList).display
        # OK straight away gives the plan's own word
        app.screen.query_one("#use-releases", Button).focus()
        await press_within(pilot, "enter")
        await pilot.pause()
        assert app.results == ["all"]

    run_app(app, scenario)


def test_release_subset_returns_names_joined_by_commas():
    app = release_picker()

    async def scenario(pilot):
        await settle(pilot)
        app.screen.query_one("#pick-releases").value = True
        await pilot.pause()
        checklist = app.screen.query_one(SelectionList)
        assert checklist.display
        checklist.deselect("yokohama")
        await pilot.pause()
        app.screen.query_one("#use-releases", Button).focus()
        await press_within(pilot, "enter")
        await pilot.pause()
        assert app.results == ["zurich,australia"]

    run_app(app, scenario)


def test_release_checklist_shows_status_frozen_date_and_size():
    app = release_picker()

    async def scenario(pilot):
        await settle(pilot)
        app.screen.query_one("#pick-releases").value = True
        await pilot.pause()
        checklist = app.screen.query_one(SelectionList)
        first = str(checklist.get_option_at_index(0).prompt)
        assert "Yokohama" in first
        assert "frozen since 2026-03-12" in first
        assert "540 MB" in first
        assert "current" in str(checklist.get_option_at_index(2).prompt)

    run_app(app, scenario)


def test_release_last_tick_refused():
    app = release_picker()

    async def scenario(pilot):
        await settle(pilot)
        app.screen.query_one("#pick-releases").value = True
        await pilot.pause()
        checklist = app.screen.query_one(SelectionList)
        checklist.deselect("yokohama")
        checklist.deselect("zurich")
        await pilot.pause()
        checklist.deselect("australia")
        await pilot.pause()
        await settle(pilot)
        assert list(checklist.selected) == ["australia"]  # put back
        assert "Keep at least one release." in texts(app)
        checklist.select("zurich")  # a later valid change clears the line
        await pilot.pause()
        assert "Keep at least one release." not in texts(app)

    run_app(app, scenario)


def test_release_total_size_updates():
    app = release_picker()

    async def scenario(pilot):
        await settle(pilot)
        total = app.screen.query_one("#release-total", Static)
        app.screen.query_one("#pick-releases").value = True
        await pilot.pause()
        assert str(total.render()) == "Picked: 3 releases · 1.8 GB to download"
        checklist = app.screen.query_one(SelectionList)
        checklist.deselect("yokohama")
        await pilot.pause()
        assert str(total.render()) == "Picked: 2 releases · 1.3 GB to download"
        checklist.deselect("zurich")
        await pilot.pause()
        assert str(total.render()) == "Picked: 1 release · 650 MB to download"

    run_app(app, scenario)


def test_release_picker_with_no_offered_releases_closes():
    app = Host(lambda: ReleasePicker([], []))

    async def scenario(pilot):
        await settle(pilot)
        await press_within(pilot, "escape")
        await pilot.pause()
        assert app.results == [None]

    run_app(app, scenario)


# ---- every picker opens and closes -------------------------------------------------


def test_every_picker_opens_and_closes_under_timeout():
    bridge = FakeBridge()
    options = bridge.plan()["questions"][2]["options"]
    makers = [
        lambda: FolderPicker(bridge, "~/embeddington"),
        lambda: RuntimePicker(RUNTIME_OPTIONS),
        lambda: ReleasePicker(options, bridge.offered_releases()),
    ]
    for make in makers:
        app = Host(make)

        async def scenario(pilot, app=app):
            await pilot.pause()
            await press_within(pilot, "escape")
            await pilot.pause()
            assert app.results == [None]

        run_app(app, scenario)


# ---- wired into the review screen ----------------------------------------------------


def choices_host(bridge=None):
    bridge = bridge or FakeBridge()
    return Host(lambda: ChoicesScreen(bridge, bridge.plan())), bridge


def test_change_buttons_open_the_real_pickers():
    app, bridge = choices_host()

    async def scenario(pilot):
        await settle(pilot)
        for qid, kind in (
            ("install_dir", FolderPicker),
            ("runtime", RuntimePicker),
            ("releases", ReleasePicker),
        ):
            app.screen.query_one(f"#change-{qid}").focus()
            await press_within(pilot, "enter")
            await settle(pilot)
            assert isinstance(app.screen, kind), qid
            await press_within(pilot, "escape")
            await pilot.pause()
            assert isinstance(app.screen, ChoicesScreen)

    run_app(app, scenario)


def test_pickers_set_answers_on_the_review_screen():
    app, bridge = choices_host()

    async def scenario(pilot):
        await settle(pilot)
        screen = app.screen
        # runtime: pick the second row
        screen.query_one("#change-runtime").focus()
        await press_within(pilot, "enter")
        await settle(pilot)
        await press_within(pilot, "down", "enter")
        await pilot.pause()
        assert screen.answers["runtime"] == "install:colima"
        # releases: pick two
        screen.query_one("#change-releases").focus()
        await press_within(pilot, "enter")
        await settle(pilot)
        app.screen.query_one("#pick-releases").value = True
        await pilot.pause()
        app.screen.query_one(SelectionList).deselect("yokohama")
        await pilot.pause()
        app.screen.query_one("#use-releases", Button).focus()
        await press_within(pilot, "enter")
        await pilot.pause()
        assert screen.answers["releases"] == "zurich,australia"
        # folder: type a path and use it
        screen.query_one("#change-install_dir").focus()
        await press_within(pilot, "enter")
        await settle(pilot)
        app.screen.query_one(Input).value = "~/elsewhere"
        await after_debounce(pilot)
        app.screen.query_one("#use-folder", Button).focus()
        await press_within(pilot, "enter")
        await pilot.pause()
        assert screen.answers["install_dir"] == "~/elsewhere"
        assert screen.given == {"runtime", "releases", "install_dir"}

    run_app(app, scenario)


def test_release_change_falls_back_when_the_list_cannot_be_read():
    bridge = FakeBridge().queue("offered_releases", "EMB-41")
    app, _ = choices_host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        app.screen.query_one("#change-releases").focus()
        await press_within(pilot, "enter")
        await settle(pilot)
        assert not isinstance(app.screen, ChoicesScreen)  # a list of the plan's own options
        assert "EMB-41" in "".join(str(s.render()) for s in app.screen.query(Static))
        await press_within(pilot, "escape")
        await pilot.pause()
        assert isinstance(app.screen, ChoicesScreen)

    run_app(app, scenario)


def test_folder_picker_is_never_given_unchecked_dir_to_use_without_a_word():
    # a path typed in the picker reaches the bridge exactly as typed
    bridge = FakeBridge()
    app = folder_host(bridge, start="~/x")

    async def scenario(pilot):
        await settle(pilot)
        assert checks_calls(bridge)[0][1] == ("~/x",)

    run_app(app, scenario)


def test_double_press_on_releases_change_opens_one_picker():
    bridge = FakeBridge()
    app, _ = choices_host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        screen = app.screen
        screen.open_release_picker(screen.questions[2])
        screen.open_release_picker(screen.questions[2])
        await settle(pilot)
        assert isinstance(app.screen, ReleasePicker)
        await press_within(pilot, "escape")
        await pilot.pause()
        assert isinstance(app.screen, ChoicesScreen)  # no second picker underneath
        assert [c for c in bridge.calls if c[0] == "offered_releases"] == [("offered_releases", ())]

    run_app(app, scenario)
