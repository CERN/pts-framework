"""
The HAL monitor's window: a running HAL server's state, its devices, Close all / Stop, and the
HAL log's latest records. It only connects to a HAL: it never starts one, and it stops one only
when its user presses Stop HAL (user decision 2026-11-24).

**Layout** (user decisions 2026-12-03: minimal, and like PyPTS's own window). The menu bar:
*File* (Open Config - the bench file the HAL serves, in the system's editor; Exit), *Info* (one
click opens `InfoDialog`: pid, version, bench file, log file) and *About* (GitHub, Wiki: the
same addresses as PyPTS's About menu). Under it a toolbar - *Open all devices*, *Close all
devices*, *Stop HAL*
(a red X), PyPTS's red engineering banner in its right corner - and a status line: the
state (*running* green, *busy* amber, *not reachable* grey), the clients connected, what the
HAL runs now, the queued requests and the last refresh. Then a splitter: the devices
(`DeviceGrid`, device_grid.py: one box per device, the CERN logo as a watermark, scroll bars
when they do not fit) over the log (`LogSection`, log_section.py: PyPTS's LOG OUTPUT, with its
level buttons and its pin). The look is style.py's, copied from PyPTS's light theme.

**Threads.** Nothing here touches a socket, or anything that can block, on the GUI thread:
every MonitorLink call (status, close_all, stop, close, log_tail) and every LogTail
stop runs on a worker `threading.Thread`, and the worker reports back through a signal of
`_Signals`, which lives on the GUI thread, so the slot runs there (a queued connection).

- **The poll** (`HAL monitor poll`): the timer ticks every REFRESH_S; a tick while a poll is
  under way starts none (`_polling` is set on the GUI thread and cleared only when the poll's
  result has been shown). The poll worker also owns the log tail: when the status names
  another (pid, log) than the tail follows, it stops the old tail and starts a new one on the
  link's last `hello.log`. Only one poll runs at a time, so the tail is never touched by two.
- **An action** (`HAL monitor action`): Open all and Close all at once, Stop after the user
  confirmed (user decision 2026-12-03: the first two ask nothing; their tooltips say what they
  do). One at a
  time; while it runs both buttons are disabled and the status bar says what runs. Its result
  goes to the status bar, and a list of devices not torn down also to a warning dialog.
- **The log tail** reads the last MAX_REMEMBERED_LINES lines of the HAL's log (`hal.log`, which
  every HAL on this folder appends to), so earlier HALs' records are shown too, and calls its
  sink on its own thread with each record's own time: the sink only emits it; it never
  blocks, logs, or calls drain()/stop(). Once those lines are all passed (`on_caught_up`), the
  log panel is scrolled to this HAL's start marker (hal_log.start_marker(pid); the oldest line
  when the marker is not in the panel); new records then follow as before. When the tail
  follows another HAL, the log panel is cleared first.
- **Closing** (`HAL monitor close`): closeEvent stops the timer and starts a worker that waits
  for a running poll, stops the tail and closes the link. Nothing is sent to the HAL; the
  window is gone before that worker ends. An action still running goes on to its end, its
  result unshown, and the process waits for it (wait_before_exit(), which `__main__` calls
  after the event loop): a Stop the user pressed is carried out even if the window is closed.
  Closing the window never stops the HAL.
- **Exit with the HAL** (`exit_with_hal=True`; what `python -m pyhal --window` opens): once a
  poll has seen a HAL answer, EXIT_AFTER_MISSED_POLLS polls in a row that find none close the
  window (one slow poll does not). The window follows the first HAL it saw, by its pid: a poll
  that finds a HAL of another pid (another starter's, started after this one had gone) counts
  as one that found none, so the window never latches onto it. Before any HAL has answered the
  window stays. The HAL ends its window at its own exit; this is the net for a HAL that was
  killed without one.
- **A poll that raises** (the link returns None for every failure it knows) still ends with
  `polled(None)`; the first such failure is logged at WARNING, the next ones at DEBUG.
- **Device panels** (device_panel.py; user decision 2026-12-02): double-click a device's box
  and its panel opens - one window per device, kept in `panels`; asking again for an open one
  brings it to the front. A panel is a window of its own with this window as its parent:
  closing the monitor closes its panels. Closing a panel leaves its device open.

`confirm()` and `warn()` are the module's two dialogs, and `open_file()` and `open_url()` its
two hand-overs to the desktop, so a test can answer or catch them.
"""

