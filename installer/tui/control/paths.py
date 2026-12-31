"""The control center's Paths tab: where embeddington lives and where it keeps its data.

Three panels from three engine reads, each in a thread worker of its own: the install folder
(its ``install.path`` setting, then ``bridge.check_dir`` on it, one row per check with its
word ``OK``, ``WARN`` or ``REFUSE``), the state folder (read-only, with how it was found:
``EMBEDDINGTON_HOME``, ``XDG_DATA_HOME`` or the default location) and the data volumes from the
metrics. A read that fails shows its error card in place of what it feeds and never blanks the
rest. A second request for a read still going only marks it to run once more.

There is no button to move the install folder: that isn't in the app yet, and the tab
says where the steps are. **Uninstall…** shows what there is to remove (`UninstallScreen`) and, on
yes, ends the app so that the command can ask in the terminal. It waits for a run and for what is
being saved.
Every worker result first checks the tab is still attached. All text from the engine is
untrusted: cleaned, shown as plain `Text`, never read as markup.
"""

from __future__ import annotations

import contextlib
from typing import Any

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Button, Static

from installer.tui.beside import beside_run
from installer.tui.bridge import BridgeError, PathCheck, SettingView, human_size, one_line
from installer.tui.control.common import (
    BUSY_TEXT,
    broken_panel,
    count,
    line,
    unexpected_card,
)
from installer.tui.control.uninstall import UninstallScreen
from installer.tui.widgets import CardView, StateWord

READING = "Reading…"
INSTALL_KEY = "install.path"
STATE_KEY = "state.dir"
NAME_LIMIT = 40
MOVE_TEXT = "To move the install folder, see Moving the install folder in docs/updates.md."
READ_ONLY_TEXT = "Read-only: the app never moves or changes this folder."
SAVING_TEXT = "Something is still being saved. Try again in a moment."
# The app's workers that write: a setting, the theme, the debug bundle. An approved change writes
# too, but its window covers the tabs until it is done.
WRITERS = ("save-setting", "theme-save", "bundle-copy")
SOURCES = ("settings", "metrics", "checks")
PANEL_IDS = {"install": "#panel-install", "state": "#panel-state", "volumes": "#panel-volumes"}
# Each panel and the reads it is drawn from.
PANELS = {
    "install": ("settings", "checks"),
    "state": ("settings",),
    "volumes": ("metrics",),
}
LEVEL_WORDS = {"ok": "OK", "warn": "WARN", "refuse": "REFUSE"}


