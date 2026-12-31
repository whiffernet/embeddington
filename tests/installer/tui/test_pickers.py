"""The three pickers behind the review screen's Change… buttons."""

import os
import stat
import threading
from pathlib import Path

import pytest
from rich.cells import cell_len
from textual.app import App
from textual.screen import ModalScreen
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

from installer.tui import app as tui_app
from installer.tui.bridge import Offered, PathCheck
from installer.tui.demo import FakeBridge
from installer.tui.install.choices import ChoicesScreen
from installer.tui.install.pickers import (
    DEBOUNCE_SECONDS,
    SUGGESTION_CELLS,
    FolderPicker,
    ReleasePicker,
    RuntimePicker,
)
from tests.installer.tui.conftest import (
    focus_and_press,
    on_top,
    press_within,
    ready,
    run_app,
    wait_until,
)


class Host(App):
    """Opens one screen and records what it dismissed with."""

    def __init__(self, make):
        super().__init__()
        self.make, self.results = make, []

    def on_mount(self):
        self.push_screen(self.make(), self.results.append)


class StyledHost(Host):
    """The same with the app's styles, for what has to fit a window."""

    CSS_PATH = Path(tui_app.__file__).with_name("app.tcss")


async def settle(pilot):
    """Wait for the top screen to be ready and for the picker's own workers.

    (The folder tree's loader never finishes, so it is not waited for.)
    """
    await wait_until(pilot, lambda: ready(pilot.app.screen))
    for _ in range(3):
        pending = [w for w in pilot.app.workers if w.group != "_loader" and not w.is_finished]
        for worker in pending:
            try:
                await worker.wait()
            except (WorkerCancelled, WorkerFailed):
                pass
        await wait_until(pilot, lambda: ready(pilot.app.screen))
        await pilot.pause()


async def after_debounce(pilot, bridge):
    """Wait for the debounced check of the path now typed to be asked, then for its answer."""
    typed = pilot.app.screen.query_one(Input).value
    await wait_until(pilot, lambda: checks_calls(bridge)[-1:] == [("check_dir", (typed,))])
    await settle(pilot)


async def closed(pilot):
    """Wait until the picker has handed back its answer."""
    await wait_until(pilot, lambda: pilot.app.results)


async def pick_some(pilot):
    """Choose "pick releases" on the release picker and wait for its checklist to show."""
    app = pilot.app
    app.screen.query_one("#pick-releases").value = True
    await wait_until(pilot, lambda: app.screen.query_one(SelectionList).display)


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
        await closed(pilot)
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
        await focus_and_press(pilot, use, "enter")
        await closed(pilot)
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
        # five keystrokes in a blink
        await focus_and_press(pilot, app.screen.query_one(Input), "b", "c", "d", "e", "f")
        await pilot.pause()
        assert len(checks_calls(bridge)) == before  # nothing yet
        assert app.screen.query_one("#use-folder", Button).disabled  # not checked yet
        await after_debounce(pilot, bridge)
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
        cancel = app.screen.query_one("#cancel-folder")
        cancel.focus()
        await wait_until(pilot, lambda: app.focused is cancel)
        await focus_and_press(pilot, field, "x")
        await wait_until(pilot, lambda: field.value != "~/embeddington")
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
        await after_debounce(pilot, bridge)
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
        await closed(pilot)
        assert app.results == [None]

    run_app(app, scenario)


