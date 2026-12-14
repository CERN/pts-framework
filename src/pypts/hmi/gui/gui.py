# SPDX-FileCopyrightText: 2025 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
The PySide6 frontend: the operator screen.

Layout:

  QMenuBar  File / Edit / View / About
  QToolBar  Open | Close | Recipe | Start | Pause | Stop | Report | Folder  ··· run metadata
            (each icon with a small label under it; no sequence chooser)
  recipe_label
  ┌────────────────────────┬──────────────────────────────┐
  │ [ Run | Summary ] (52%)│ run_progress (full width)    │
  │  Run: run_stack        │ CenterContent (48%)          │
  │   idle logo, then      │  InteractionPanel            │
  │   StepTable            │  ── draggable boundary ──    │
  │  Summary: SummaryPanel │  LogPanel (pin: fold away)   │
  └────────────────────────┴──────────────────────────────┘
  QStatusBar  status label

HmiClient owns the protocol; GUI is the assembler (gui.md §6).
"""

import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from uuid import UUID

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, QUrl
from PySide6.QtGui import (
    QCloseEvent,
    QDesktopServices,
    QIcon,
    QKeySequence,
    QMouseEvent,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from pypts._version import __version__
from pypts.config_handler import BootstrapOutcome, ConfigError, ConfigHandler, file_locations
from pypts.config_handler.configuration_schema import SCHEMA, TRUE_VALUES
from pypts.hmi.gui.center_view import CenterContent
from pypts.hmi.gui.gui_theme import detect_system_dark_mode, install_system_theme_sync
from pypts.hmi.gui.log_follower import LogFollower
from pypts.hmi.gui.palette import get_palette
from pypts.hmi.gui.resources import load_cern_logo_pixmap
from pypts.hmi.gui.run_progress import RunProgress
from pypts.hmi.gui.run_record import RunRecord
from pypts.hmi.gui.run_state import RunState
from pypts.hmi.gui.settings_dialog import SettingsDialog, setting_text
from pypts.hmi.gui.single_instance import InstanceServer
from pypts.hmi.gui.step_table import StepTableContent
from pypts.hmi.gui.step_yaml_popup import StepYamlPopup
from pypts.hmi.gui.styles import get_stylesheet
from pypts.hmi.gui.summary_panel import SummaryPanel
from pypts.hmi.gui.top_bar import TopBarContent
from pypts.hmi.gui.view_tabs import TAB_RUN, TAB_SUMMARY, ViewTabBar
from pypts.hmi.hmi_client import HmiClient
from pypts.logger.log import (
    DEFAULT_LOG_LEVEL,
    get_log_path,
    init_logging,
    log,
    log_run_log_header,
    switch_log_file,
)
from pypts.messages import QueueWrapper
from pypts.messages.common_messages import (
    ErrorSeverity,
    ModuleError,
    ResultType,
    StepOutcome,
)
from pypts.messages.core_hmi_communication import (
    ConfigParameterResult,
    CoreToHmi,
    DefaultConfigRestored,
    HmiToCore,
    ReportReady,
)
from pypts.messages.run_events import (
    PassFinished,
    PassStarted,
    RecipeLoaded,
    RunPaused,
    RunStarted,
    StepStarted,
    UserPathRequest,
    UserPromptRequest,
    UserTextRequest,
)
from pypts.recipe import step_source
from pypts.utilities.common import RESTART_EXIT_CODE, ignore_keyboard_interrupt
from pypts.utilities.error_handling import (
    catch_and_report_errors,
    report_error,
    report_problem,
)
from pypts.utilities.local_storage import next_log_file_path
from pypts.utilities.recent_recipes import RecentRecipes

POLL_INTERVAL_MS = 50

#: How often the LOG OUTPUT panel picks up what the Logger has written since.
#: Slower than the message poll on purpose: this one touches a file, and the
#: operator reads the panel rather than watching it.
LOG_POLL_INTERVAL_MS = 200

#: Where the About menu sends the operator. The project moved off CERN GitLab;
#: `pyproject.toml`'s `[project.urls]` still names the old repository.
_REPOSITORY_URL = "https://github.com/CERN/pts-framework"
_DOCUMENTATION_URL = "https://cern.github.io/pts-framework/"

#: What Edit > Recipe Editor starts, spelled as `-m` takes it. A string rather than
#: an import: the operator screen must not import the helper applications.
RECIPE_CREATOR_MODULE = "pypts.helper_applications.recipe_creator"
#: Edit > Recipe Editor v2: the editor laid out like this window, to compare with the Creator.
RECIPE_EDITOR_V2_MODULE = "pypts.helper_applications.recipe_editor"
#: What View > HAL Monitor starts: pyhal's monitor window, on the HAL's default port - the
#: port CORE's HAL link uses. A string too: the GUI imports nothing of pyhal.
HAL_MONITOR_MODULE = "pyhal.monitor"

#: Added to the window title while engineering mode is on, so the taskbar
#: shows it too.
ENGINEERING_TITLE_SUFFIX = "  [ENGINEERING MODE]"


def open_external_url(url: str) -> None:
    """
    Hand a URL to the operator's browser, and never take the window with it.

    `openUrl` returns False rather than raising when there is no browser to
    hand it to - a bench machine with no default set, or none installed at all.
    That is worth a line in the log and nothing more: the About menu is not
    part of running a recipe.
    """
    if not QDesktopServices.openUrl(QUrl(url)):
        log.warning("This machine has no application set up to open %s.", url)


def window_settings() -> tuple[str, str, int, int]:
    """
    The [gui] settings the window opens with: theme, window mode, width, height.

    Read once, when the window opens - a change made in Edit -> Settings
    applies from the next start (the theme and the window are previewed
    straight away). A GUI with no configuration to ask (one built by a test, or
    a frontend started by hand) opens with the template's defaults, which is
    what a fresh installation would have written.
    """
    try:
        config = ConfigHandler()
        return (
            config.get_parameter("gui.theme"),
            config.get_parameter("gui.window_mode"),
            config.get_parameter("gui.window_width"),
            config.get_parameter("gui.window_height"),
        )
    except ConfigError as error:
        log.debug("No configuration to take the window settings from (%s).", error)
        fields = SCHEMA["gui"]
        return (
            fields["theme"].default,
            fields["window_mode"].default,
            int(fields["window_width"].default),
            int(fields["window_height"].default),
        )


#: The `[gui]` key that saves each LOG OUTPUT filter group (center_view.py).
LOG_FILTER_KEYS = {
    "DEBUG": "gui.log_show_debug",
    "INFO": "gui.log_show_info",
    "WARNING": "gui.log_show_warning",
    "ERROR": "gui.log_show_error",
}


def log_filter_settings() -> dict[str, bool]:
    """
    Which levels the LOG OUTPUT panel shows: filter group -> shown.

    Read once, at startup, like `window_settings()`; the buttons save each
    change through CORE. With no configuration to ask, the schema's defaults:
    every group shown except DEBUG.
    """
    try:
        config = ConfigHandler()
        shown = {}
        for group, key in LOG_FILTER_KEYS.items():
            shown[group] = bool(config.get_parameter(key))
        return shown
    except ConfigError as error:
        log.debug("No configuration to take the log filter from (%s).", error)
        shown = {}
        for group, key in LOG_FILTER_KEYS.items():
            field = SCHEMA["gui"][key.rpartition(".")[2]]
            shown[group] = field.default == "true"
        return shown


#: The buttons right of the Run | Summary tabs.
FOLD_ALL_TEXT = "Fold all"
UNFOLD_ALL_TEXT = "Unfold all"


def set_application_icon(app: QApplication) -> None:
    """
    The CERN logo as the icon of every window the GUI opens.

    On Windows the taskbar groups a window under its process's application ID, which for
    a Python program is python.exe's - and shows python.exe's icon - unless the process
    names one of its own. Naming it is what makes the taskbar show the logo too.
    """
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("CERN.pypts")
    pixmap = load_cern_logo_pixmap()
    if pixmap is not None:
        app.setWindowIcon(QIcon(pixmap))


def _nothing_to_disconnect() -> None:
    """Stands in for the OS theme sync's disconnect when the theme is fixed."""


def run_summary(recipe_name: str, result: ResultType) -> str:
    """
    What the label above the step table says once a run is over: "Done - demo",
    or "Stopped - demo" when the operator stopped it. The verdict and the counts
    are in the picture area (InteractionPanel.set_run_result()).
    """
    if result == ResultType.STOP:
        return f"Stopped - {recipe_name}"
    return f"Done - {recipe_name}"