import logging
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QSizePolicy,
    QSplitter,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pyhal import client
from pyhal.client import DEFAULT_PORT
from pyhal.hal_log import start_marker
from pyhal.monitor.device_grid import DeviceGrid
from pyhal.monitor.device_panel import DevicePanel
from pyhal.monitor.info_dialog import InfoDialog
from pyhal.monitor.link import MonitorLink
from pyhal.monitor.log_section import MAX_REMEMBERED_LINES, LogSection
from pyhal.monitor.style import (
    AMBER,
    CLOSE_ALL_SVG,
    GREEN,
    GREY,
    OPEN_ALL_SVG,
    STOP_SVG,
    STYLESHEET,
    svg_icon,
)
from pyhal.protocol import messages

log = logging.getLogger(__name__)

#: How often the window polls the HAL's status.
REFRESH_S = 1.0

#: The window's size when it opens, in pixels.
WINDOW_SIZE = (1200, 850)

#: The log's height when the window opens, in pixels; the devices take the rest.
LOG_START_HEIGHT = 220

#: Qt's "no maximum" for a widget's size (QWIDGETSIZE_MAX in C++).
QWIDGETSIZE_MAX = 16777215

#: The toolbar's icon size, in pixels.
TOOLBAR_ICON_SIZE = 20

#: Where the About menu sends its user: the same addresses as PyPTS's About menu.
REPOSITORY_URL = "https://github.com/CERN/pts-framework"
DOCUMENTATION_URL = "https://cern.github.io/pts-framework/"

TEARDOWN_WARNING = "Every open device is torn down, also those of other clients."

#: In the toolbar's right corner, always: PyPTS's engineering-mode banner, word for word. Every
#: click in the monitor acts on the bench at once, outside any recipe.
ENGINEERING_BANNER_TEXT = "With great engineering mode comes great responsibility"

#: exit_with_hal: how many polls in a row must find no HAL, after one was seen, before the
#: window closes; more than one, so a single poll slower than POLL_TIMEOUT_S does not.
EXIT_AFTER_MISSED_POLLS = 2

#: How long the window waits for its closing worker when the process exits.
EXIT_WAIT_S = 10.0