def test_folder_late_result_after_escape_is_harmless():
    bridge = FakeBridge()
    app = folder_host(bridge)

    async def scenario(pilot):
        await press_within(pilot, "escape")  # leave before the first check lands
        await closed(pilot)
        await settle(pilot)
        # Nothing may happen later: a time window on purpose, not a wait for an event.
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
        await wait_until(pilot, lambda: tree.root.children)  # the folder was read
        await settle(pilot)
        names = [str(n.label) for n in tree.root.children]
        assert names == ["alpha"]
        tree.post_message(
            DirectoryTree.DirectorySelected(tree.root.children[0], tmp_path / "alpha")
        )
        field = app.screen.query_one(Input)
        await wait_until(pilot, lambda: field.value == str(tmp_path / "alpha"))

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
        await wait_until(pilot, lambda: tree.root.children)  # the folder was read
        await settle(pilot)
        node = next(n for n in tree.root.children if str(n.label) == "locked")
        node.expand()
        await wait_until(pilot, lambda: node.children)  # and the locked one was tried
        await settle(pilot)
        assert [str(n.label) for n in node.children] == ["(can't read)"]
        # picking the placeholder changes nothing
        tree.post_message(
            DirectoryTree.DirectorySelected(node.children[0], locked / "(can't read)")
        )
        await pilot.pause()
        assert app.screen.query_one(Input).value == "/start"
        await press_within(pilot, "escape")
        await closed(pilot)
        assert app.results == [None]

    try:
        run_app(app, scenario)
    finally:
        locked.chmod(stat.S_IRWXU)


# ---- the suggested folder --------------------------------------------------------


def busy_folder(bridge, folder, suggestion):
    """Make ``folder`` refused, with ``suggestion`` offered instead."""
    bridge.dir_checks[folder] = [
        PathCheck("empty", "refuse", f"{folder} already has other files in it.", suggestion)
    ]


def suggested(app):
    return app.screen.query_one("#use-suggestion", Button)


@pytest.mark.parametrize(
    "checks",
    [
        [PathCheck("empty", "ok", "The folder is empty.")],
        [PathCheck("disk", "warn", "Only 8 GB free.")],
        [PathCheck("writable", "refuse", "You can't write to /srv.")],
    ],
)
def test_a_folder_without_a_suggestion_offers_none(checks):
    bridge = FakeBridge()
    bridge.dir_checks["~/embeddington"] = checks
    app = folder_host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        assert not suggested(app).display

    run_app(app, scenario)


def test_the_suggested_folder_is_a_button_that_types_and_checks_it():
    bridge = FakeBridge()
    busy_folder(bridge, "/srv/a", "/srv/a/embeddington")
    app = folder_host(bridge, start="/srv/a")

    async def scenario(pilot):
        await settle(pilot)
        field = app.screen.query_one(Input)
        assert app.focused is field
        offer = suggested(app)
        assert offer.display and str(offer.label) == "Use /srv/a/embeddington"
        await focus_and_press(pilot, offer, "enter")
        await wait_until(pilot, lambda: field.value == "/srv/a/embeddington")
        assert app.focused is field
        assert not offer.display
        await after_debounce(pilot, bridge)
        assert not offer.display
        assert app.results == []  # typed and checked, not yet chosen
        use = app.screen.query_one("#use-folder", Button)
        assert not use.disabled
        await focus_and_press(pilot, use, "enter")
        await closed(pilot)
        assert app.results == ["/srv/a/embeddington"]

    run_app(app, scenario)


@pytest.mark.parametrize("cells", [2, 8])
def test_a_double_click_on_the_suggestion_does_not_cancel(cells):
    """The first click hides the button; the second must find nothing in its place."""
    bridge = FakeBridge()
    busy_folder(bridge, "/srv/a", "/srv/a/embeddington")
    app = StyledHost(lambda: FolderPicker(bridge, "/srv/a"))

    async def scenario(pilot):
        await settle(pilot)
        picker = app.screen
        where = suggested(app).region.offset + (cells, 1)
        await pilot.click(offset=where)
        await wait_until(pilot, lambda: not suggested(app).display)
        await pilot.pause()
        await pilot.click(offset=where)
        await pilot.pause()
        assert app.results == [] and app.screen is picker
        await after_debounce(pilot, bridge)
        assert picker.query_one(Input).value == "/srv/a/embeddington"

    run_app(app, scenario, size=(80, 24))