def gui_main(
    to_core: QueueWrapper[HmiToCore],
    from_core: QueueWrapper[CoreToHmi],
    log_queue,
    log_level: int = DEFAULT_LOG_LEVEL,
    log_file_path: str | None = None,
    recipe_path: str | None = None,
    start: bool = False,
    sequence_name: str | None = None,
) -> None:
    """
    Entry point for the GUI process.

    Args:
        log_file_path: this run's log, handed on from the launcher. The GUI tails
            it into the LOG OUTPUT panel; without it the panel stays empty and
            the rest of the window is unaffected.
        recipe_path: a recipe to open as soon as the window is up, through the
            same funnel the Open button uses. pypts.api.open_gui() passes it.
        start: start a sequence of that recipe once CORE has loaded it.
        sequence_name: which sequence; None means the recipe's main sequence.
    """
    # Qt's event loop is C code, so a Python signal handler only runs once it
    # returns - Ctrl+C already did nothing visible to a running window. Stating
    # it makes that deliberate rather than incidental, and keeps all three
    # children under the one rule: the launcher owns shutdown, and asks for it
    # with StopHmi.
    ignore_keyboard_interrupt()

    init_logging(log_queue, log_level, log_file_path)
    app = QApplication(sys.argv)
    set_application_icon(app)
    gui = GUI(to_core, from_core)
    gui.show()
    # A second `pypts` brings this window forward instead of opening another.
    instance_server = InstanceServer()
    instance_server.show_requested.connect(gui.bring_to_front)
    instance_server.listen()
    if recipe_path is not None:
        if start:
            gui.open_recipe_and_start(recipe_path, sequence_name)
        else:
            gui.open_recipe(recipe_path)
    app.exec()
    instance_server.close()
    # The GUI's own exit code rather than the event loop's: restart() sets it,
    # and the launcher reads it (RESTART_EXIT_CODE). on_stop() leaves the loop
    # with a plain quit() on purpose - QApplication.exit(code) called while no
    # loop is running leaves every later event loop in the process stopped
    # before it starts, which is what it did to the test suite.
    sys.exit(gui.exit_code)


class OutsideClickWatcher(QObject):
    """
    Ends a look back at a step (gui.md §19) when the operator clicks anywhere
    outside the step table.

    An application-wide event filter, installed only while a step is being
    looked at - watch() after a click, and it takes itself off again once the
    look-back is over - so the rest of the time no event pays for it. Inside
    means the step table or its YAML panel, which is a window of its own.
    """

    def __init__(self, step_table: QWidget, popup: QWidget, center: CenterContent) -> None:
        super().__init__(step_table)
        self._step_table = step_table
        self._popup = popup
        self._center = center
        self._installed = False

    def watch(self) -> None:
        """After a step row click: start watching if it began a look-back."""
        if not self._center.is_reviewing() or self._installed:
            return
        application = QApplication.instance()
        if application is None:
            return
        application.installEventFilter(self)
        self._installed = True

    def _stop(self) -> None:
        application = QApplication.instance()
        if application is not None:
            application.removeEventFilter(self)
        self._installed = False

    def is_watching(self) -> bool:
        return self._installed

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt virtual
        if not self._center.is_reviewing():
            # Ended some other way - the next step, a question, a new run.
            self._stop()
            return False
        if event.type() != QEvent.Type.MouseButtonPress:
            return False
        if not isinstance(event, QMouseEvent):
            return False
        # Where the press landed, not `watched`: an ignored press travels on to
        # the parents, and the table's parent is already outside it.
        target = QApplication.widgetAt(event.globalPosition().toPoint())
        if target is None or self._is_inside(target):
            return False
        log.debug("A click outside the step table ends looking back at a step.")
        self._stop()
        self._center.close_review()
        return False

    def _is_inside(self, widget: QWidget) -> bool:
        for area in (self._step_table, self._popup):
            if widget is area or area.isAncestorOf(widget):
                return True
        return False


