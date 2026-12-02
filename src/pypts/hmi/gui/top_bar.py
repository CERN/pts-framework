# SPDX-FileCopyrightText: 2025 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
The TopBar content: the run controls.

A pure view in the assembler shape (gui.md section 6): callbacks in through
the constructor, update methods out, no protocol knowledge. The enable/disable
lifecycle is the old toolbar's state machine made event-driven - every
transition is caused by a message CORE sent, never by waiting for one
(gui.md section 5.4), so nothing here ever blocks.
"""

from collections.abc import Callable

from PySide6.QtCore import QByteArray, QEvent, QPoint, QSize, Qt
from PySide6.QtGui import QHelpEvent, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QFileDialog,
    QLabel,
    QSizePolicy,
    QToolBar,
    QToolButton,
    QToolTip,
    QWidget,
)

from pypts.hmi.gui.palette import get_palette
from pypts.messages.run_events import RecipeLoaded

_FOLDER_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16"'
    ' fill="none" stroke="{color}" stroke-width="1.5" stroke-linejoin="round">'
    '<path d="M2 12V5a1 1 0 011-1h3.5l1.5 1.5H13a1 1 0 011 1V12a1 1 0 01-1 1H3a1 1 0 01-1-1z"/>'
    "</svg>"
)
_CROSS_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16"'
    ' fill="none" stroke="{color}" stroke-width="1.5" stroke-linecap="round">'
    '<path d="M4.5 4.5l7 7M11.5 4.5l-7 7"/>'
    "</svg>"
)
_MAGNIFIER_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16"'
    ' fill="none" stroke="{color}" stroke-width="1.5" stroke-linecap="round">'
    '<circle cx="6.5" cy="6.5" r="4.5"/>'
    '<path d="M10 10l4.5 4.5"/>'
    "</svg>"
)
_REPORT_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16"'
    ' fill="none" stroke="{color}" stroke-width="1.5" stroke-linecap="round"'
    ' stroke-linejoin="round">'
    '<path d="M9.5 1.5H4a1 1 0 00-1 1v11a1 1 0 001 1h8a1 1 0 001-1V5z"/>'
    '<path d="M9.5 1.5V5H13"/>'
    '<path d="M5.5 8.5h5M5.5 11h5"/>'
    "</svg>"
)
#: A folder with lines in it: the report folder, not Open's empty folder.
_REPORT_FOLDER_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16"'
    ' fill="none" stroke="{color}" stroke-width="1.5" stroke-linecap="round"'
    ' stroke-linejoin="round">'
    '<path d="M2 12V5a1 1 0 011-1h3.5l1.5 1.5H13a1 1 0 011 1V12a1 1 0 01-1 1H3a1 1 0 01-1-1z"/>'
    '<path d="M5 8.5h6M5 10.5h4"/>'
    "</svg>"
)
_PLAY_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16"'
    ' fill="{color}"><polygon points="4,2 14,8 4,14"/></svg>'
)
_STOP_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16"'
    ' fill="{color}"><rect x="3" y="3" width="10" height="10" rx="1.5"/></svg>'
)
#: The small words under each toolbar icon. Start reads RESUME_LABEL while a
#: run is paused or pausing.
OPEN_LABEL = "Open"
UNLOAD_LABEL = "Close"
PREVIEW_LABEL = "Recipe"
START_LABEL = "Start"
RESUME_LABEL = "Resume"
PAUSE_LABEL = "Pause"
STOP_LABEL = "Stop"
END_RUN_LABEL = "End run"
REPORT_LABEL = "Report"
REPORT_FOLDER_LABEL = "Folder"

#: In the bar's right corner while engineering mode is on.
ENGINEERING_BANNER_TEXT = "With great engineering mode comes great responsibility"

#: End run: a square inside a circle - the run as a whole stops here.
_END_RUN_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16"'
    ' fill="none" stroke="{color}" stroke-width="1.5">'
    '<circle cx="8" cy="8" r="6.25"/>'
    '<rect x="5.5" y="5.5" width="5" height="5" rx="0.5" fill="{color}"/></svg>'
)

_PAUSE_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16"'
    ' fill="{color}"><rect x="3" y="2" width="4" height="12" rx="1"/>'
    '<rect x="9" y="2" width="4" height="12" rx="1"/></svg>'
)


def svg_icon(svg_str: str, size: int = 16) -> QIcon:
    """An icon drawn from SVG text - the toolbar's, and the Recipe Editor v2's."""
    renderer = QSvgRenderer(QByteArray(svg_str.encode()))
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter)
    painter.end()
    return QIcon(pixmap)


def describe(widget: QWidget, title: str, detail: str) -> None:
    """
    One description, in the two places it has to be.

    The tooltip is rich text so the action name reads as a heading above what it
    does; `accessibleName`/`accessibleDescription` carry the same words in plain
    text, which is what a screen reader announces. Setting one without the other
    means a sighted operator and an assisted one are told different things.
    """
    widget.setToolTip(f"<b>{title}</b><br>{detail}")
    widget.setAccessibleName(title)
    widget.setAccessibleDescription(detail)


def _labelled_button(label: str) -> QToolButton:
    """A toolbar button: its icon, and `label` in small type under it."""
    button = QToolButton()
    button.setAutoRaise(True)
    button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
    button.setIconSize(QSize(16, 16))
    button.setText(label)
    return button


class TopBarContent(QToolBar):
    """
    Open / Close / Recipe / Start / Pause / Stop / End run / Report, each icon
    labelled. A native QToolBar. There is no sequence chooser: Start runs the
    sequence the GUI shows - the recipe's main one. End run is there only in
    engineering mode.
    """

    def __init__(
        self,
        on_open: Callable[[str], None],
        on_start: Callable[[], None],
        on_stop: Callable[[], None],
        on_pause: Callable[[], None],
        on_open_report: Callable[[], None],
        on_open_report_folder: Callable[[], None] = lambda: None,
        on_preview: Callable[[], None] = lambda: None,
        on_unload: Callable[[], None] = lambda: None,
        on_end_run: Callable[[], None] = lambda: None,
    ) -> None:
        super().__init__()
        self.setMovable(False)
        self.setObjectName("PtsToolBar")
        self.setIconSize(QSize(16, 16))

        self._on_open = on_open
        self._on_start = on_start
        self._on_stop = on_stop
        self._on_pause = on_pause
        self._on_open_report = on_open_report
        self._on_open_report_folder = on_open_report_folder
        self._on_preview = on_preview
        self._on_unload = on_unload
        self._on_end_run = on_end_run
        self._dark = False
        #: Whether an engineering run is open - from its RunStarted to its
        #: RunFinished. End run is enabled while it is and no pass is running.
        self._run_open = False
        self._running = False
        #: Whether CORE holds a recipe: from RecipeLoaded to RecipeUnloaded.
        self._recipe_loaded = False
        self._metadata: dict[str, str] = {}
        #: Rendering only: whether the run is paused or pausing, so Start reads
        #: Resume and Pause is greyed. The GUI owns the pause state and sets
        #: this through set_paused().
        self._shows_resume = False

        self.open_button = _labelled_button(OPEN_LABEL)
        self.open_button.clicked.connect(self.choose_recipe_file)

        # Unload the recipe: back to the window as it opened, with a fresh run
        # log. Greyed while there is nothing loaded and while a run is on.
        self.unload_button = _labelled_button(UNLOAD_LABEL)
        self.unload_button.clicked.connect(lambda _checked=False: self._on_unload())

        # The whole loaded recipe, read-only. Allowed during a run too: looking
        # changes nothing. Greyed until there is a recipe to look at.
        self.preview_button = _labelled_button(PREVIEW_LABEL)
        self.preview_button.clicked.connect(lambda _checked=False: self._on_preview())

        self.start_button = _labelled_button(START_LABEL)
        self.start_button.clicked.connect(lambda _checked=False: self._on_start())

        self.pause_button = _labelled_button(PAUSE_LABEL)
        self.pause_button.clicked.connect(self._on_pause)

        self.stop_button = _labelled_button(STOP_LABEL)
        self.stop_button.clicked.connect(self._on_stop)

        # Close the open engineering run: its teardown, its devices, its
        # report. Shown only in engineering mode; enabled between passes.
        self.end_run_button = _labelled_button(END_RUN_LABEL)
        self.end_run_button.clicked.connect(lambda _checked=False: self._on_end_run())

        # Beside Stop: the report of the run just ended is what is wanted next.
        self.report_button = _labelled_button(REPORT_LABEL)
        self.report_button.clicked.connect(self._on_open_report)
        # Greyed until a run's report is on disk (set_report_available()).
        self.report_button.setEnabled(False)

        # Beside Report: the folder holding the report, the CSV and the run log -
        # the reports root before there is one. Never greyed: old runs are
        # always there to browse.
        self.report_folder_button = _labelled_button(REPORT_FOLDER_LABEL)
        self.report_folder_button.clicked.connect(
            lambda _checked=False: self._on_open_report_folder()
        )

        # What the run has learned about the unit on the bench: the globals the
        # recipe named in `report_metadata`, most often its serial number. Empty
        # and invisible until a run sets one, so a recipe that names none costs
        # no space in the bar.
        self.metadata_label = QLabel("")
        self.metadata_label.setObjectName("runMetadataLabel")

        # The right corner while engineering mode is on: a run may leave steps
        # out, and the operator should not be able to miss it.
        self.engineering_label = QLabel(ENGINEERING_BANNER_TEXT)
        self.engineering_label.setObjectName("engineeringBanner")

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        self.addWidget(self.open_button)
        self.addWidget(self.unload_button)
        self.addWidget(self.preview_button)
        self.addWidget(self.start_button)
        self.addWidget(self.pause_button)
        self.addWidget(self.stop_button)
        # addWidget() returns the action that shows it: a widget in a
        # QToolBar is hidden through its action, not through the widget.
        self.end_run_action = self.addWidget(self.end_run_button)
        self.end_run_action.setVisible(False)
        self.addWidget(self.report_button)
        self.addWidget(self.report_folder_button)
        self.addWidget(spacer)
        # Shown and hidden through their actions, like End run: a widget hidden
        # before it is added is never laid out by the toolbar.
        self.metadata_action = self.addWidget(self.metadata_label)
        self.metadata_action.setVisible(False)
        self.engineering_banner_action = self.addWidget(self.engineering_label)
        self.engineering_banner_action.setVisible(False)

        self.unload_button.setEnabled(False)
        self.preview_button.setEnabled(False)
        self.start_button.setEnabled(False)
        self.pause_button.setEnabled(False)
        self.stop_button.setEnabled(False)
        self.end_run_button.setEnabled(False)

        self._refresh_controls()

    def set_dark(self, dark: bool) -> None:
        self._dark = dark
        self._refresh_controls()

    def set_engineering_mode(self, on: bool) -> None:
        """Show ENGINEERING_BANNER_TEXT in the right corner and End run, or hide them."""
        self.engineering_banner_action.setVisible(on)
        self.end_run_action.setVisible(on)

    def set_run_open(self, run_open: bool) -> None:
        """An engineering run is open, or no longer: End run follows, between passes."""
        self._run_open = run_open
        self._refresh_end_run()

    def _refresh_end_run(self) -> None:
        self.end_run_button.setEnabled(self._run_open and not self._running)
        self._refresh_controls()

    def _refresh_controls(self) -> None:
        """Icons and descriptions both depend on the state, so they move together."""
        self._refresh_icons()
        self._refresh_descriptions()

    def _refresh_icons(self) -> None:
        palette = get_palette(self._dark)
        icon_color = palette.accent_text if self._dark else palette.toolbutton
        disabled = palette.icon_disabled
        open_color = icon_color if self.open_button.isEnabled() else disabled
        self.open_button.setIcon(svg_icon(_FOLDER_SVG.format(color=open_color)))
        unload_color = icon_color if self.unload_button.isEnabled() else disabled
        self.unload_button.setIcon(svg_icon(_CROSS_SVG.format(color=unload_color)))
        preview_color = icon_color if self.preview_button.isEnabled() else disabled
        self.preview_button.setIcon(svg_icon(_MAGNIFIER_SVG.format(color=preview_color)))
        can_start = self.start_button.isEnabled()
        can_pause = self.pause_button.isEnabled()
        can_stop = self.stop_button.isEnabled()
        can_end_run = self.end_run_button.isEnabled()
        self.start_button.setIcon(
            svg_icon(_PLAY_SVG.format(color=palette.icon_start if can_start else disabled))
        )
        self.pause_button.setIcon(
            svg_icon(_PAUSE_SVG.format(color=palette.icon_pause if can_pause else disabled))
        )
        self.stop_button.setIcon(
            svg_icon(_STOP_SVG.format(color=palette.icon_stop if can_stop else disabled))
        )
        self.end_run_button.setIcon(
            svg_icon(_END_RUN_SVG.format(color=palette.icon_stop if can_end_run else disabled))
        )
        report_color = icon_color if self.report_button.isEnabled() else disabled
        self.report_button.setIcon(svg_icon(_REPORT_SVG.format(color=report_color)))
        self.report_folder_button.setIcon(
            svg_icon(_REPORT_FOLDER_SVG.format(color=icon_color))
        )

    def _refresh_descriptions(self) -> None:
        """
        What each control does, or why it cannot be used right now.

        The disabled wording is the point of this being state-driven: a greyed
        button that does not say why is the thing an operator files a bug about.
        """
        describe(
            self.open_button,
            "Open recipe",
            "Choose a YAML recipe file to load."
            if self.open_button.isEnabled()
            else "Not while a run is in progress - stop the run first.",
        )
        if self.unload_button.isEnabled():
            unload_detail = (
                "Close the loaded recipe and clear the window. "
                "The run log carries on in a new file."
            )
        elif self._running:
            unload_detail = "Not while a run is in progress - stop the run first."
        else:
            unload_detail = "No recipe is loaded."
        describe(self.unload_button, "Unload recipe", unload_detail)
        describe(
            self.preview_button,
            "Preview recipe",
            "Show the whole loaded recipe file. Click anywhere outside it to close it."
            if self.preview_button.isEnabled()
            else "Open a recipe first.",
        )
        if self._running and self._shows_resume:
            self.start_button.setText(RESUME_LABEL)
            describe(self.start_button, "Resume", "Continue the run.")
        elif self.start_button.isEnabled():
            self.start_button.setText(START_LABEL)
            describe(self.start_button, "Start", "Run the recipe from its first step.")
        else:
            self.start_button.setText(START_LABEL)
            describe(self.start_button, "Start", self._why_no_start())
        if self._running and self._shows_resume:
            describe(self.pause_button, "Pause", "The run is paused - Start resumes it.")
        elif not self.pause_button.isEnabled():
            describe(self.pause_button, "Pause", "Nothing is running.")
        else:
            describe(
                self.pause_button,
                "Pause",
                "Hold the run once the current step has finished. "
                "Teardown steps always run to the end.",
            )
        describe(
            self.stop_button,
            "Stop",
            "Abort the running sequence. The application stays open."
            if self.stop_button.isEnabled()
            else "Nothing is running.",
        )
        if self.end_run_button.isEnabled():
            end_run_detail = (
                "Close the open engineering run: its teardown steps run, the devices "
                "close and the final report is written."
            )
        elif self._run_open:
            end_run_detail = "Not while steps are running - the run can end once they have."
        else:
            end_run_detail = "No engineering run is open."
        describe(self.end_run_button, "End run", end_run_detail)
        describe(
            self.report_button,
            "Open report",
            "Open this run's HTML report in the browser."
            if self.report_button.isEnabled()
            else "No report yet - one is written when a run ends.",
        )
        describe(
            self.report_folder_button,
            "Open report folder",
            "Open the last run's folder: its report, CSV and run log. Before there is "
            "one, opens the folder holding every report.",
        )

    def _why_no_start(self) -> str:
        if self._running:
            return "A run is already in progress."
        return "Open a recipe first."

    def event(self, incoming: QEvent) -> bool:
        """
        Answer tooltip requests on a disabled button's behalf.

        Qt shows no tooltip for a disabled widget - a disabled widget receives no
        mouse events at all - and here the disabled tooltips are the ones worth
        reading ("Open a recipe first"). The event falls through to the toolbar
        instead, so the toolbar finds the child under the cursor and shows its
        text. An *enabled* child handles its own tooltip and this never sees it.
        """
        if incoming.type() == QEvent.Type.ToolTip and isinstance(incoming, QHelpEvent):
            text = self.tooltip_at(incoming.pos())
            if text:
                QToolTip.showText(incoming.globalPos(), text, self)
                return True
        return super().event(incoming)

    def tooltip_at(self, position: QPoint) -> str:
        """
        The description of whatever control is at `position`, or "" if there is
        nothing there to describe.

        Split out of `event()` because `event()` cannot be asserted on: the base
        implementation accepts a ToolTip event whatever happens, so its return
        value says nothing about which branch ran.
        """
        child = self.childAt(position)
        if child is None:
            return ""
        return child.toolTip()

    def set_paused(self, paused: bool) -> None:
        """
        Paused, or pausing: Pause greys out and Start lights up to resume. Only
        the GUI calls this - it owns the pause state, and resets it on RunStarted
        and RunFinished as well. Outside a run it only records the flag: the
        buttons then belong to show_recipe_loaded() and show_run_finished().
        """
        self._shows_resume = paused
        if self._running:
            self.start_button.setEnabled(paused)
            self.pause_button.setEnabled(not paused)
        self._refresh_controls()

    def choose_recipe_file(self) -> None:
        """The Open button: a file dialog, then the recipe path to the assembler."""
        path, _selected_filter = QFileDialog.getOpenFileName(
            self, "Open Recipe", "", "Recipes (*.yml *.yaml);;All Files (*)"
        )
        if path:
            self._on_open(path)

    def set_preview_available(self, available: bool) -> None:
        """Whether there is recipe text to preview - the GUI knows, from the file."""
        self.preview_button.setEnabled(available)
        self._refresh_controls()

    def set_report_available(self, available: bool) -> None:
        """Whether the last run's HTML report is on disk - from ReportReady."""
        self.report_button.setEnabled(available)
        self._refresh_controls()

    # --- State transitions, each caused by a message ---------------------------

    def show_run_metadata(self, values: tuple[tuple[str, str], ...]) -> None:
        """Show the run's metadata beside the report button."""
        self._metadata.update(dict(values))
        shown = " | ".join(f"{name}: {value}" for name, value in self._metadata.items())
        self.metadata_label.setText(shown)
        self.metadata_action.setVisible(bool(shown))

    def clear_run_metadata(self) -> None:
        """A new recipe describes a different unit, so the old one stops showing."""
        self._metadata = {}
        self.metadata_label.setText("")
        self.metadata_action.setVisible(False)

    def show_recipe_loaded(self, event: RecipeLoaded) -> None:
        """A recipe is in: allow starting and unloading."""
        self._recipe_loaded = True
        self.unload_button.setEnabled(True)
        self.clear_run_metadata()
        self.start_button.setEnabled(True)
        self.pause_button.setEnabled(False)
        self.stop_button.setEnabled(False)
        self._refresh_controls()

    def show_run_started(self) -> None:
        """A run is on: nothing may change under it, only pausing and stopping are left."""
        self._running = True
        self.open_button.setEnabled(False)
        self.unload_button.setEnabled(False)
        self.start_button.setEnabled(False)
        self.pause_button.setEnabled(True)
        self.stop_button.setEnabled(True)
        self._refresh_end_run()

    def show_run_finished(self) -> None:
        """
        The run - or a pass of an engineering run - answered: however it went,
        the operator has the controls back. Between passes Open and Close end
        the run first (the GUI sees to that).
        """
        self._running = False
        self.open_button.setEnabled(True)
        self.unload_button.setEnabled(self._recipe_loaded)
        self.start_button.setEnabled(True)
        self.pause_button.setEnabled(False)
        self.stop_button.setEnabled(False)
        self._refresh_end_run()

    def show_run_ending(self) -> None:
        """An engineering run is closing: its teardown runs straight through, nothing to press."""
        self._running = True
        self.open_button.setEnabled(False)
        self.unload_button.setEnabled(False)
        self.start_button.setEnabled(False)
        self.pause_button.setEnabled(False)
        self.stop_button.setEnabled(False)
        self._refresh_end_run()

    def show_recipe_unloaded(self) -> None:
        """No recipe any more: the controls go back to how the window opened."""
        self._recipe_loaded = False
        self.clear_run_metadata()
        self.unload_button.setEnabled(False)
        self.preview_button.setEnabled(False)
        self.start_button.setEnabled(False)
        self.pause_button.setEnabled(False)
        self.stop_button.setEnabled(False)
        self._refresh_controls()