def test_a_suggestion_that_is_refused_shows_its_own_checks():
    bridge = FakeBridge()
    busy_folder(bridge, "/srv/a", "/srv/a/embeddington")
    busy_folder(bridge, "/srv/a/embeddington", "/srv/a/embeddington/embeddington")
    app = folder_host(bridge, start="/srv/a")

    async def scenario(pilot):
        await settle(pilot)
        await focus_and_press(pilot, suggested(app), "enter")
        await wait_until(pilot, lambda: app.screen.query_one(Input).value.endswith("ton"))
        await after_debounce(pilot, bridge)
        assert "/srv/a/embeddington already has other files" in texts(app)
        assert app.screen.query_one("#use-folder", Button).disabled
        assert str(suggested(app).label) == "Use …/embeddington/embeddington"

    run_app(app, scenario)


def test_typing_takes_the_suggestion_away_and_keeps_the_keyboard():
    bridge = FakeBridge()
    busy_folder(bridge, "/srv/a", "/srv/a/embeddington")
    busy_folder(bridge, "/srv/ab", "/srv/ab/embeddington")
    app = folder_host(bridge, start="/srv/a")

    async def scenario(pilot):
        await settle(pilot)
        field = app.screen.query_one(Input)
        app.screen.DEBOUNCE = 60  # no answer comes before the look below
        await press_within(pilot, "b")
        await wait_until(pilot, lambda: field.value == "/srv/ab")
        assert not suggested(app).display  # it was for the folder typed before
        app.screen.DEBOUNCE = DEBOUNCE_SECONDS
        app.screen._start_check()
        await after_debounce(pilot, bridge)
        assert suggested(app).display and app.focused is field
        await press_within(pilot, "c")
        await wait_until(pilot, lambda: field.value == "/srv/abc")
        await after_debounce(pilot, bridge)
        assert not suggested(app).display and app.focused is field

    run_app(app, scenario)


def test_a_failed_check_takes_the_suggestion_away():
    bridge = FakeBridge()
    busy_folder(bridge, "/srv/a", "/srv/a/embeddington")
    app = folder_host(bridge, start="/srv/a")

    async def scenario(pilot):
        await settle(pilot)
        assert suggested(app).display
        bridge.queue("check_dir", "EMB-41")
        app.screen._start_check()
        await settle(pilot)
        assert not suggested(app).display

    run_app(app, scenario)


def test_an_empty_field_offers_no_folder():
    bridge = FakeBridge()
    busy_folder(bridge, "", "/srv/a/embeddington")
    app = folder_host(bridge, start="")

    async def scenario(pilot):
        await settle(pilot)
        assert not suggested(app).display

    run_app(app, scenario)


def test_the_suggested_folder_is_reached_with_the_keyboard():
    bridge = FakeBridge()
    busy_folder(bridge, "/srv/a", "/srv/a/embeddington")
    app = folder_host(bridge, start="/srv/a")

    async def scenario(pilot):
        await settle(pilot)
        app.screen.query_one("#cancel-folder").focus()
        await press_within(pilot, "tab")
        await wait_until(pilot, lambda: app.focused is suggested(app))

    run_app(app, scenario)


@pytest.mark.parametrize(
    "folder",
    [
        "/home/pat/" + "a-long-folder-name/" * 6 + "embeddington",
        "/home/pat/" + "\u5199\u771f\u96c6" * 12 + "/embeddington",
        "/[b]x[/]/embeddington",
        "/srv/two\nlines\x1b[31m/embeddington",
    ],
)
def test_the_label_is_plain_short_text_and_the_whole_folder_is_used(folder):
    bridge = FakeBridge()
    busy_folder(bridge, "/srv/a", folder)
    app = StyledHost(lambda: FolderPicker(bridge, "/srv/a"))

    async def scenario(pilot):
        await settle(pilot)
        offer = suggested(app)
        label = str(offer.label)
        assert label.startswith("Use ") and label.endswith("/embeddington")
        assert label.isprintable() and cell_len(label) <= SUGGESTION_CELLS
        if "[b]" in folder:
            assert label == f"Use {folder}"  # markup is shown, not read
        # the whole row fits in the box of a narrow window, on one line
        box = app.screen.query_one("#folder-picker").content_region
        for button in (offer, app.screen.query_one("#cancel-folder", Button)):
            assert box.contains_region(button.region) and button.region.height == 3
        await focus_and_press(pilot, offer, "enter")
        field = app.screen.query_one(Input)
        await wait_until(pilot, lambda: field.value != "/srv/a")
        await after_debounce(pilot, bridge)
        assert checks_calls(bridge)[-1][1] == (field.value,)
        if folder.isprintable():
            assert field.value == folder

    run_app(app, scenario, size=(80, 24))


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
        await closed(pilot)
        assert app.results == ["install:colima"]

    run_app(app, scenario)