class PtsMainWindow(QMainWindow):
    """
    The application main window.

    Builds the menu bar, native toolbar, body splitter
    (Run | Summary tabs 52% / right interaction 48%), and status bar.
    Content widgets are injected; the window owns layout, not logic.
    [X] is intercepted: it issues a shutdown request and only really closes
    when CORE sends StopHmi.
    """

    def __init__(
        self,
        on_close_request,
        top_bar: TopBarContent,
        step_table: StepTableContent,
        summary_panel: SummaryPanel,
        center: CenterContent,
        window_size: tuple[int, int] = (1280, 720),
    ) -> None:
        super().__init__()
        self._on_close_request = on_close_request
        self.allow_close = False

        self.step_table = step_table
        self.summary_panel = summary_panel
        self.top_bar = top_bar

        self.setWindowTitle("pyPTS")
        # The minimum wins over a smaller configured size: below it the four
        # panels stop fitting. The configuration dialog says so beside the field.
        self.setMinimumSize(1000, 700)
        self.resize(window_size[0], window_size[1])

        # Native toolbar
        self.addToolBar(top_bar)

        # Menu bar
        self._build_menu()

        # ── Central widget ────────────────────────────────────────────────────
        central = QWidget()
        central_layout = QVBoxLayout(central)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.setSpacing(0)

        # Body: recipe label + horizontal splitter
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(12, 10, 12, 10)
        body_layout.setSpacing(8)

        self.recipe_label = QLabel("No recipe loaded")
        self.recipe_label.setObjectName("recipeLabel")
        body_layout.addWidget(self.recipe_label)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)

        # Left pane: the Run | Summary tabs over the page each one shows.
        # Run is the idle placeholder until a sequence is shown, then the table.
        self.run_stack = QStackedWidget()
        self.run_stack.addWidget(self._build_idle_placeholder())
        self.run_stack.addWidget(step_table)

        self.left_stack = QStackedWidget()
        self.left_stack.addWidget(self.run_stack)      # TAB_RUN
        self.left_stack.addWidget(summary_panel)       # TAB_SUMMARY

        self.view_tabs = ViewTabBar()
        self.view_tabs.currentChanged.connect(self.left_stack.setCurrentIndex)

        left_pane = QWidget()
        left_layout = QVBoxLayout(left_pane)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(6)
        # Right of the tabs, at the pane's right edge: fold or unfold every
        # group of the step table at once. Greyed while no row folds
        # (refresh_fold_buttons()).
        self.fold_all_button = QPushButton(FOLD_ALL_TEXT)
        self.fold_all_button.setObjectName("foldButton")
        self.fold_all_button.setToolTip("Fold every group of the step table.")
        self.fold_all_button.clicked.connect(lambda _checked=False: step_table.collapse_all())
        self.unfold_all_button = QPushButton(UNFOLD_ALL_TEXT)
        self.unfold_all_button.setObjectName("foldButton")
        self.unfold_all_button.setToolTip("Unfold every group of the step table.")
        self.unfold_all_button.clicked.connect(lambda _checked=False: step_table.expand_all())
        tab_row = QHBoxLayout()
        tab_row.setContentsMargins(0, 0, 0, 0)
        tab_row.setSpacing(6)
        tab_row.addWidget(self.view_tabs)
        tab_row.addStretch(1)
        tab_row.addWidget(self.fold_all_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        tab_row.addWidget(self.unfold_all_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.refresh_fold_buttons()
        left_layout.addLayout(tab_row)
        left_layout.addWidget(self.left_stack, stretch=1)

        # Right pane: the run progress bar across its whole width, level with
        # the tabs on the left, over the center content.
        self.run_progress = RunProgress()
        right_pane = QWidget()
        right_layout = QVBoxLayout(right_pane)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(6)
        right_layout.addWidget(self.run_progress)
        right_layout.addWidget(center, stretch=1)

        splitter.addWidget(left_pane)
        splitter.addWidget(right_pane)
        splitter.setStretchFactor(0, 52)
        splitter.setStretchFactor(1, 48)

        body_layout.addWidget(splitter, stretch=1)
        central_layout.addWidget(body, stretch=1)
        self.setCentralWidget(central)

    def refresh_fold_buttons(self) -> None:
        """Fold all / Unfold all are usable exactly while some row of the table folds."""
        available = self.step_table.has_groups()
        self.fold_all_button.setEnabled(available)
        self.unfold_all_button.setEnabled(available)

    # --- Menu ------------------------------------------------------------------

    def _build_menu(self) -> None:
        menu_bar = self.menuBar()

        file_menu = menu_bar.addMenu("File")
        file_menu.setToolTipsVisible(True)  # or Open Config's path is invisible
        self.open_recipe_action = file_menu.addAction("Open Recipe")
        self.open_recipe_action.triggered.connect(self.top_bar.choose_recipe_file)

        # Filled by the assembler on aboutToShow - the window owns the widget,
        # the GUI owns the list. setToolTipsVisible, or the full paths the
        # entries carry would never be shown.
        self.recent_menu = file_menu.addMenu("Open Recent")
        self.recent_menu.setToolTipsVisible(True)

        # The toolbar's X, in words. Follows that button's enabled state.
        self.unload_recipe_action = file_menu.addAction("Unload Recipe")
        self.unload_recipe_action.setToolTip(
            "Close the loaded recipe and clear the window. "
            "The run log carries on in a new file."
        )
        self.unload_recipe_action.setEnabled(False)

        file_menu.addSeparator()
        self.open_config_action = file_menu.addAction("Open Config")
        self.open_config_action.setToolTip(str(file_locations.config_file_path()))
        # Beside Open Config: every process reads config.ini and bench.ini once,
        # at start, so a hand edit (a device section in bench.ini, say) applies
        # after a restart.
        self.restart_action = file_menu.addAction("Restart")
        self.restart_action.setToolTip(
            "Close pypts and start it again, so edits to config.ini take effect. "
            "Not during a run."
        )

        file_menu.addSeparator()
        exit_action = file_menu.addAction("Exit")
        exit_action.triggered.connect(self._on_close_request)

        edit_menu = menu_bar.addMenu("Edit")
        edit_menu.setToolTipsVisible(True)  # or the disabled reason is invisible
        self.edit_recipe_action = edit_menu.addAction("Recipe Editor")
        self.edit_recipe_action.setToolTip(
            "Open the Recipe Creator - on the loaded recipe, when there is one."
        )
        self.edit_recipe_v2_action = edit_menu.addAction("Recipe Editor v2")
        self.edit_recipe_v2_action.setToolTip(
            "Open the Recipe Editor v2 - laid out like this window, with the steps as "
            "they will be shown here - on the loaded recipe, when there is one."
        )
        self.engineering_action = edit_menu.addAction("Engineering Mode")
        self.engineering_action.setCheckable(True)
        self.engineering_action.setToolTip(
            "Pick steps in the table and press Space to run only those, or untick steps "
            "to leave them out of a Start. Every pass adds to one run, closed by End run. "
            "Not during a run."
        )
        edit_menu.addSeparator()
        self.settings_action = edit_menu.addAction("Settings")
        self.settings_action.setToolTip(
            "Theme, window, folders, logging, where data is stored, and the defaults."
        )

        # No dark mode toggle here: the theme is chosen, and previewed, in Settings.
        view_menu = menu_bar.addMenu("View")
        # A shortcut into Settings, opened on its Appearance page.
        self.appearance_action = view_menu.addAction("Appearance")
        # For the session only; Edit > Settings saves a window mode. Full screen
        # here means maximised (see _use_window), so the menu bar and the
        # window's own title bar both stay on screen and this stays reachable.
        self.full_screen_action = view_menu.addAction("Full Screen")
        self.full_screen_action.setCheckable(True)
        self.full_screen_action.setShortcut(QKeySequence("F11"))
        view_menu.setToolTipsVisible(True)
        self.hal_monitor_action = view_menu.addAction("HAL Monitor")
        self.hal_monitor_action.setToolTip(
            "The HAL server's window: the bench's devices, their panels and the HAL log."
        )

        about_menu = menu_bar.addMenu("About")
        about_menu.setToolTipsVisible(True)
        self.repository_action = about_menu.addAction("GitHub")
        self.repository_action.setToolTip(_REPOSITORY_URL)
        self.repository_action.triggered.connect(
            lambda: open_external_url(_REPOSITORY_URL)
        )
        self.documentation_action = about_menu.addAction("Wiki")
        self.documentation_action.setToolTip(_DOCUMENTATION_URL)
        self.documentation_action.triggered.connect(
            lambda: open_external_url(_DOCUMENTATION_URL)
        )

    # --- Idle placeholder ------------------------------------------------------

    def _build_idle_placeholder(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addStretch()

        self.idle_logo_label = QLabel()
        self.idle_logo_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.paint_idle_logo(dark=False)
        layout.addWidget(self.idle_logo_label, alignment=Qt.AlignmentFlag.AlignCenter)

        hint = QLabel("Open a YAML recipe to begin")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hint.setObjectName("idleHint")
        layout.addWidget(hint, alignment=Qt.AlignmentFlag.AlignCenter)

        layout.addStretch()
        return page

    def show_tab(self, index: int) -> None:
        """Open TAB_RUN or TAB_SUMMARY, as a click on it would."""
        self.view_tabs.setCurrentIndex(index)

    def paint_idle_logo(self, dark: bool) -> None:
        """
        Draw the idle placeholder's CERN logo for the given theme.

        Artwork, not a stylesheet colour: the dark theme tints it, because the
        file is a navy line drawing and navy on charcoal is a smudge.
        """
        pixmap = load_cern_logo_pixmap(get_palette(dark).logo_tint)
        if pixmap is None or pixmap.isNull():
            return
        self.idle_logo_label.setPixmap(
            pixmap.scaled(
                180, 120,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )

    # --- Close intercept -------------------------------------------------------

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt virtual
        if self.allow_close:
            super().closeEvent(event)
            return
        event.ignore()
        self._on_close_request()


class GUI(HmiClient):
    """
    The assembler: main window + four content widgets + hook wiring.

    Overrides only presentation hooks - the protocol itself (routing, stop,
    shutdown, the answer_* methods) stays inherited.
    """

    def __init__(
        self, to_core: QueueWrapper[HmiToCore], from_core: QueueWrapper[CoreToHmi]
    ) -> None:
        super().__init__(to_core, from_core)
        log.debug("GUI module starting.")

        self.current_recipe: RecipeLoaded | None = None
        self._run_outcomes: list[StepOutcome] = []

        #: Where the run is. The only copy of the state: _set_run_state() is
        #: the one writer and renders everything derived from it - the top bar
        #: just shows it, and the engine's RunPaused/RunResumed correct it if
        #: a click and an event cross.
        self._run_state = RunState.IDLE
        #: The running recipe's name, for the "Running ..." label a Resume puts back.
        self._running_recipe_name = ""
        #: Whether an engineering run is open: from its RunStarted to its
        #: RunFinished, passes and the time between them included.
        self._engineering_run_open = False
        #: The open run's folder (RunStarted.run_dir), for each pass's view.
        self._run_dir = ""
        #: An open or an unload asked for while an engineering run was open:
        #: the run is ended first, and this is done on its RunFinished.
        self._after_run_end: Callable[[], None] | None = None

        # Build content widgets
        self.recent_recipes = RecentRecipes()
        self._requested_recipe_path: str | None = None
        #: The file of the recipe CORE last confirmed loading - what Edit > Edit
        #: Recipe opens. None until a recipe has loaded.
        self._loaded_recipe_path: str | None = None
        #: Tools started from here (the recipe editors, the HAL monitor). Held only so a
        #: handle is not collected while its window is open; never waited on, never stopped.
        self._tool_processes: list[subprocess.Popen] = []

        #: Set by open_recipe_and_start(): start a sequence the moment the recipe
        #: it asked for has loaded. `_sequence_to_start` None means the main one.
        self._start_when_loaded = False
        self._sequence_to_start: str | None = None
        #: The sequence the step table shows, which Start and the Space retest
        #: run: the recipe's main one, or the one open_recipe_and_start() named.
        #: There is no sequence chooser. "" with no recipe.
        self._shown_sequence_name = ""

        #: Sequence name -> one rendered YAML fragment per step table row, read
        #: back off disk once per load for the step table's hover panel.
        self._recipe_yaml: dict[str, tuple[step_source.StepSource, ...]] = {}
        #: The loaded recipe file as written, for the toolbar's preview. Read
        #: back off disk once per load, like the step sources.
        self._recipe_text = ""

        self.top_bar = TopBarContent(
            on_open=self.open_recipe,
            on_start=self._start_or_resume,
            on_stop=self.stop_sequence,
            on_pause=self._pause,
            on_open_report=self.open_report,
            on_open_report_folder=self.open_report_folder,
            on_preview=self.show_recipe_preview,
            on_unload=self.unload_recipe,
            on_end_run=self.end_run,
        )
        self.step_table = StepTableContent()
        _summary = SummaryPanel()
        self.center = CenterContent()
        self.center.set_log_filter(log_filter_settings())
        self.center.log_filter_changed.connect(self._save_log_filter)

        theme, window_mode, width, height = window_settings()
        #: The window as it is meant to be shown: (mode, width, height). What
        #: show() uses, and what View > Full Screen returns to.
        self._window_state = (window_mode, width, height)
        self.window = PtsMainWindow(
            self.request_shutdown,
            self.top_bar,
            self.step_table,
            _summary,
            self.center,
            window_size=(width, height),
        )

        #: The toolbar's recipe preview: a Qt.Popup, so a click anywhere outside
        #: it - or Esc - closes it without any code here. Taller than the step
        #: table's panel, because it holds the whole file.
        self.recipe_preview = StepYamlPopup(
            self.window, window_type=Qt.WindowType.Popup, max_screen_fraction=0.8
        )

        #: The Settings dialog while it is open, so CORE's answers can be handed
        #: to it. None the rest of the time.
        self.settings_dialog: SettingsDialog | None = None

        # Status bar
        self.status_label = QLabel("Status: Idle")
        self.status_label.setObjectName("statusLabel")
        self.window.statusBar().addWidget(self.status_label, 1)

        # The version, barely there: for a screenshot or a support ticket, not
        # for reading during a run.
        self.version_label = QLabel(f"pypts {__version__}")
        self.version_label.setObjectName("versionLabel")
        faint = QGraphicsOpacityEffect(self.version_label)
        faint.setOpacity(0.5)
        self.version_label.setGraphicsEffect(faint)
        self.window.statusBar().addPermanentWidget(self.version_label)

        # Says, for as long as it is true, that a run may leave steps out.
        self.engineering_label = QLabel("ENGINEERING MODE")
        self.engineering_label.setObjectName("engineeringLabel")
        self.engineering_label.setVisible(False)
        self.window.statusBar().addPermanentWidget(self.engineering_label)

        # Space runs the steps picked in the table. Only while the table (or a
        # cell in it) has the focus, so a Space typed into the interaction
        # panel's text field stays a space.
        self.retest_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Space), self.step_table)
        self.retest_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.retest_shortcut.activated.connect(self.run_selected_steps)

        # The step table's right-click menu asks; the window, which knows the
        # recipe's path, opens.
        self.step_table.open_recipe_requested.connect(self.open_recipe_in_editor)
        self.step_table.open_python_file_requested.connect(self.open_python_file)
        self.step_table.step_clicked.connect(self.center.review_step)
        self.outside_click_watcher = OutsideClickWatcher(
            self.step_table, self.step_table.yaml_popup, self.center
        )
        # After review_step(), so watch() sees whether a look-back began.
        self.step_table.step_clicked.connect(
            lambda _step_id: self.outside_click_watcher.watch()
        )

        #: The last run's HTML report, once ReportReady names it.
        self.report_path: str | None = None
        #: The folder holding it - what the Folder button opens; None with it.
        self.report_dir: str | None = None

        #: The run the Summary tab sums up - the last one, until an unload.
        self.run_record: RunRecord | None = None
        #: The sequence this window last asked CORE to run: RunStarted does not name it.
        self._started_sequence_name = ""
        self.window.summary_panel.failure_clicked.connect(self.show_failure)
        self.window.summary_panel.open_requested.connect(self.open_run_file)

        #: What the GUI process exits with. RESTART_EXIT_CODE asks the launcher to
        #: start pypts again once everything has stopped - see restart().
        self.exit_code = 0

        # Theme, from [gui] theme; changed and previewed in Edit > Settings.
        self._dark = False
        self._theme_disconnect = _nothing_to_disconnect
        self._use_theme(theme)
        self.window.full_screen_action.triggered.connect(self._toggle_full_screen)
        # Lambdas, because triggered() passes a `checked` flag that must not
        # arrive as the page to open.
        self.window.settings_action.triggered.connect(
            lambda _checked=False: self._open_settings()
        )
        self.window.appearance_action.triggered.connect(
            lambda _checked=False: self._open_settings("Appearance")
        )
        self.window.edit_recipe_action.triggered.connect(self.open_recipe_creator)
        self.window.edit_recipe_v2_action.triggered.connect(self.open_recipe_editor_v2)
        self.window.hal_monitor_action.triggered.connect(self.open_hal_monitor)
        self.window.engineering_action.toggled.connect(self.set_engineering_mode)
        self.window.unload_recipe_action.triggered.connect(
            lambda _checked=False: self.unload_recipe()
        )
        self.window.open_config_action.triggered.connect(self.open_config_file)
        self.window.restart_action.triggered.connect(
            lambda _checked=False: self.restart("pypts is restarting at the operator's request.")
        )

        # Rebuilt every time it opens rather than kept in step with the store,
        # so it can never show a stale list.
        self.window.recent_menu.aboutToShow.connect(self._rebuild_recent_menu)

        # The LOG OUTPUT panel, on its own slower timer. The follower owns the
        # files, the flags and the waits; the GUI appends what poll() returns.
        self.log_follower = LogFollower(
            # Looked up per call through this module, not bound once: an
            # unload switches the path the Logger writes to.
            get_session_log_path=lambda: get_log_path(),
            report_open_failure=self._report_log_open_failure,
        )
        self.log_timer = QTimer()
        self.log_timer.timeout.connect(self.poll_log)
        self.start_log_tail()

        log.debug("GUI module started.")
        log.debug("GUI entered its main event loop.")
        self.timer = QTimer()
        self.timer.timeout.connect(self.poll_core)
        self.timer.timeout.connect(self.do_periodic_tasks)
        self.timer.start(POLL_INTERVAL_MS)

    def show(self) -> None:
        """Show the window in the mode [gui] window_mode names."""
        self._use_window(*self._window_state)

    def bring_to_front(self) -> None:
        """
        A second start of PyPTS asked for this window: un-minimise it, keeping
        it maximised or not as it was, show it if hidden, and raise it.
        """
        log.info("PyPTS is already running: its window was brought to the front.")
        state = self.window.windowState()
        restored = state & ~Qt.WindowState.WindowMinimized
        self.window.setWindowState(restored | Qt.WindowState.WindowActive)
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()

    # --- Log panel --------------------------------------------------------------

    def start_log_tail(self) -> None:
        """
        Point the LOG OUTPUT panel at this run's log and start following it.

        The path comes from the Logger module, which was told it by the launcher.
        A GUI built without one - a test, or a frontend started by hand - simply
        has no log to show, and says so in the panel instead of failing.
        """
        log_path = get_log_path()
        if log_path is None:
            log.debug("No run log path was given, so the log panel stays empty.")
            self.center.log_panel.append_line("No run log to follow.")
            return
        for line in self.log_follower.follow_session_log(log_path):
            self.center.log_panel.append_line(line)
        if self.log_follower.is_active():
            self.log_timer.start(LOG_POLL_INTERVAL_MS)

    def _report_log_open_failure(self, exc: OSError, operation: str) -> None:
        # Recognised and survivable: the run is fine, the panel is not.
        report_error(self, exc, severity=ErrorSeverity.WARNING, operation=operation)

    @catch_and_report_errors()
    def poll_log(self) -> None:
        """
        Append whatever the Logger has written since the last tick.

        Timer housekeeping, so it is decorated to report and continue: a failed
        read must cost the operator the panel, never the window. A read that
        fails once will fail every 200 ms, so the follower is dropped rather than
        left to report the same failure forever.
        """
        try:
            new_lines = self.log_follower.poll()
        except OSError:
            self.stop_log_tail()
            raise

        for line in new_lines:
            self.center.log_panel.append_line(line)
        if not self.log_follower.is_active():
            self.log_timer.stop()

    def follow_run_log(self, run_log_path: str) -> None:
        """
        RunStarted: the run is logged in its own file. Follow it as well.

        The panel is not cleared - the run reads on from the session log. The
        follower opens the file once the Logger has created it.
        """
        super().follow_run_log(run_log_path)
        for line in self.log_follower.follow_run_log(run_log_path):
            # A previous run log never saw its session lines; finish it.
            self.center.log_panel.append_line(line)
        if not self.log_timer.isActive():
            self.log_timer.start(LOG_POLL_INTERVAL_MS)

    def run_log_finished(self) -> None:
        """RunFinished: what follows the run log's last line is in the session log."""
        self.log_follower.run_finished()

    def stop_log_tail(self) -> None:
        """Stop following the logs and release the files. Safe to call twice."""
        self.log_timer.stop()
        self.log_follower.stop()

    def start_new_log_file(self) -> None:
        """
        Carry the run log on in a new file - the operator unloaded the recipe.

        The GUI decides the new path and asks the Logger to switch; it does not
        write the file. The order on the one log queue is what makes the cut
        clean: the "continues in" line is queued before the switch and lands in
        the old file, the startup header and the "continues from" line after it
        and open the new one. The panel empties and follows the new file once
        the Logger has created it.
        """
        old_path = get_log_path()
        if old_path is None:
            log.debug("No run log to switch, so the log panel stays as it is.")
            return
        new_path = next_log_file_path(old_path)
        log.info("Run log continues in %s", Path(new_path).name)
        if not switch_log_file(new_path):
            log.debug("No Logger process to switch, so the run log stays in %s.", old_path)
            return
        log_run_log_header("gui", new_path)
        log.info("Run log continues from %s", Path(old_path).name)

        self.stop_log_tail()
        self.center.log_panel.clear()
        self.log_follower.expect_new_session_log()
        self.log_timer.start(LOG_POLL_INTERVAL_MS)

    # --- Theme ------------------------------------------------------------------

    def _use_theme(self, theme: str) -> None:
        """
        Paint the window in one of the `[gui] theme` values.

        "system" follows the operating system - now, and whenever it changes.
        "light" and "dark" stay put, so the OS switching cannot overrule a
        theme the operator chose; anything else is light, the shipped value.
        Called once at startup, and by the Settings dialog, which previews a
        theme as it is picked and puts the one in force back if it is not saved.
        """
        self._theme_disconnect()
        self._theme_disconnect = _nothing_to_disconnect
        app = QApplication.instance()
        if theme == "dark":
            self._dark = True
        elif theme == "system":
            self._dark = detect_system_dark_mode(app)
            self._theme_disconnect = install_system_theme_sync(
                app, self._on_system_theme_changed
            )
        else:
            self._dark = False
        self._apply_theme(self._dark)

    def _on_system_theme_changed(self, dark: bool) -> None:
        self._dark = dark
        self._apply_theme(dark)

    def _apply_theme(self, dark: bool) -> None:
        app = QApplication.instance()
        if isinstance(app, QApplication):
            app.setStyleSheet(get_stylesheet(dark))
        self.top_bar.set_dark(dark)
        self.center.set_dark(dark)
        self.window.summary_panel.set_dark(dark)
        self.window.view_tabs.set_dark(dark)
        # These two colour themselves per item, which no stylesheet can reach.
        self.step_table.set_dark(dark)
        self.recipe_preview.set_dark(dark)
        self.window.paint_idle_logo(dark)

    # --- Window mode and size ----------------------------------------------------

    def _use_window(self, mode: str, width: int, height: int) -> None:
        """
        Show the window as one of the `[gui] window_mode` values.

        "fullscreen" fills the screen; anything else is a normal window of
        `width` x `height` - the minimum size still wins over a smaller one.
        Called by show() at startup, and by the Settings dialog, which tries a
        window on screen and puts the previous one back unless it is kept.

        Full screen is *maximised*, not a true full screen: `showMaximized()`
        rather than `showFullScreen()`. A true full screen takes the title bar
        and the taskbar with it, and on a bench machine that leaves the
        operator with no way to move, minimise or close the window and nothing
        to switch to - the point of filling the screen is the room, not hiding
        the desktop.
        """
        self._window_state = (mode, width, height)
        if mode == "fullscreen":
            self.window.showMaximized()
        else:
            self.window.showNormal()
            self.window.resize(width, height)
        self.window.full_screen_action.setChecked(mode == "fullscreen")

    def _toggle_full_screen(self, checked: bool) -> None:
        """
        View > Full Screen (F11), for the session only. Leaving full screen goes
        back to the window mode in force - or a normal window, if that mode is
        full screen itself.

        Maximised, not a true full screen - `_use_window()` says why.
        """
        if checked:
            self.window.showMaximized()
            return
        mode, width, height = self._window_state
        if mode == "fullscreen":
            mode = "windowed"
        self._use_window(mode, width, height)

    # --- Pause / Resume ---------------------------------------------------------

    def _pause(self) -> None:
        """
        The Pause button.

        Says so at once, because the hold only begins once the current step has
        finished - and that step may be a question the operator has to answer
        first. From the click on, Pause is greyed and Start resumes.
        """
        log.debug("The operator asked to pause the run.")
        self.pause_sequence()
        self.window.recipe_label.setText("Pausing after the current step...")
        self._set_run_state(RunState.PAUSING)

    def _start_or_resume(self) -> None:
        """
        The Start button: starts the sequence on show, or - while a pause is
        requested or held - resumes the run. Resume needs no wait: it also
        cancels a pause whose hold has not begun, and the engine answers that
        with nothing at all.
        """
        sequence_name = self._shown_sequence_name
        if self._run_state.paused:
            log.debug("The operator asked to resume the run.")
            self.resume_sequence()
            self._show_run_moving()
        elif self.step_table.engineering_mode:
            # A pass of the engineering run - opening it if none is open - of
            # every ticked step, teardown rows included.
            self.start_sequence(
                sequence_name, self.step_table.left_out_exclusions(), keep_open=True
            )
        else:
            self.start_sequence(sequence_name)

    # --- Engineering mode -------------------------------------------------------

    def set_engineering_mode(self, on: bool) -> None:
        """
        Edit -> Engineering Mode. The step table becomes a picker, or stops being one.

        Session only: nothing is saved, and the picks start clean either way.
        Not switched off while an engineering run is open - End run first; the
        menu entry is greyed then, so this is the guard behind it.
        """
        if not on and self._engineering_run_open:
            log.info("Engineering mode stays on while the run is open. End the run first.")
            self.window.engineering_action.blockSignals(True)
            self.window.engineering_action.setChecked(True)
            self.window.engineering_action.blockSignals(False)
            return
        if on:
            log.info("Engineering mode switched on.")
        else:
            log.info("Engineering mode switched off.")
        self.step_table.set_engineering_mode(on)
        self.engineering_label.setVisible(on)
        self.top_bar.set_engineering_mode(on)
        self.update_window_title()

    def update_window_title(self) -> None:
        """
        `pyPTS`, then the loaded recipe's name, then the mode while engineering
        mode is on: `pyPTS: Wait demo  [ENGINEERING MODE]`.

        Several bench windows are often open at once; the taskbar shows the title.
        """
        if self.current_recipe is None:
            title = "pyPTS"
        else:
            title = f"pyPTS: {self.current_recipe.recipe_name}"
        if self.step_table.engineering_mode:
            title = title + ENGINEERING_TITLE_SUFFIX
        self.window.setWindowTitle(title)

    def run_selected_steps(self) -> None:
        """
        Space: a pass of the engineering run - opening it if none is open - of
        only the steps picked in the table.

        Does nothing, and says so at DEBUG, outside engineering mode, without a
        recipe, while steps run, or with nothing picked that would run.
        """
        if not self.step_table.engineering_mode:
            log.debug("Space ignored: engineering mode is off.")
            return
        if self.current_recipe is None:
            log.debug("Space ignored: no recipe is loaded.")
            return
        if self._run_state.in_progress:
            log.debug("Space ignored: a run is in progress.")
            return
        excluded = self.step_table.retest_exclusions()
        if excluded is None:
            log.debug("Space ignored: no ticked step is selected.")
            return
        sequence_name = self._shown_sequence_name
        log.debug("Retest of sequence '%s' with %d steps left out.", sequence_name, len(excluded))
        self.start_sequence(sequence_name, excluded, keep_open=True)

    def _set_run_state(self, state: RunState) -> None:
        """
        Where the run is, set in one place with everything that derives from
        it: the status bar's state word, the Start/Resume swap (while paused,
        Pause is greyed and Start resumes), and the actions a run forbids -
        opening a recipe, restarting, toggling engineering mode.
        """
        self._run_state = state
        self.top_bar.set_paused(state.paused)
        self._set_recipe_opening_enabled(not state.in_progress)
        # A restart would take a run down with it; the engineering picks are
        # frozen during a run, and so is the mode itself - for the whole of an
        # engineering run, the time between its passes included.
        self.window.restart_action.setEnabled(not state.in_progress)
        self.window.engineering_action.setEnabled(
            not state.in_progress and not self._engineering_run_open
        )
        self.show_status(state.value)

    def _show_run_moving(self) -> None:
        self.window.recipe_label.setText(f"Running {self._running_recipe_name}...")
        self._set_run_state(RunState.RUNNING)

    # --- The sequence on show --------------------------------------------------

    def show_sequence(self, sequence_name: str) -> None:
        """Put one sequence of the loaded recipe in the step table: the one Start runs."""
        if self.current_recipe is None:
            return
        for sequence in self.current_recipe.sequences:
            if sequence.sequence_name == sequence_name:
                self._shown_sequence_name = sequence_name
                self.step_table.show_sequence(
                    sequence, self._recipe_yaml.get(sequence_name, ())
                )
                self.window.run_progress.show_sequence(sequence)
                self.window.refresh_fold_buttons()
                self.window.run_stack.setCurrentWidget(self.step_table)
                self.window.show_tab(TAB_RUN)
                return

    def show_recipe_preview(self) -> None:
        """
        The toolbar's magnifier: the whole loaded recipe, under the button.

        Closing needs nothing here - the panel is a Qt.Popup, which Qt hides on
        the next click outside it, and on Esc.
        """
        if not self._recipe_text.strip():
            log.debug("Recipe preview asked for, but there is no recipe text to show.")
            return
        button = self.top_bar.preview_button
        corner = button.mapToGlobal(button.rect().bottomLeft())
        self.recipe_preview.show_for(
            self._recipe_text,
            step_source.NO_LINE,
            step_source.NO_LINE,
            corner.x(),
            corner.y(),
            offset=(0, 2),
        )
        log.debug("Recipe preview shown.")

    # --- Presentation hooks -----------------------------------------------------

    def show_status(self, text: str) -> None:
        # The status bar is a display, not a record. Whatever it is showing was
        # already logged by the module the fact belongs to - logging_rules.md section 5.
        log.debug("Status line: %s", text)
        self.status_label.setText(f"Status: {text}")

    def show_error(self, error: ModuleError) -> None:
        log.debug("Error received from %s: %s", error.source, error.message)
        self.status_label.setText(f"Error: {error.message}")

    def show_recipe_loaded(self, event: RecipeLoaded) -> None:
        self.current_recipe = event
        self._recipe_yaml = {}
        self._recipe_text = ""
        self.recipe_preview.hide()
        if self._requested_recipe_path is not None:
            # Only now, with CORE's confirmation that the file parsed: a path
            # that does not load is not one to offer again.
            self.recent_recipes.remember(self._requested_recipe_path, event.recipe_name)
            self._loaded_recipe_path = self._requested_recipe_path
            self._recipe_yaml = step_source.step_sources_by_sequence(
                self._requested_recipe_path
            )
            self._recipe_text = step_source.recipe_file_text(self._requested_recipe_path)
            self._requested_recipe_path = None
        self.step_table.set_running(False)
        self.center.set_recipe(event)
        self.window.summary_panel.set_recipe(event)
        self.top_bar.show_recipe_loaded(event)
        self.top_bar.set_preview_available(bool(self._recipe_text.strip()))
        self.window.unload_recipe_action.setEnabled(not self._run_state.in_progress)
        self.show_sequence(event.main_sequence)
        self.window.recipe_label.setText(
            f"Loaded {event.recipe_name}\nReady to start"
        )
        self.update_window_title()
        if self._start_when_loaded:
            self._start_pending_sequence(event)

    def show_recipe_unloaded(self) -> None:
        """
        CORE holds no recipe any more: back to the window as it opened, and on
        to a fresh run log.

        Everything the GUI kept about the recipe goes - the path, the step
        sources, the text, the last run's results and report. The
        recents list stays: it is the operator's history, not the recipe's.
        """
        log.debug("RecipeUnloaded received.")
        self.current_recipe = None
        self._requested_recipe_path = None
        self._loaded_recipe_path = None
        self._start_when_loaded = False
        self._sequence_to_start = None
        self._shown_sequence_name = ""
        self._recipe_yaml = {}
        self._recipe_text = ""
        self._run_outcomes = []
        self._running_recipe_name = ""
        self._set_report_path(None)
        # With current_recipe gone, this also greys the unload action again.
        self._set_run_state(RunState.IDLE)

        self.recipe_preview.hide()
        self.top_bar.show_recipe_unloaded()
        self.step_table.clear()
        self.window.refresh_fold_buttons()
        self.window.run_progress.clear()
        self.center.cancel_pending()
        self.center.set_recipe(None)
        self.center.show_idle()
        self.run_record = None
        self._started_sequence_name = ""
        self.window.summary_panel.set_recipe(None)
        self.window.summary_panel.set_record(None)
        self.window.view_tabs.stop_pulse()
        self.window.run_stack.setCurrentIndex(0)
        self.window.show_tab(TAB_RUN)
        self.window.recipe_label.setText("No recipe loaded")
        self.update_window_title()

        self.start_new_log_file()

    def show_run_metadata(self, values: tuple[tuple[str, str], ...]) -> None:
        super().show_run_metadata(values)
        self.top_bar.show_run_metadata(values)
        if self.run_record is not None:
            self.run_record.set_metadata(values)
            self.window.summary_panel.refresh()

    def show_run_started(self, event: RunStarted) -> None:
        recipe_name = event.recipe_name
        self._engineering_run_open = event.keep_open
        self._run_dir = event.run_dir
        self.top_bar.set_run_open(event.keep_open)
        self._run_outcomes = []
        self._running_recipe_name = recipe_name
        self.top_bar.show_run_started()
        # This run's report is not written yet; the last one's is not this run's.
        self._set_report_path(None)
        self.step_table.set_running(True)
        self.step_table.reset_to_pending()
        self.window.run_progress.reset()
        self.center.show_idle()
        self.center.run_started(event.run_dir)
        # The last run's summary goes, and the operator is taken to this run.
        self.run_record = RunRecord.start(
            event,
            self._started_sequence_name,
            self.current_recipe,
            time.monotonic(),
            datetime.now(),  # noqa: DTZ005 - local time, shown to the operator
        )
        self.window.summary_panel.set_record(self.run_record)
        self.window.view_tabs.stop_pulse()
        self.window.run_stack.setCurrentWidget(self.step_table)
        self.window.show_tab(TAB_RUN)
        self.window.recipe_label.setText(f"Running {recipe_name}...")
        self._set_run_state(RunState.RUNNING)

    def show_pass_started(self, event: PassStarted) -> None:
        """
        A pass of the engineering run. The first came with RunStarted, which
        has set the window up already; a later one keeps the table's results -
        only the rows it runs change - and gets a fresh live view.
        """
        super().show_pass_started(event)
        if event.pass_number > 1:
            self.top_bar.show_run_started()
            self.step_table.set_running(True)
            self.window.run_progress.reset()
            self.center.run_started(self._run_dir)
            self.window.run_stack.setCurrentWidget(self.step_table)
            self.window.show_tab(TAB_RUN)
        self.window.recipe_label.setText(
            f"Running pass {event.pass_number} of {self._running_recipe_name}..."
        )
        self._set_run_state(RunState.RUNNING)

    def show_pass_finished(self, event: PassFinished) -> None:
        """A pass is over and the run stays open: the controls are back, End run closes it."""
        super().show_pass_finished(event)
        self.step_table.set_running(False)
        self.top_bar.show_run_finished()
        self.center.run_finished(event.result, self._running_recipe_name)
        if self.run_record is not None:
            self.window.summary_panel.refresh()
        if event.outcomes:
            self.window.view_tabs.start_pulse(TAB_SUMMARY)
        self.window.recipe_label.setText(
            f"Pass {event.pass_number}: {event.result.name} - the run stays open until End run"
        )
        self._set_run_state(RunState.RUN_OPEN)

    def show_run_ending(self) -> None:
        """The engineering run is closing: its teardown steps run now, then RunFinished."""
        super().show_run_ending()
        self.top_bar.show_run_ending()
        self.step_table.set_running(True)
        self.center.run_started(self._run_dir)
        self.window.recipe_label.setText(f"Ending the run of {self._running_recipe_name}...")
        self._set_run_state(RunState.ENDING)

    def end_run(self) -> None:
        """The End run button: close the open engineering run."""
        log.debug("The operator asked to end the engineering run.")
        super().end_run()

    def show_run_finished(self, result: ResultType, outcomes: tuple[StepOutcome, ...]) -> None:
        self._engineering_run_open = False
        self.top_bar.set_run_open(False)
        self.step_table.set_running(False)
        self.top_bar.show_run_finished()
        self.center.run_finished(result, self._running_recipe_name)
        if self.run_record is not None:
            self.run_record.finish(result, outcomes, time.monotonic())
            self.window.summary_panel.refresh()
        if outcomes:
            # Not switched to: the Summary tab pulses until it is opened.
            self.window.view_tabs.start_pulse(TAB_SUMMARY)
        self.window.recipe_label.setText(
            run_summary(self._running_recipe_name, result)
        )
        # A pause that lapsed, or a hold ended by Stop, is over with the run.
        if result == ResultType.STOP:
            self._set_run_state(RunState.STOPPED)
        else:
            self._set_run_state(RunState.FINISHED)
        # An open or an unload that waited for the engineering run to end.
        pending = self._after_run_end
        self._after_run_end = None
        if pending is not None:
            pending()

    def show_run_paused(self, event: RunPaused) -> None:
        super().show_run_paused(event)
        self.window.recipe_label.setText(
            f"Paused before step {event.position}/{event.total} '{event.step_name}'"
        )
        # The engine says the run is held, so the button resumes - even if a
        # Resume click crossed this event; the RunResumed after it corrects both.
        self._set_run_state(RunState.PAUSED)

    def show_run_resumed(self) -> None:
        super().show_run_resumed()
        self._show_run_moving()

    def show_sequence_started(self, sequence_name: str) -> None:
        log.debug("SequenceStarted received for '%s'.", sequence_name)
        self.center.sequence_started(sequence_name)

    def show_sequence_finished(self, sequence_name: str, result: ResultType) -> None:
        log.debug("SequenceFinished received for '%s': %s.", sequence_name, result.name)
        self.center.sequence_finished(sequence_name)

    def show_step_started(self, event: StepStarted) -> None:
        self.step_table.mark_running(event)
        self.center.step_started(event.step_id)
        if self.run_record is not None:
            self.run_record.step_started(event.step_id, time.monotonic())

    def show_step_finished(self, outcome: StepOutcome) -> None:
        self.step_table.show_outcome(outcome)
        self.center.step_finished(outcome)
        self.window.run_progress.step_finished(outcome)
        self._run_outcomes.append(outcome)
        # Live: the Summary tab can be opened during the run.
        if self.run_record is not None:
            self.run_record.step_finished(outcome, time.monotonic())
            self.window.summary_panel.refresh()

    def show_report_ready(self, event: ReportReady) -> None:
        self._set_report_path(event.report_path, event.report_dir)
        if self.run_record is not None:
            self.run_record.report_ready(event)
            self.window.summary_panel.refresh()
        if self._run_state is not RunState.IDLE:
            # CORE's "Report generated: <path>" status line lands just before
            # this; the bar goes back to saying how the run ended.
            self.show_status(self._run_state.value)

    def start_sequence(
        self,
        sequence_name: str,
        excluded_step_ids: tuple[UUID, ...] = (),
        keep_open: bool = False,
    ) -> None:
        """As HmiClient's, remembering the name for the Summary tab."""
        self._started_sequence_name = sequence_name
        super().start_sequence(sequence_name, excluded_step_ids, keep_open)

    def unload_recipe(self) -> None:
        """
        As HmiClient's - but with an engineering run open, the run is ended
        first (its teardown runs) and the recipe unloaded on its RunFinished.
        """
        if self._engineering_run_open:
            log.info("The engineering run ends before the recipe is unloaded.")
            self._after_run_end = super().unload_recipe
            self.end_run()
            return
        super().unload_recipe()

    def show_failure(self, step_id: UUID) -> None:
        """
        A failure clicked on the Summary tab: the Run tab, the step's row in
        view, and the step in the step card - a look back (gui.md §19), which
        a click outside the step table ends as usual.
        """
        self.window.show_tab(TAB_RUN)
        self.step_table.scroll_to_step(step_id)
        self.center.review_step(step_id)
        self.outside_click_watcher.watch()

    # --- Settings ---------------------------------------------------------------

    @catch_and_report_errors()
    def _open_settings(self, page: str | None = None) -> None:
        """
        Edit > Settings - or View > Appearance, with `page` "Appearance": show
        the settings, save the changed ones via CORE, and offer the Storage page,
        Clear recent recipes and Restore default settings.

        The values shown are read from config.ini as the dialog opens, so a
        change CORE saved a moment ago is already there. The dialog previews
        a theme through `_use_theme()` and a window through `_use_window()`, and
        clears the recents through `_clear_recent_recipes()`. After it closes, a
        confirmed Restore default settings restores them. Decorated to report
        and continue: a dialog that cannot be built must not take the window down.
        """
        try:
            config = ConfigHandler()
        except ConfigError as error:
            report_problem(
                self,
                f"The settings cannot be shown: {error}",
                severity=ErrorSeverity.WARNING,
                operation="open_settings",
            )
            return

        values = {}
        for section, options in config.get_whole_config().items():
            for key, value in options.items():
                values[f"{section}.{key}"] = setting_text(value)

        # Every read applies the same discard rule to the same file, so this
        # read's verdict is CORE's too - and CORE would refuse every change.
        problem = None
        if config.bootstrap_outcome is BootstrapOutcome.DISCARDED:
            problem = config.bootstrap_problem or "The settings file could not be read."

        blocked_reason = None
        if self._run_state.in_progress:
            blocked_reason = "Not while a recipe is running - stop the run first."

        dialog = SettingsDialog(
            values,
            self.set_config_parameter,
            problem=problem,
            parent=self.window,
            preview_theme=self._use_theme,
            preview_window=self._use_window,
            offer_storage=True,
            clear_recent_recipes=self._clear_recent_recipes,
            offer_restore=True,
            blocked_reason=blocked_reason,
            open_page=page,
        )
        self.settings_dialog = dialog
        log.debug("The settings dialog is open.")
        try:
            dialog.exec()
        finally:
            self.settings_dialog = None

        if dialog.saved:
            # The dialog closes on a clean save rather than showing a result page.
            self.show_status("Settings saved; most apply from the next start")
        if dialog.recents_cleared:
            self.show_status("Recent recipes list cleared")
        if dialog.restore_requested:
            self._restore_default_settings()

    @catch_and_report_errors()
    def _save_log_filter(self, group: str, shown: bool) -> None:
        """
        A LOG OUTPUT filter button was clicked: save it as `[gui] log_show_<group>`.

        The panel is already filtered; this only makes the choice survive a
        restart. CORE writes the file and answers with a ConfigParameterResult
        (show_config_parameter_result); a refusal - a config.ini discarded at
        startup, say - is shown in the status bar, and the button stays as
        clicked for this session.
        """
        log.debug("Saving the log filter: %s shown=%s.", group, shown)
        self.set_config_parameter(LOG_FILTER_KEYS[group], setting_text(shown))

    def show_config_parameter_result(self, result: ConfigParameterResult) -> None:
        log.debug(
            "ConfigParameterResult received for '%s': accepted=%s.", result.key, result.accepted
        )
        filter_group = None
        for group, key in LOG_FILTER_KEYS.items():
            if key == result.key:
                filter_group = group
        if filter_group is not None and result.accepted:
            # Saved from the Settings dialog or from the button itself: either
            # way the button and the panel show what is now in the file.
            self.center.set_log_filter({filter_group: result.value in TRUE_VALUES})

        if self.settings_dialog is not None and self.settings_dialog.apply_result(result):
            return

        if filter_group is not None and result.accepted:
            # A filter button's own save. The panel changed at the click, so
            # "applies from the next start" would be wrong, and a line in the
            # status bar for every click is noise.
            return

        # Nobody is waiting for it - the dialog was closed before CORE answered.
        # CORE has already logged the outcome; the status line is the one place
        # left to show it.
        if result.accepted:
            self.show_status(f"Setting {result.key} saved")
        else:
            self.show_status(f"Setting {result.key} not saved: {result.reason}")

    # --- Recipe Editor ------------------------------------------------------------

    @catch_and_report_errors()
    def open_recipe_creator(self) -> None:
        """
        Edit > Recipe Editor: start the Recipe Creator, on the loaded recipe if
        there is one.

        Its own process, started the way it is started by hand (`python -m
        pypts.helper_applications.recipe_creator [recipe]`): neither window can
        take the other down, and nothing in the operator screen imports the tool.
        It is never waited on and never stopped - closing pypts leaves it open. A recipe saved there
        is not reloaded here; open it again to run what was saved. Decorated to
        report and continue: a tool that will not start must not take the
        window with it.
        """
        self._start_recipe_tool(RECIPE_CREATOR_MODULE, "Recipe Creator", "open_recipe_creator")

    @catch_and_report_errors()
    def open_recipe_editor_v2(self) -> None:
        """
        Edit > Recipe Editor v2: start it, on the loaded recipe if there is one -
        exactly as the Recipe Creator is started, so the two can be compared.
        """
        self._start_recipe_tool(
            RECIPE_EDITOR_V2_MODULE, "Recipe Editor v2", "open_recipe_editor_v2"
        )

    def _start_recipe_tool(self, module: str, title: str, operation: str) -> None:
        """`python -m <module> [loaded recipe]` as a process of its own, never waited on."""
        command = [sys.executable, "-m", module]
        if self._loaded_recipe_path is not None:
            command.append(self._loaded_recipe_path)
        self._start_tool(command, title, operation)

    @catch_and_report_errors()
    def open_hal_monitor(self) -> None:
        """
        View > HAL Monitor: start pyhal's monitor window (`python -m pyhal.monitor`) as a
        process of its own, as the recipe editors are started. It only connects, never
        starts a HAL: with none running its boxes are grey until one answers. Each click
        opens a window; closing pypts leaves them open.
        """
        command = [sys.executable, "-m", HAL_MONITOR_MODULE]
        self._start_tool(command, "HAL Monitor", "open_hal_monitor")

    def _start_tool(self, command: list[str], title: str, operation: str) -> None:
        """Start `command` as a process of its own, never waited on; a failure is a WARNING."""
        try:
            process = subprocess.Popen(command)
        except OSError as error:
            report_problem(
                self,
                f"The {title} could not be started: {error}",
                severity=ErrorSeverity.WARNING,
                operation=operation,
            )
            return
        self._tool_processes.append(process)
        log.info("The %s was opened.", title)
        log.debug("%s started (pid %d): %s", title, process.pid, command)

    # --- Restart ----------------------------------------------------------------

    def restart(self, reason: str) -> None:
        """
        Close pypts and have the launcher start it again, with the same command line.

        Used by File -> Restart, and by Restore default settings once CORE has
        rewritten config.ini. Every process read its configuration once, at
        startup, so a fresh start is what puts a hand-edited or restored
        config.ini in force. The shutdown is the ordinary one
        (ShutdownRequested -> CORE stops every module -> StopHmi -> on_stop());
        only the GUI process's exit code differs, and the launcher acts on it.
        Under pypts.api.open_gui() nothing restarts: the window just closes.

        Args:
            reason: the INFO line that says why, for the technician.
        """
        log.info("%s", reason)
        self.exit_code = RESTART_EXIT_CODE
        self.show_status("Restarting")
        self.request_shutdown()

    def _restore_default_settings(self) -> None:
        """
        Settings > Advanced > Restore default settings, once confirmed: ask CORE
        to rewrite config.ini with the template defaults. CORE is the single
        runtime writer, so the GUI never touches the file; the restart follows
        CORE's answer, at show_default_config_restored().
        """
        log.debug("Asking CORE to restore the default settings.")
        self.show_status("Restoring the default settings")
        self.restore_default_config()

    def show_default_config_restored(self, result: DefaultConfigRestored) -> None:
        """
        CORE's answer to Restore default settings. Accepted: restart, because
        every process read its configuration once, at startup, and the defaults
        are in force only from a fresh start. Refused: CORE has already logged
        why; the status line shows it, and nothing restarts.
        """
        log.debug("DefaultConfigRestored received: accepted=%s.", result.accepted)
        if result.accepted:
            self.restart("pypts is restarting, so the default settings apply.")
        else:
            self.show_status(f"Default settings not restored: {result.reason}")

    # --- Opening a recipe, and the recipes opened before ------------------------

    def _set_recipe_opening_enabled(self, enabled: bool) -> None:
        """
        Only between runs. The toolbar's Open button greys out in the top bar;
        File -> Open Recipe and File -> Open Recent are the other two ways in,
        and they follow it. Loading mid-run would repaint the step table with
        new step ids, so the rest of the run's events would miss their rows.
        CORE does not refuse the load: the frontend not offering it is the rule.
        """
        self.window.open_recipe_action.setEnabled(enabled)
        self.window.recent_menu.menuAction().setEnabled(enabled)
        # Unloading follows the same rule, and needs a recipe to unload.
        self.window.unload_recipe_action.setEnabled(enabled and self.current_recipe is not None)

    def open_recipe(self, recipe_path: str) -> None:
        """
        The one funnel every open goes through - the toolbar button, File ->
        Open Recipe, and File -> Open Recent all land here.

        It stashes the path because `RecipeLoaded` does not carry one: the HMI
        is the only side that knows which file it asked for, and the recents
        list needs the two halves together.

        Any open cancels a start that open_recipe_and_start() left pending: the
        operator picking another file has decided what to do next.
        """
        self._start_when_loaded = False
        self._sequence_to_start = None
        if self._engineering_run_open:
            # Loading would repaint the table under the run's last events: the
            # run is ended first, and the file opened on its RunFinished.
            log.info("The engineering run ends before another recipe is opened.")
            self._after_run_end = lambda: self.open_recipe(recipe_path)
            self.end_run()
            return
        self._requested_recipe_path = recipe_path
        self.load_recipe(recipe_path)

    def open_recipe_and_start(self, recipe_path: str, sequence_name: str | None = None) -> None:
        """
        Open a recipe and start one of its sequences as soon as it has loaded -
        what pypts.api.open_gui(recipe, start=True) asks for.

        The start waits for RecipeLoaded instead of following the load
        straight away: a recipe CORE refuses never loads, so it is never
        started. `sequence_name` None means the recipe's main sequence, which
        is only known once the recipe has loaded.
        """
        self.open_recipe(recipe_path)
        self._start_when_loaded = True
        self._sequence_to_start = sequence_name

    def _start_pending_sequence(self, event: RecipeLoaded) -> None:
        """The second half of open_recipe_and_start(), called from show_recipe_loaded()."""
        if self._sequence_to_start is None:
            sequence_name = event.main_sequence
        else:
            sequence_name = self._sequence_to_start
        self._start_when_loaded = False
        self._sequence_to_start = None

        names = [sequence.sequence_name for sequence in event.sequences]
        if sequence_name not in names:
            report_problem(
                self,
                f"Cannot start '{sequence_name}': recipe '{event.recipe_name}' has no "
                f"sequence by that name. It has: {', '.join(names)}.",
                operation="GUI.open_recipe_and_start",
            )
            return

        # The window shows what is about to run.
        self.show_sequence(sequence_name)
        self.start_sequence(sequence_name)

    @catch_and_report_errors()
    def _rebuild_recent_menu(self) -> None:
        """
        Fill File -> Open Recent from the store, every time it is opened.

        Deliberately does **not** check whether the files still exist. Ten
        `stat()` calls against a dead network share would freeze the window for
        seconds each time the menu was opened; the check belongs on the click,
        where the operator has asked for that one file. Decorated to report and
        continue - a menu that cannot be built must not take the window down.
        """
        menu = self.window.recent_menu
        menu.clear()

        entries = self.recent_recipes.entries()
        if not entries:
            empty = menu.addAction("No recent recipes")
            empty.setEnabled(False)
            return

        for entry in entries:
            action = menu.addAction(entry.file_name)
            action.setToolTip(entry.path)
            action.triggered.connect(
                lambda _checked=False, path=entry.path: self._open_recent(path)
            )

        menu.addSeparator()
        menu.addAction("Clear list").triggered.connect(self._clear_recent_recipes)

    @catch_and_report_errors()
    def _open_recent(self, recipe_path: str) -> None:
        """
        One remembered recipe. The single place the list is checked against the
        disk: the file may have been moved, renamed or deleted since, and an
        entry that cannot be opened is dropped rather than left to fail again.
        """
        if not Path(recipe_path).is_file():
            self.recent_recipes.forget(recipe_path)
            report_problem(
                self,
                f"That recipe is no longer there, so it was removed from the "
                f"recent list: {recipe_path}",
                severity=ErrorSeverity.WARNING,
                operation="open_recent",
            )
            return
        self.open_recipe(recipe_path)

    @catch_and_report_errors()
    def _clear_recent_recipes(self) -> None:
        self.recent_recipes.clear()
        log.info("The operator cleared the recent recipes list.")

    def _set_report_path(self, path: str | None, folder: str | None = None) -> None:
        """The report the report button opens, and its folder; None greys the button."""
        self.report_path = path
        self.report_dir = folder
        self.top_bar.set_report_available(path is not None)

    @catch_and_report_errors()
    def open_report_folder(self) -> None:
        """
        The Folder button: the last run's folder once a report names one, the
        reports root before that - old runs are browsable without finishing a
        new one. Decorated to report and continue, like open_report().
        """
        if self.report_dir is not None:
            folder = Path(self.report_dir)
        else:
            folder = Path(ConfigHandler().get_parameter("paths.reports_dir"))
        if not folder.is_dir():
            report_problem(
                self,
                f"There is no report folder to open yet: {folder}",
                severity=ErrorSeverity.WARNING,
                operation="open_report_folder",
            )
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    @catch_and_report_errors()
    def open_report(self) -> None:
        """
        The report button: the last run's HTML report, in the browser. The
        button is greyed while there is none (`_set_report_path()`). A report
        deleted since is a warning. Decorated to report and continue: a browser
        that will not open must not take the window with it.
        """
        if self.report_path is None:
            return
        target = Path(self.report_path)
        if not target.is_file():
            report_problem(
                self,
                f"There is no report to open: {target}",
                severity=ErrorSeverity.WARNING,
                operation="open_report",
            )
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    @catch_and_report_errors()
    def open_run_file(self, path: str) -> None:
        """
        An Open button on the Summary tab: the report in the browser, the CSV
        and the run log in whatever this machine opens them with, the folder
        in the file manager. One that is gone, or that nothing opens, is a
        warning. Decorated to report and continue, like open_report().
        """
        target = Path(path)
        if not target.exists():
            report_problem(
                self,
                f"There is no such file or folder any more: {target}",
                severity=ErrorSeverity.WARNING,
                operation="open_run_file",
            )
            return
        log.debug("Opening %s from the Summary tab.", target)
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))):
            report_problem(
                self,
                f"This machine has no application set up to open {target}",
                severity=ErrorSeverity.WARNING,
                operation="open_run_file",
            )

    @catch_and_report_errors()
    def open_config_file(self) -> None:
        """
        File > Open Config: hand config.ini to whatever this machine opens an
        .ini with - Notepad on Windows, the desktop's text editor on Linux.

        The file is the user's to edit; pypts reads it once at startup and never
        rewrites it, so nothing here reloads afterwards - the change applies to
        the next run. Decorated to report and continue: an editor that will not
        open must not take the window with it.
        """
        config_file = file_locations.config_file_path()
        if not config_file.is_file():
            report_problem(
                self,
                f"There is no configuration file to open: {config_file}",
                severity=ErrorSeverity.WARNING,
                operation="open_config_file",
            )
            return
        self._open_in_text_editor(config_file, "open_config_file")

    @catch_and_report_errors()
    def open_recipe_in_editor(self) -> None:
        """
        Step table right-click > Open recipe in text editor: the loaded recipe
        file, in whatever this machine opens a .yml with.

        Nothing reloads afterwards: an edit applies once the recipe is opened
        again, as with any change to the file.
        """
        if self._loaded_recipe_path is None:
            report_problem(
                self,
                "There is no recipe file to open.",
                severity=ErrorSeverity.WARNING,
                operation="open_recipe_in_editor",
            )
            return
        recipe_file = Path(self._loaded_recipe_path)
        if not recipe_file.is_file():
            report_problem(
                self,
                f"The recipe file is not there any more: {recipe_file}",
                severity=ErrorSeverity.WARNING,
                operation="open_recipe_in_editor",
            )
            return
        self._open_in_text_editor(recipe_file, "open_recipe_in_editor")

    @catch_and_report_errors()
    def open_python_file(self, path: str) -> None:
        """
        Step table right-click > Open Python file: the source file a PythonModule
        step runs (`StepSource.python_file`), in whatever opens a .py here.
        """
        python_file = Path(path)
        if not python_file.is_file():
            report_problem(
                self,
                f"The Python file is not there any more: {python_file}",
                severity=ErrorSeverity.WARNING,
                operation="open_python_file",
            )
            return
        self._open_in_text_editor(python_file, "open_python_file")

    def _open_in_text_editor(self, path: Path, operation: str) -> None:
        """
        Hand a file to the machine's default application for its type; failing
        that, Notepad on Windows or xdg-open elsewhere. A machine that has
        neither gets a warning, never a window that goes down with it.
        """
        log.debug("Opening %s in the default editor.", path)
        if QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            return
        try:
            if sys.platform == "win32":
                subprocess.Popen(["notepad.exe", str(path)])
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except OSError:
            report_problem(
                self,
                f"This machine has no application set up to open {path}",
                severity=ErrorSeverity.WARNING,
                operation=operation,
            )

    def ask_user(self, request: UserPromptRequest) -> None:
        self.center.show_prompt(
            request, lambda choice: self.answer_user_prompt(request, choice)
        )

    def ask_user_text(self, request: UserTextRequest) -> None:
        self.center.show_text_request(
            request, lambda text: self.answer_user_text(request, text)
        )

    def ask_user_path(self, request: UserPathRequest) -> None:
        self.center.show_path_request(
            request, lambda path: self.answer_user_path(request, path)
        )

    def on_stop(self) -> None:
        """Tear the window down. Called from stop(), once CORE has sent StopHmi."""
        log.debug("GUI module stopping.")
        self._theme_disconnect()
        self.timer.stop()
        self.stop_log_tail()
        self.window.allow_close = True
        self.window.close()
        log.debug("GUI left its main event loop.")
        log.debug("GUI module stopped.")
        QTimer.singleShot(0, QApplication.quit)
