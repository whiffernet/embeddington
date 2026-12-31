"""The control center: the app's home once embeddington is installed.

`ControlCenter` is a screen with a `TabbedContent` of nine tabs (`NAV`, in the order of the
digit keys 1-9). Each tab's widget comes from `TAB_BUILDERS`, a mapping of nav id to a
function ``(control_center) -> Widget``; a nav id with no entry gets a labelled placeholder.
**To plug in a tab, add its builder here** (import its module, add one line to the dict); the
widget may define ``refresh_data()`` and may post `CountsChanged`. Reads refresh on mount,
on ``r`` and whenever a tab posts `FlowFinished`. Each refresh is a round of the bridge: tabs
that show the same document share one read of it.

Home keys: ``u`` update now, ``c`` health check, ``b`` copy for Claude (they work only
while Home is the open tab; ``u`` also on Updates and ``b`` on Errors), ``r`` read
everything again, ``p`` the Pending tab. The key bar shows whole hints only (`KeyBar`): at 80
columns ``t`` and ``b`` have none on Home, and work all the same.
"""

from __future__ import annotations

from collections.abc import Callable

from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import Static, TabbedContent, TabPane, Tabs

from installer.tui.control.claude import ClaudeTab
from installer.tui.control.common import (
    NAV,
    ONLY_LOOKS,
    CountsChanged,
    FlowFinished,
    FlowStarted,
    NavEntry,
    TabPlaceholder,
)
from installer.tui.control.containers import ContainersTab
from installer.tui.control.data import DataTab
from installer.tui.control.errors import ErrorsTab
from installer.tui.control.home import HomeTab
from installer.tui.control.paths import PathsTab
from installer.tui.control.pending import PendingTab
from installer.tui.control.releases import ReleasesTab
from installer.tui.control.updates import UpdatesTab
from installer.tui.widgets import KeyBar

__all__ = [
    "NAV",
    "TAB_BUILDERS",
    "ControlCenter",
    "CountsChanged",
    "FlowFinished",
    "FlowStarted",
    "NavEntry",
    "TabPlaceholder",
]

# nav id -> function building that tab's widget. Later tasks add their entry here.
TAB_BUILDERS: dict[str, Callable[[ControlCenter], Widget]] = {
    "home": lambda cc: HomeTab(cc.bridge, cc.flows),
    "data": lambda cc: DataTab(cc.bridge, cc.flows),
    "updates": lambda cc: UpdatesTab(cc.bridge, cc.flows),
    "claude": lambda cc: ClaudeTab(cc.bridge, cc.flows),
    "containers": lambda cc: ContainersTab(cc.bridge, cc.flows),
    "paths": lambda cc: PathsTab(cc.bridge, cc.flows),
    "releases": lambda cc: ReleasesTab(cc.bridge, cc.flows),
    "errors": lambda cc: ErrorsTab(cc.bridge, cc.flows),
    "pending": lambda cc: PendingTab(cc.bridge, cc.flows),
}

HOME_ONLY = ("update_now", "health_check")
# The hints the key bar leaves out first when the window has no room for all of them.
HINTS_FIRST_OUT = ("pick_theme", "copy_for_claude")