def test_runtime_other_passes_text_through_unchanged():
    app = Host(lambda: RuntimePicker(RUNTIME_OPTIONS))

    async def scenario(pilot):
        await settle(pilot)
        other = app.screen.query_one("#other-input", Input)
        assert not other.display  # hidden until Other… is chosen
        await press_within(pilot, "down", "down", "enter")
        await wait_until(pilot, lambda: app.screen.focused is other)
        assert other.display and app.screen.focused is other
        other.value = " /var/run/[bold]docker.sock "
        await press_within(pilot, "enter")
        await closed(pilot)
        assert app.results == [" /var/run/[bold]docker.sock "]

    run_app(app, scenario)


def test_runtime_other_empty_is_not_accepted():
    app = Host(lambda: RuntimePicker(RUNTIME_OPTIONS))

    async def scenario(pilot):
        await settle(pilot)
        await press_within(pilot, "down", "down", "enter")
        other = app.screen.query_one("#other-input", Input)
        await wait_until(pilot, lambda: app.screen.focused is other)
        await press_within(pilot, "enter")
        await pilot.pause()
        assert app.results == []
        await wait_until(pilot, lambda: on_top(app, RuntimePicker))

    run_app(app, scenario)


def test_runtime_picker_survives_odd_options():
    odd = [{"value": "x"}, {"label": None, "evidence": ["not", "a", "dict"]}]
    app = Host(lambda: RuntimePicker(odd))

    async def scenario(pilot):
        await settle(pilot)
        await press_within(pilot, "escape")
        await closed(pilot)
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
        await focus_and_press(pilot, app.screen.query_one("#use-releases", Button), "enter")
        await closed(pilot)
        assert app.results == ["all"]

    run_app(app, scenario)


def test_release_subset_returns_names_joined_by_commas():
    app = release_picker()

    async def scenario(pilot):
        await settle(pilot)
        await pick_some(pilot)
        checklist = app.screen.query_one(SelectionList)
        assert checklist.display
        checklist.deselect("yokohama")
        await pilot.pause()
        await focus_and_press(pilot, app.screen.query_one("#use-releases", Button), "enter")
        await closed(pilot)
        assert app.results == ["zurich,australia"]

    run_app(app, scenario)


def test_release_checklist_shows_status_frozen_date_and_size():
    app = release_picker()

    async def scenario(pilot):
        await settle(pilot)
        await pick_some(pilot)
        checklist = app.screen.query_one(SelectionList)
        first = str(checklist.get_option_at_index(0).prompt)
        assert "Yokohama" in first
        assert "frozen since 2026-03-12" in first
        assert "540 MB" in first
        assert "current" in str(checklist.get_option_at_index(2).prompt)

    run_app(app, scenario)


def test_a_release_that_is_not_picked_has_an_empty_box():
    """The X is the only sign without colour, so it can't be there both ways (issue 223)."""
    app = release_picker()

    async def scenario(pilot):
        await settle(pilot)
        await pick_some(pilot)
        checklist = app.screen.query_one(SelectionList)

        def boxes():
            return [checklist.render_line(y).text[:3] for y in range(3)]

        assert boxes() == ["▐X▌", "▐X▌", "▐X▌"]
        checklist.deselect("zurich")
        await pilot.pause()
        assert boxes() == ["▐X▌", "▐ ▌", "▐X▌"]
        assert "Zurich" in checklist.render_line(1).text  # the rest of the line is untouched
        checklist.select("zurich")
        await pilot.pause()
        assert boxes() == ["▐X▌", "▐X▌", "▐X▌"]

    run_app(app, scenario)