class PathsTab(VerticalScroll):
    """Paths: the install folder and its checks, the state folder, the data volumes.

    Attributes:
        bridge: The engine bridge (or the demo's double).
        flows: The flow runner (unused here; every tab is built the same way).
        data: Each read's latest answer by source name: the engine's value or the
            `BridgeError` it raised. A source is missing until its first answer arrives.
    """

    DEFAULT_CSS = """
    PathsTab { padding: 0 1; }
    PathsTab Vertical, PathsTab Horizontal { height: auto; }
    PathsTab .panel { height: auto; border: round $primary; padding: 0 1; margin-bottom: 1; }
    PathsTab .line { height: auto; }
    PathsTab .w-ok { color: $success; }
    PathsTab .w-bad { color: $error; }
    PathsTab .note { color: $text-muted; }
    PathsTab .svc-row { height: 1; }
    PathsTab .svc-row StateWord { margin-right: 1; }
    PathsTab #uninstall { margin-top: 1; }
    """

    def __init__(self, bridge, flows) -> None:
        """Keep the bridge; nothing is read until `refresh_data`.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
            flows: The flow runner (or a demo double).
        """
        super().__init__(id="paths")
        self.bridge = bridge
        self.flows = flows
        self.data: dict[str, Any] = {}
        self._inflight: set[str] = set()
        self._again: set[str] = set()
        self._install_path: str | None = None  # what the checks are read for
        self._asking = False  # the uninstall window is open

    # ---- layout -------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        """The three panels, the note about moving the install folder, and Uninstall."""
        for name, title in (
            ("install", "Install folder"),
            ("state", "State folder"),
            ("volumes", "Data volumes"),
        ):
            panel = Vertical(
                Vertical(Static(READING, classes="note", markup=False), id=f"{name}-body"),
                id=f"panel-{name}",
                classes="panel",
            )
            panel.border_title = title
            yield panel
        yield Static(MOVE_TEXT, classes="note", markup=False)
        yield Button("Uninstall…", id="uninstall")

    # ---- uninstalling ---------------------------------------------------------------

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Show what an uninstall would ask about, unless something has to end first."""
        event.stop()
        if not self._asking and not self._refused():
            self._asking = True
            self.app.push_screen(UninstallScreen(self.bridge), self._uninstall_answered)

    def _uninstall_answered(self, yes: bool | None) -> None:
        self._asking = False
        # Asked again: a run may have started behind the window.
        if yes and not self._refused():
            self.app.close_for_uninstall()

    def _refused(self) -> bool:
        """Say so when a run is going, here or in the background, or something is being saved."""
        if getattr(self.screen, "flow_running", False):
            why = BUSY_TEXT
        elif any(w.group in WRITERS and not w.is_finished for w in self.app.workers):
            why = SAVING_TEXT
        else:
            why = beside_run(self.bridge)
        if why is not None:
            self.app.notify(why, markup=False)
        return why is not None

    # ---- reading ------------------------------------------------------------------

    def refresh_data(self) -> None:
        """Read everything again (the folder's checks follow the settings read)."""
        self._request("settings")
        self._request("metrics")

    def _request(self, source: str) -> None:
        if source in self._inflight:
            self._again.add(source)
            return
        self._inflight.add(source)
        self._read(source, self._install_path or "")

    @work(thread=True, group="paths-read")
    def _read(self, source: str, path: str) -> None:
        """Make one engine read off the event loop and hand the answer back."""
        try:
            if source == "checks":
                value: Any = self.bridge.check_dir(path)
            else:
                value = getattr(self.bridge, source)()
        except BridgeError as err:
            value = err
        except Exception as exc:  # noqa: BLE001 - the bridge only raises BridgeError; be sure
            value = BridgeError(unexpected_card(exc))
        with contextlib.suppress(RuntimeError):  # the app is closing
            self.app.call_from_thread(self._arrived, source, value)

    def _arrived(self, source: str, value: Any) -> None:
        """Take one answer (on the event loop) and redraw what it feeds."""
        if not self.is_attached:
            return
        self._inflight.discard(source)
        self.data[source] = value
        if source == "settings":
            self._install_path = self._path_in(value)
            if self._install_path:
                self._request("checks")
            else:
                self.data.pop("checks", None)
        for name, sources in PANELS.items():
            if source in sources:
                self._draw(name)
        if source in self._again:
            self._again.discard(source)
            self._request(source)

    @staticmethod
    def _path_in(views: Any) -> str | None:
        """The install folder in the settings answer, if there is one."""
        if isinstance(views, BridgeError) or not isinstance(views, list):
            return None
        view = next((v for v in views if isinstance(v, SettingView) and v.key == INSTALL_KEY), None)
        return view.value if view is not None and view.value else None

    # ---- drawing ------------------------------------------------------------------

    def _draw(self, name: str) -> None:
        # Gone with the app closing: nothing to draw on. Any other missing widget is a bug.
        if not self.query(PANEL_IDS[name]):
            return
        try:
            widgets = self._build(name)
        except Exception as exc:  # noqa: BLE001 - odd data shows a card, never a traceback
            widgets = [broken_panel(exc)]
        body = self.query_one(f"#{name}-body")
        body.remove_children()
        body.mount(*widgets)

    def _build(self, name: str) -> list[Widget]:
        if name == "install":
            return self._install()
        if name == "state":
            return self._state()
        return self._volumes()

    def _setting(self, key: str) -> SettingView | BridgeError | None | str:
        """One setting's view, its `BridgeError`, ``"reading"`` before the answer, or None."""
        views = self.data.get("settings")
        if views is None:
            return "reading"
        if isinstance(views, BridgeError):
            return views
        return next((v for v in views if isinstance(v, SettingView) and v.key == key), None)

    def _install(self) -> list[Widget]:
        view = self._setting(INSTALL_KEY)
        if view == "reading":
            return [Static(READING, classes="note", markup=False)]
        if isinstance(view, BridgeError):
            return [CardView(view.card)]
        if view is None:
            return [line("folder", "unknown")]
        out: list[Widget] = [line("folder", one_line(view.value, limit=60))]
        checks = self.data.get("checks")
        if isinstance(checks, BridgeError):
            out.append(CardView(checks.card))
        elif checks is None:
            out.append(Static(READING, classes="note", markup=False))
        else:
            for check in (c for c in checks if isinstance(c, PathCheck)):
                word = LEVEL_WORDS.get(check.level, one_line(check.level, limit=13).upper())
                out.append(
                    Horizontal(
                        StateWord(word),
                        Static(Text(one_line(check.message, limit=70)), markup=False),
                        classes="svc-row",
                    )
                )
        return out

    def _state(self) -> list[Widget]:
        view = self._setting(STATE_KEY)
        if view == "reading":
            return [Static(READING, classes="note", markup=False)]
        if isinstance(view, BridgeError):
            return [CardView(view.card)]
        if view is None:
            return [line("folder", "unknown")]
        found = one_line(view.evidence or view.source, limit=60)
        return [
            line("folder", one_line(view.value, limit=60)),
            line("found", found),
            Static(READ_ONLY_TEXT, classes="note", markup=False),
        ]

    def _volumes(self) -> list[Widget]:
        metrics = self.data.get("metrics")
        if metrics is None:
            return [Static(READING, classes="note", markup=False)]
        if isinstance(metrics, BridgeError):
            return [CardView(metrics.card)]
        if not isinstance(metrics, dict):
            raise TypeError("metrics is not a document")
        unavailable = (
            metrics.get("unavailable") if isinstance(metrics.get("unavailable"), dict) else {}
        )
        body: list[Widget] = []
        volumes = metrics.get("volumes")
        if isinstance(volumes, list):
            for vol in (v for v in volumes if isinstance(v, dict)):
                size = count(vol.get("bytes"))
                shown = human_size(size) if size is not None and size >= 0 else "—"
                name = one_line(vol.get("name") or "", limit=NAME_LIMIT)
                body.append(Static(Text(f"{name} · {shown}"), classes="line", markup=False))
            if not body:
                body.append(Static("No volumes yet.", classes="note", markup=False))
        if isinstance(unavailable.get("volumes"), dict):
            body.append(CardView(unavailable["volumes"]))
        return body or [line("volumes", "not read")]