class ControlCenter(Screen):
    """The tabs, the title and the key bar.

    Attributes:
        bridge: The engine bridge (or the demo's double).
        flows: The flow runner (or the demo's double).
    """

    BINDINGS = [
        Binding("u", "update_now", "Update now"),
        Binding("c", "health_check", "Health check"),
        Binding("b", "copy_for_claude", "Copy for Claude"),
        Binding("r", "refresh_all", "Refresh"),
        Binding("p", "show_tab('pending')", "Pending"),
        *(
            Binding(str(n), f"show_tab('{entry.id}')", entry.label, show=False)
            for n, entry in enumerate(NAV, start=1)
        ),
    ]

    def __init__(self, bridge, flows) -> None:
        """Keep the bridge and the flow runner for the tabs.

        Args:
            bridge: The `installer.tui.bridge.Bridge` (or a demo double).
            flows: The `installer.tui.flows.FlowRunner` (or a demo double).
        """
        super().__init__()
        self.bridge = bridge
        self.flows = flows
        self._tabs: list[Widget] = []

    def compose(self) -> ComposeResult:
        """The title, one pane per nav entry, and the key bar."""
        yield Static("embeddington", id="control-title", classes="header", markup=False)
        self._tabs = []
        with TabbedContent(initial="tab-home", id="tabs"):
            for entry in NAV:
                with TabPane(entry.label, id=f"tab-{entry.id}"):
                    build = TAB_BUILDERS.get(entry.id)
                    tab = build(self) if build is not None else TabPlaceholder(entry.label)
                    self._tabs.append(tab)
                    yield tab
        yield KeyBar(first_out=HINTS_FIRST_OUT)

    def on_mount(self) -> None:
        """Read every tab's data once the tabs are up."""
        self.call_after_refresh(self.action_refresh_all)

    # ---- tabs ---------------------------------------------------------------------

    def _tab_widgets(self) -> list[Widget]:
        """The widget at the top of each pane, in tab order, once it is in the DOM.

        Kept from ``compose`` rather than queried: the footer asks ``check_action`` about
        every binding each time it redraws, and that lands here. A ``query`` per pane walked
        the whole screen each time, which kept the app busy after every key press.
        """
        return [tab for tab in self._tabs if tab.parent is not None]

    @property
    def home(self) -> HomeTab | None:
        """The Home tab's widget, if it is built and mounted."""
        for widget in self._tab_widgets():
            if isinstance(widget, HomeTab):
                return widget
        return None

    @property
    def updates(self) -> UpdatesTab | None:
        """The Updates tab's widget, if it is built and mounted."""
        for widget in self._tab_widgets():
            if isinstance(widget, UpdatesTab):
                return widget
        return None

    def action_show_tab(self, nav_id: str) -> None:
        """Open a tab by its nav id; the open one stays as it is, its selection too.

        Args:
            nav_id: One of the ids in `NAV`.
        """
        tabs, pane = self.query_one(TabbedContent), f"tab-{nav_id}"
        if tabs.active == pane:
            return
        # A selected widget in the tab that closes hands the selection to its neighbour there,
        # and that opens the old tab again.
        self.set_focus(self.query_one(Tabs), scroll_visible=False)
        tabs.active = pane

    def _home_is_open(self) -> bool:
        return self.query_one(TabbedContent).active == "tab-home" and self.home is not None

    def _errors_is_open(self) -> bool:
        return self.query_one(TabbedContent).active == "tab-errors" and bool(self.query(ErrorsTab))

    def _updates_is_open(self) -> bool:
        return self.query_one(TabbedContent).active == "tab-updates" and self.updates is not None

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Home's keys work only on Home (``u`` also on Updates, ``b`` also on Errors), and
        ``u`` and ``c`` only while no child runs."""
        if action in ("update_now", "health_check", "copy_for_claude"):
            opened = self._home_is_open() or (action == "update_now" and self._updates_is_open())
            opened = opened or (action == "copy_for_claude" and self._errors_is_open())
            if not opened:
                return False
            # ``b`` stays allowed while another flow runs, on purpose: the bundle is read-only
            # and most useful exactly when a run is stuck. Only u and c wait for the run.
            if action != "copy_for_claude" and self.flow_running:
                return False
        return True

    def on_tabbed_content_tab_activated(self, event) -> None:
        """The key bar follows the open tab."""
        self.refresh_bindings()

    # ---- Home's actions -----------------------------------------------------------

    def action_update_now(self) -> None:
        """Run the update child, from Home or from the Updates tab."""
        if self._home_is_open():
            self.home.start_flow("update")
        elif self._updates_is_open():
            self.updates.start_flow("update")

    def action_health_check(self) -> None:
        """Run the health check child on Home."""
        if self._home_is_open():
            self.home.start_flow("check")

    def action_copy_for_claude(self) -> None:
        """Write the debug bundle and copy it, from Home or from the Errors tab."""
        if self._home_is_open():
            self.home.copy_for_claude()
        elif self._errors_is_open():
            self.query_one(ErrorsTab).copy_for_claude()

    # ---- reading ------------------------------------------------------------------

    def action_refresh_all(self) -> None:
        """Ask every tab to read its data again, except the news: that is looked up when asked.

        What was found before is dropped, because an update may have run since, or the edits
        that stopped one may be out of the way.
        """
        self.bridge.new_round()
        if self.updates is not None:
            self.updates.drop_news()
        for widget in self._tab_widgets():
            refresh = getattr(widget, "refresh_data", None)
            if callable(refresh):
                refresh()

    def on_flow_started(self, message: FlowStarted) -> None:
        """An update started, on any tab: what was new before it is news no more."""
        message.stop()
        if message.verb == "update" and self.updates is not None:
            self.updates.drop_news()
        if message.verb not in ONLY_LOOKS and self.home is not None:
            self.home.forget_run()

    def on_flow_finished(self, message: FlowFinished) -> None:
        """A child flow ended: every tab reads again."""
        message.stop()
        self.action_refresh_all()
        self.refresh_bindings()

    def on_counts_changed(self, message: CountsChanged) -> None:
        """Put the counts on the Errors and Pending tab labels."""
        message.stop()
        for nav_id, label, count in (
            ("errors", "Errors", message.errors),
            ("pending", "Pending", message.pending),
        ):
            if count is None:
                continue
            tab = self.query_one(TabbedContent).get_tab(f"tab-{nav_id}")
            tab.label = f"{label} ({count})" if count > 0 else label

    # ---- quitting while a child runs ----------------------------------------------

    @property
    def flow_running(self) -> bool:
        """True while a tab's child flow runs: the app's quit asks before stopping it."""
        return any(getattr(w, "flow_running", False) for w in self._tab_widgets())

    def other_flow_running(self, tab: Widget) -> bool:
        """True while a tab other than ``tab`` runs a child flow (one run at a time).

        Args:
            tab: The tab asking.

        Returns:
            Whether another tab's flow is running.
        """
        return any(getattr(w, "flow_running", False) for w in self._tab_widgets() if w is not tab)

    def ask_to_stop(self) -> None:
        """Ask the tab whose child runs whether to stop it."""
        for widget in self._tab_widgets():
            if getattr(widget, "flow_running", False):
                widget.ask_to_stop()
                return