def test_the_box_follows_its_release_when_the_list_is_scrolled():
    names = [f"r{n}" for n in range(40)]
    offered = [Offered(n, n.upper(), "frozen", 1_000, 1_000, None) for n in names]
    app = Host(lambda: ReleasePicker([], offered))

    async def scenario(pilot):
        await settle(pilot)
        await pick_some(pilot)
        checklist = app.screen.query_one(SelectionList)
        checklist.deselect("r20")
        checklist.scroll_to(y=20, animate=False, force=True)
        await wait_until(pilot, lambda: checklist.scroll_offset.y > 0)
        top = checklist.scroll_offset.y
        shown = [checklist.render_line(y).text for y in range(checklist.size.height)]
        for n, text in enumerate(shown, start=top):
            assert f"R{n} " in text and text.startswith("▐ ▌" if n == 20 else "▐X▌"), text
        assert any("R20 " in text for text in shown)

    run_app(app, scenario)


def test_the_way_to_pick_that_is_not_chosen_has_an_empty_circle():
    app = release_picker()

    async def scenario(pilot):
        await settle(pilot)

        def circles():
            both = (app.screen.query_one(f"#{i}") for i in ("all-releases", "pick-releases"))
            return [str(b.render())[:3] for b in both]

        assert circles() == ["▐●▌", "▐○▌"]
        await pick_some(pilot)
        await pilot.pause()
        assert circles() == ["▐○▌", "▐●▌"]

    run_app(app, scenario)


def test_release_last_tick_refused():
    app = release_picker()

    async def scenario(pilot):
        await settle(pilot)
        await pick_some(pilot)
        checklist = app.screen.query_one(SelectionList)
        checklist.deselect("yokohama")
        checklist.deselect("zurich")
        await pilot.pause()
        checklist.deselect("australia")
        await wait_until(pilot, lambda: "Keep at least one release." in texts(app))
        await settle(pilot)
        assert list(checklist.selected) == ["australia"]  # put back
        assert "Keep at least one release." in texts(app)
        checklist.select("zurich")  # a later valid change clears the line
        await wait_until(pilot, lambda: "Keep at least one release." not in texts(app))

    run_app(app, scenario)


def test_release_total_size_updates():
    app = release_picker()

    async def scenario(pilot):
        await settle(pilot)
        total = app.screen.query_one("#release-total", Static)
        await pick_some(pilot)

        def shows(text):
            return lambda: str(total.render()) == text

        await wait_until(pilot, shows("Picked: 3 releases · 1.8 GB to download"))
        checklist = app.screen.query_one(SelectionList)
        checklist.deselect("yokohama")
        await wait_until(pilot, shows("Picked: 2 releases · 1.3 GB to download"))
        checklist.deselect("zurich")
        await wait_until(pilot, shows("Picked: 1 release · 650 MB to download"))

    run_app(app, scenario)


def test_picking_releases_says_how_to_add_one_later():
    app = release_picker()
    later = "To add one later: embeddington releases add NAME"

    async def scenario(pilot):
        await settle(pilot)
        note = app.screen.query_one("#release-later", Static)
        assert not note.display  # All releases leaves nothing out
        await pick_some(pilot)
        await wait_until(pilot, lambda: note.display and str(note.render()) == later)

    run_app(app, scenario)