def confirm(parent: QWidget, title: str, text: str) -> bool:
    """Ask Yes / No; True for Yes. No is the default."""
    answer = QMessageBox.question(
        parent,
        title,
        text,
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    return answer == QMessageBox.StandardButton.Yes


def warn(parent: QWidget, title: str, text: str) -> None:
    """Show a warning dialog."""
    QMessageBox.warning(parent, title, text)


def open_url(url: str) -> None:
    """Hand an address to the browser; a machine with none is a WARNING, nothing more."""
    if not QDesktopServices.openUrl(QUrl(url)):
        log.warning("This machine has no application set up to open %s.", url)


def open_file(path: str) -> None:
    """
    Hand a file to the machine's application for its type; failing that, Notepad on Windows
    or xdg-open elsewhere. A machine with neither is a WARNING.
    """
    log.debug("Opening %s in the default editor.", path)
    if QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
        return
    if sys.platform == "win32":
        command = ["notepad.exe", path]
    else:
        command = ["xdg-open", path]
    try:
        subprocess.Popen(command)
    except OSError as exc:
        log.warning("No editor could open %s: %s", path, exc)


class _Signals(QObject):
    """The workers' way back to the GUI thread."""

    #: A poll ended: the StatusReport, or None when no HAL answered.
    polled = Signal(object)
    #: An action ended: its name, its result (or None), the error text ("" when none).
    acted = Signal(str, object, str)
    #: A log record arrived: level, its time of day (HH:MM:SS), the message.
    log_record = Signal(int, str, str)
    #: The tail follows another log file: the panel is emptied first.
    log_cleared = Signal()
    #: The tail has passed what the file held when it started: the pid of the HAL it follows.
    log_caught_up = Signal(int)


class MonitorWindow(QMainWindow):
    """The monitor of the HAL on 127.0.0.1:<port>."""

    def __init__(
        self,
        port: int = DEFAULT_PORT,
        *,
        exit_with_hal: bool = False,
    ) -> None:
        """
        Args:
            port: the HAL's port.
            exit_with_hal: the window closes itself once the HAL it has seen is gone
                (*Exit with the HAL* above).
        """
        super().__init__()
        self.port = port
        self.exit_with_hal = exit_with_hal
        self.link = MonitorLink(port)
        #: The log file the tail follows; "" while none. Set by the poll worker.
        self.tailed_log = ""

        self._signals = _Signals()
        self._signals.polled.connect(self._show_status)
        self._signals.acted.connect(self._show_action_result)
        self._signals.log_record.connect(self.add_log_record)
        self._signals.log_cleared.connect(self._clear_log)
        self._signals.log_caught_up.connect(self._scroll_log_to_start)

        self._closed = False
        self._polling = False
        self._reachable = False
        self._action: str | None = None
        self._workers: list[threading.Thread] = []
        self._poll_thread: threading.Thread | None = None
        self._poll_failed_before = False
        #: A poll has seen a HAL answer (exit_with_hal: only then does a HAL that has gone
        #: close the window).
        self._seen_hal = False
        #: The polls in a row that found no HAL since the last that found one.
        self._missed_polls = 0
        #: exit_with_hal: the pid of the first HAL a poll saw; a report of another pid counts
        #: as a poll that found none.
        self._hal_pid: int | None = None
        #: The clients the last poll counted (the window's poll is not one); 0 while no HAL
        #: answers.
        self._clients = 0
        #: The bench file the last poll named; "" while no HAL answers.
        self._bench = ""
        #: The running action's worker and title; None when none runs.
        self._action_thread: threading.Thread | None = None
        self._action_title = ""
        #: The device panels by device name; a closed one is replaced when asked for again.
        self.panels: dict[str, DevicePanel] = {}
        #: The splitter's sizes before the log was pinned down, to go back to.
        self._sizes_before_pin: list[int] = []
        # Owned by the poll worker (and, after it, by the closing worker).
        self._tail: client.LogTail | None = None
        self._tail_key: tuple[int, str] | None = None

        self.setWindowTitle(f"HAL monitor \N{EM DASH} 127.0.0.1:{port}")
        self._build()
        self._update_buttons()

        self._timer = QTimer(self)
        self._timer.setInterval(int(REFRESH_S * 1000))
        self._timer.timeout.connect(self._poll_now)
        self._timer.start()
        self._poll_now()

    # --- the widgets ---------------------------------------------------------------

    def _build(self) -> None:
        self.setStyleSheet(STYLESHEET)
        self._build_menus()
        self._build_toolbar()

        central = QWidget(self)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._build_status_line())

        devices_title = QLabel("DEVICES")
        devices_title.setObjectName("sectionLabel")
        self.device_grid = DeviceGrid()
        self.device_grid.device_activated.connect(self.open_panel)
        devices = QWidget()
        devices_column = QVBoxLayout(devices)
        devices_column.setContentsMargins(8, 8, 8, 0)
        devices_column.setSpacing(4)
        devices_column.addWidget(devices_title)
        devices_column.addWidget(self.device_grid, 1)

        self.log_section = LogSection()
        self.log_panel = self.log_section.panel
        self.log_section.pin_toggled.connect(self.set_log_collapsed)

        # The boundary between the devices and the log can be dragged; the devices get the
        # room the window gains.
        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(devices)
        self.splitter.addWidget(self.log_section)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.splitter.setSizes([WINDOW_SIZE[1] - LOG_START_HEIGHT, LOG_START_HEIGHT])
        layout.addWidget(self.splitter, 1)

        self.setCentralWidget(central)
        self.info = InfoDialog(self.port, self)
        self.pid_label = self.info.pid_label
        self.version_label = self.info.version_label
        self.bench_label = self.info.bench_label
        self.log_label = self.info.log_label
        self.resize(WINDOW_SIZE[0], WINDOW_SIZE[1])

    def _build_menus(self) -> None:
        menu_bar = self.menuBar()
        file_menu = menu_bar.addMenu("File")
        file_menu.setToolTipsVisible(True)
        self.open_config_action = file_menu.addAction("Open Config")
        self.open_config_action.setToolTip("Open the bench file this HAL serves.")
        self.open_config_action.triggered.connect(self._open_config_pressed)
        file_menu.addSeparator()
        exit_action = file_menu.addAction("Exit")
        exit_action.setToolTip("Close the monitor; the HAL keeps running.")
        exit_action.triggered.connect(self.close)

        # An entry of the menu bar with no menu under it: one click opens the Info window.
        self.info_action = QAction("Info", self)
        self.info_action.triggered.connect(self.show_info)
        menu_bar.addAction(self.info_action)

        about_menu = menu_bar.addMenu("About")
        about_menu.setToolTipsVisible(True)
        self.repository_action = about_menu.addAction("GitHub")
        self.repository_action.setToolTip(REPOSITORY_URL)
        self.repository_action.triggered.connect(lambda: open_url(REPOSITORY_URL))
        self.documentation_action = about_menu.addAction("Wiki")
        self.documentation_action.setToolTip(DOCUMENTATION_URL)
        self.documentation_action.triggered.connect(lambda: open_url(DOCUMENTATION_URL))

    def _build_toolbar(self) -> None:
        toolbar = QToolBar("HAL", self)
        toolbar.setMovable(False)
        toolbar.setFloatable(False)
        toolbar.setIconSize(QSize(TOOLBAR_ICON_SIZE, TOOLBAR_ICON_SIZE))
        self.open_all_button = self._tool_button(
            "Open all devices",
            OPEN_ALL_SVG,
            "Open every device of the bench: each connects to its instrument.",
        )
        self.open_all_button.clicked.connect(self._open_all_pressed)
        self.close_all_button = self._tool_button(
            "Close all devices", CLOSE_ALL_SVG, f"Tear down every open device. {TEARDOWN_WARNING}"
        )
        self.close_all_button.clicked.connect(self._close_all_pressed)
        self.stop_button = self._tool_button(
            "Stop HAL", STOP_SVG, f"Stop the HAL server. {TEARDOWN_WARNING}"
        )
        self.stop_button.clicked.connect(self._stop_pressed)
        toolbar.addWidget(self.open_all_button)
        toolbar.addWidget(self.close_all_button)
        toolbar.addWidget(self.stop_button)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        toolbar.addWidget(spacer)
        self.engineering_banner = QLabel(ENGINEERING_BANNER_TEXT)
        self.engineering_banner.setObjectName("engineeringBanner")
        toolbar.addWidget(self.engineering_banner)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, toolbar)

    def _tool_button(self, text: str, svg: str, tooltip: str) -> QToolButton:
        """A toolbar button: its icon with its text under it."""
        button = QToolButton()
        button.setText(text)
        button.setIcon(svg_icon(svg, TOOLBAR_ICON_SIZE))
        button.setToolTip(tooltip)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        return button

    def _build_status_line(self) -> QWidget:
        line = QWidget()
        line.setObjectName("statusLine")
        line.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        row = QHBoxLayout(line)
        row.setContentsMargins(12, 4, 12, 4)
        row.setSpacing(6)
        self.state_label = QLabel("")
        self.clients_label = self._value_label()
        self.activity_label = self._value_label()
        self.queued_label = self._value_label()
        self.refreshed_label = self._value_label()
        row.addWidget(self.state_label)
        row.addSpacing(16)
        row.addWidget(QLabel("Clients connected:"))
        row.addWidget(self.clients_label)
        row.addSpacing(16)
        row.addWidget(QLabel("Now:"))
        row.addWidget(self.activity_label, 1)
        row.addWidget(QLabel("Queued:"))
        row.addWidget(self.queued_label)
        row.addSpacing(16)
        row.addWidget(QLabel("Last refresh:"))
        row.addWidget(self.refreshed_label)
        return line

    def _value_label(self) -> QLabel:
        label = QLabel("-")
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        return label

    # --- the menus -----------------------------------------------------------------

    def show_info(self) -> InfoDialog:
        """Info: the Info window, shown and brought to the front."""
        self.info.show()
        self.info.raise_()
        self.info.activateWindow()
        return self.info

    def _open_config_pressed(self) -> None:
        if self._bench:
            open_file(self._bench)

    # --- the log's pin -------------------------------------------------------------

    def set_log_collapsed(self, collapsed: bool) -> None:
        """
        Fold the log away to its header row, or bring it back at the height it had; the
        devices take what the log leaves. The pin stays in the header to bring it back.
        """
        if collapsed == self.is_log_collapsed():
            return
        if collapsed:
            self._sizes_before_pin = self.splitter.sizes()
            self.log_panel.setVisible(False)
            header_height = self.log_section.header_height()
            self.log_section.setMaximumHeight(header_height)
            total = sum(self._sizes_before_pin)
            self.splitter.setSizes([max(total - header_height, 0), header_height])
            self.splitter.handle(1).setVisible(False)
        else:
            self.log_section.setMaximumHeight(QWIDGETSIZE_MAX)
            self.splitter.handle(1).setVisible(True)
            self.log_panel.setVisible(True)
            if self._sizes_before_pin:
                self.splitter.setSizes(self._sizes_before_pin)
        self.log_section.show_pinned(collapsed)

    def is_log_collapsed(self) -> bool:
        """Logical state: not Qt visibility of a window not shown yet."""
        return self.log_panel.isHidden()

    # --- the poll ------------------------------------------------------------------

    def _poll_now(self) -> None:
        """Start a poll on a worker, unless one runs or the window is closed."""
        if self._closed or self._polling:
            return
        self._polling = True
        thread = self._start_worker("HAL monitor poll", self._poll)
        self._poll_thread = thread

    def _poll(self) -> None:
        """
        On the poll worker: the status, and the log tail it calls for. Always ends with
        `polled`, so a poll that broke does not stop the polling for good.
        """
        report: messages.StatusReport | None = None
        try:
            report = self.link.status()
            if report is not None:
                self._follow_log(report)
        except Exception as exc:
            # Unexpected: the link returns None for every failure it knows.
            if self._poll_failed_before:
                log.debug("The HAL monitor's poll failed again: %s", exc, exc_info=True)
            else:
                self._poll_failed_before = True
                log.warning("The HAL monitor's poll failed: %s", exc, exc_info=True)
        finally:
            self._signals.polled.emit(report)

    def _follow_log(self, report: messages.StatusReport) -> None:
        """On the poll worker: a new tail when the HAL's (pid, log) is another."""
        key = (report.pid, report.log)
        if key == self._tail_key:
            return
        self._stop_tail()
        self._tail_key = key
        # The new tail reads its file's last lines: the panel starts again with it.
        self._signals.log_cleared.emit()
        sink = self._log_sink()
        signals = self._signals
        pid = report.pid

        def caught_up() -> None:
            # On the tail's thread, as the sink.
            signals.log_caught_up.emit(pid)

        self._tail = self.link.log_tail(sink, MAX_REMEMBERED_LINES, caught_up)
        if self._tail is not None and self.link.hello is not None:
            self.tailed_log = self.link.hello.log

    def _log_sink(self) -> Callable[[int, str, str], None]:
        signals = self._signals

        def sink(level: int, message: str, clock: str) -> None:
            # On the tail's thread: hand over; never block, never log.
            signals.log_record.emit(level, clock, message)

        return sink

    def _stop_tail(self) -> None:
        tail = self._tail
        self._tail = None
        self._tail_key = None
        self.tailed_log = ""
        if tail is not None:
            tail.stop()

    def _show_status(self, report: messages.StatusReport | None) -> None:
        """On the GUI thread: show a poll's result."""
        self._polling = False
        if self._closed:
            return
        self.refreshed_label.setText(time.strftime("%H:%M:%S"))
        if report is None:
            self._reachable = False
            self._clients = 0
            self._bench = ""
            self._set_state("not reachable", GREY)
            for label in (self.clients_label, self.activity_label, self.queued_label):
                label.setText("-")
            self.info.show_values("-", "-", "-", "-")
            self.device_grid.show_unreachable()
        else:
            self._reachable = True
            if report.busy is None:
                self._set_state("running", GREEN)
                self.activity_label.setText("idle")
            else:
                self._set_state("busy", AMBER)
                self.activity_label.setText(_activity_text(report.busy))
            self._bench = report.bench
            self.info.show_values(str(report.pid), report.version, report.bench, report.log)
            # The poll asks only `status`, so the HAL does not count it among its clients.
            self._clients = report.clients
            self.clients_label.setText(str(self._clients))
            self.queued_label.setText(str(report.queued))
            self.device_grid.show_devices(report.devices)
        self._update_buttons()
        if self._is_our_hal(report):
            self._seen_hal = True
            self._missed_polls = 0
        elif self._seen_hal:
            self._missed_polls = self._missed_polls + 1
        gone = self._missed_polls >= EXIT_AFTER_MISSED_POLLS
        if self.exit_with_hal and gone:
            log.info("The HAL at 127.0.0.1:%d has gone; the monitor closes with it.", self.port)
            self.close()

    def _is_our_hal(self, report: messages.StatusReport | None) -> bool:
        """
        Whether the poll found the HAL the window follows: any HAL, except in exit_with_hal
        mode, where it is the first HAL seen - one another starter started on the port after
        it had gone is not, so the window does not latch onto it.
        """
        if report is None:
            return False
        if not self.exit_with_hal:
            return True
        if self._hal_pid is None:
            self._hal_pid = report.pid
            return True
        return report.pid == self._hal_pid

    def _set_state(self, word: str, colour: str) -> None:
        self.state_label.setText(word)
        self.state_label.setStyleSheet(f"color: {colour}; font-weight: bold;")

    # --- the actions ---------------------------------------------------------------

    def _open_all_pressed(self) -> None:
        # Asks nothing (user decision 2026-12-03), as Close all: every device of the bench,
        # as the last poll listed them.
        names = list(self.device_grid.boxes)

        def open_all() -> dict[str, str]:
            return self.link.open_all(names)

        self._run_action("open_all", open_all, "Opening all devices...", "Open all devices")

    def _close_all_pressed(self) -> None:
        # Asks nothing (user decision 2026-12-03): the button's tooltip says what it does.
        self._run_action(
            "close_all", self.link.close_all, "Closing all devices...", "Close all devices"
        )

    def _stop_pressed(self) -> None:
        text = (
            f"Stop the HAL server at 127.0.0.1:{self.port}?\n\n"
            f"{TEARDOWN_WARNING} Then the HAL exits."
        )
        if confirm(self, "Stop HAL", text):
            self._run_action("stop", self.link.stop, "Stopping the HAL...", "Stop HAL")

    def _run_action(
        self, name: str, function: Callable[[], Any], running_text: str, button_title: str
    ) -> None:
        if self._action is not None or self._closed:
            return
        self._action = name
        self._update_buttons()
        self.statusBar().showMessage(running_text)
        signals = self._signals

        def run() -> None:
            result: Any = None
            error = ""
            try:
                result = function()
            except Exception as exc:
                # Whatever went wrong, the worker reports back, or the buttons stay disabled.
                log.debug("The HAL monitor's '%s' failed.", name, exc_info=True)
                error = str(exc) or type(exc).__name__
            signals.acted.emit(name, result, error)

        self._action_title = button_title
        self._action_thread = self._start_worker("HAL monitor action", run)

    def _show_action_result(self, name: str, result: object, error: str) -> None:
        """On the GUI thread: show what an action did."""
        self._action = None
        if self._closed:
            return
        titles = {"open_all": "Open all", "close_all": "Close all", "stop": "Stop"}
        title = titles.get(name, name)
        if error:
            self.statusBar().showMessage(f"{title} failed: {error}")
        elif name == "open_all":
            failed: dict[str, str] = {}
            if isinstance(result, dict):
                failed = {str(key): str(value) for key, value in result.items()}
            if failed:
                self.statusBar().showMessage(
                    f"{title}: could not open " + ", ".join(failed) + "."
                )
                lines = [f"{device}: {reason}" for device, reason in failed.items()]
                warn(self, title, "These devices could not be opened:\n\n" + "\n".join(lines))
            else:
                self.statusBar().showMessage(f"{title}: every device was opened.")
        else:
            names: list[str] = []
            if isinstance(result, list):
                names = [str(item) for item in result]
            done = ""
            if name == "stop":
                done = "The HAL stopped. "
            self.statusBar().showMessage(f"{title}: {done}{_torn_down_text(names)}")
            if names:
                warn(self, title, "These devices were not torn down: " + ", ".join(names))
        self._update_buttons()
        self._poll_now()

    def _update_buttons(self) -> None:
        idle = self._action is None
        self.open_all_button.setEnabled(idle and self._reachable)
        self.close_all_button.setEnabled(idle and self._reachable)
        self.stop_button.setEnabled(idle and self._reachable)
        self.open_config_action.setEnabled(self._bench != "")

    # --- device panels -------------------------------------------------------------

    def open_panel(self, device: str) -> DevicePanel | None:
        """
        Show the panel of a device: the open one brought to the front, or a new one. None
        while no HAL answers or the window is closed.
        """
        if self._closed or not self._reachable or not device:
            return None
        panel = self.panels.get(device)
        if panel is None or panel.closed:
            panel = DevicePanel(self.link, device, self)
            self.panels[device] = panel
        panel.show()
        panel.raise_()
        panel.activateWindow()
        return panel

    # --- the log -------------------------------------------------------------------

    def add_log_record(self, level: int, stamp: str, message: str) -> None:
        """On the GUI thread: one record into the log panel, which filters it by level."""
        if self._closed:
            return
        self.log_section.add_record(level, stamp, message)

    def _clear_log(self) -> None:
        if not self._closed:
            self.log_panel.clear()

    def _scroll_log_to_start(self, pid: int) -> None:
        """On the GUI thread: show the HAL's start marker at the top of the log panel."""
        if not self._closed:
            self.log_panel.scroll_to_text(start_marker(pid))

    # --- workers and closing -------------------------------------------------------

    def _start_worker(self, name: str, target: Callable[[], None]) -> threading.Thread:
        self._workers = [worker for worker in self._workers if worker.is_alive()]
        thread = threading.Thread(target=target, name=name, daemon=True)
        self._workers.append(thread)
        thread.start()
        return thread

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt's name
        """
        Stop the timer; the tail and the link close on a worker. Sends nothing to the HAL and
        asks nothing: closing the window leaves the HAL and its devices as they are.
        """
        if not self._closed:
            self._closed = True
            self._timer.stop()
            for panel in self.panels.values():
                panel.close()
            self.info.close()
            poll_thread = self._poll_thread

            def close_down() -> None:
                if poll_thread is not None:
                    poll_thread.join()
                self._stop_tail()
                self.link.close()

            self._start_worker("HAL monitor close", close_down)
        event.accept()

    def wait_for_workers(self, timeout: float) -> bool:
        """Wait for every worker of the window, at most `timeout` s in all; True when all ended."""
        deadline = time.monotonic() + timeout
        for worker in list(self._workers):
            worker.join(max(deadline - time.monotonic(), 0.0))
        return not any(worker.is_alive() for worker in self._workers)

    def wait_before_exit(self) -> None:
        """
        Once the window is closed: wait for a running action to its end, however long that
        takes - a Stop the user pressed is carried out even when the window was closed under
        it - and then for the closing worker, at most EXIT_WAIT_S.
        """
        action_thread = self._action_thread
        if action_thread is not None and action_thread.is_alive():
            log.info("Waiting for %s to finish before the monitor exits.", self._action_title)
            action_thread.join()
        self.wait_for_closing(EXIT_WAIT_S)

    def wait_for_closing(self, timeout: float) -> bool:
        """Wait for the closing worker only (not for an action); True when it ended."""
        deadline = time.monotonic() + timeout
        for worker in list(self._workers):
            if worker.name == "HAL monitor close":
                worker.join(max(deadline - time.monotonic(), 0.0))
        return not any(
            worker.is_alive() for worker in self._workers if worker.name == "HAL monitor close"
        )


# --- texts -----------------------------------------------------------------------------


def _activity_text(busy: dict[str, Any]) -> str:
    operation = busy.get("operation", "?")
    device = busy.get("device")
    since = busy.get("since", "?")
    if device:
        return f"running {operation} on {device} since {since}"
    return f"running {operation} since {since}"


def _torn_down_text(names: list[str]) -> str:
    if names:
        return "Not torn down: " + ", ".join(names)
    return "Every device was torn down."