def test_release_picker_with_no_offered_releases_closes():
    app = Host(lambda: ReleasePicker([], []))

    async def scenario(pilot):
        await settle(pilot)
        await press_within(pilot, "escape")
        await closed(pilot)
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
            await wait_until(pilot, lambda: on_top(app, ModalScreen))
            await press_within(pilot, "escape")
            await closed(pilot)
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
            await focus_and_press(pilot, app.screen.query_one(f"#change-{qid}"), "enter")
            await wait_until(pilot, lambda kind=kind: on_top(app, kind))
            await settle(pilot)
            await wait_until(pilot, lambda: on_top(app, kind))
            await press_within(pilot, "escape")
            await wait_until(pilot, lambda: on_top(app, ChoicesScreen))

    run_app(app, scenario)


def test_pickers_set_answers_on_the_review_screen():
    app, bridge = choices_host()

    async def scenario(pilot):
        await settle(pilot)
        screen = app.screen
        # runtime: pick the second row
        await focus_and_press(pilot, screen.query_one("#change-runtime"), "enter")
        await wait_until(pilot, lambda: on_top(app, RuntimePicker))
        await settle(pilot)
        await press_within(pilot, "down", "enter")
        await wait_until(pilot, lambda: app.screen is screen and "runtime" in screen.given)
        assert screen.answers["runtime"] == "install:colima"
        # releases: pick two
        await focus_and_press(pilot, screen.query_one("#change-releases"), "enter")
        await wait_until(pilot, lambda: on_top(app, ReleasePicker))
        await settle(pilot)
        await pick_some(pilot)
        app.screen.query_one(SelectionList).deselect("yokohama")
        await pilot.pause()
        await focus_and_press(pilot, app.screen.query_one("#use-releases", Button), "enter")
        await wait_until(pilot, lambda: app.screen is screen and "releases" in screen.given)
        assert screen.answers["releases"] == "zurich,australia"
        # folder: type a path and use it
        await focus_and_press(pilot, screen.query_one("#change-install_dir"), "enter")
        await wait_until(pilot, lambda: on_top(app, FolderPicker))
        await settle(pilot)
        app.screen.query_one(Input).value = "~/elsewhere"
        await after_debounce(pilot, bridge)
        await focus_and_press(pilot, app.screen.query_one("#use-folder", Button), "enter")
        await wait_until(pilot, lambda: app.screen is screen and "install_dir" in screen.given)
        assert screen.answers["install_dir"] == "~/elsewhere"
        assert screen.given == {"runtime", "releases", "install_dir"}

    run_app(app, scenario)


def test_release_change_falls_back_when_the_list_cannot_be_read():
    bridge = FakeBridge().queue("offered_releases", "EMB-41")
    app, _ = choices_host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        choices = app.screen
        await focus_and_press(pilot, choices.query_one("#change-releases"), "enter")
        await wait_until(pilot, lambda: app.screen is not choices and ready(app.screen))
        await settle(pilot)
        assert not isinstance(app.screen, ChoicesScreen)  # a list of the plan's own options
        assert "EMB-41" in "".join(str(s.render()) for s in app.screen.query(Static))
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: on_top(app, ChoicesScreen))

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
    """The second press comes while the first one's list is still being read."""
    bridge = FakeBridge()
    read, begun, go_on = bridge.offered_releases, [], threading.Event()

    def slow():
        begun.append(1)
        assert go_on.wait(5)
        return read()

    bridge.offered_releases = slow
    app, _ = choices_host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        screen = app.screen
        screen.open_release_picker(screen.questions[2])
        await wait_until(pilot, lambda: begun)
        screen.open_release_picker(screen.questions[2])
        await pilot.pause()
        go_on.set()
        await wait_until(pilot, lambda: on_top(app, ReleasePicker))
        await settle(pilot)
        await wait_until(pilot, lambda: on_top(app, ReleasePicker))
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: app.screen is screen and ready(screen))
        await wait_until(pilot, lambda: on_top(app, ChoicesScreen))  # no second picker underneath
        assert [c for c in bridge.calls if c[0] == "offered_releases"] == [("offered_releases", ())]

    try:
        run_app(app, scenario)
    finally:
        go_on.set()
