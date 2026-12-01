# SPDX-FileCopyrightText: 2025 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
The right-side content: InteractionPanel (idle / prompt / text / path) + LogPanel,
split by a boundary the operator drags (log_splitter); the log's pin button folds
it away to its header row (set_log_collapsed()).

The left side (the Run | Results tabs) is owned by PtsMainWindow. This widget
manages only the right column and the exact-once answer contract:

  - A new request first declines any unanswered one.
  - Answering clears the pending pair *before* invoking the callback.
  - cancel_pending() declines whatever is still open. Three things call it:
    RunFinished, a superseding request, and the operator's own Cancel button.
    All three answer None, and the step that asked turns that into an ERROR.

All three questions live in the one InteractionPanel, which is why there is no
stack here any more: a button prompt, a text prompt and a path prompt differ by
which row is shown under the same picture and the same message. The panel that used to sit
beside it asked specifically for a serial number - a question the framework no
longer has an opinion about, since a recipe asks it with a UserWrite step.

**The right column during a run** (gui.md §18) is decided here, from a
RunDisplay fed the run's events. On top, for the whole run, the step card
(RunHeader): the running step's name, description, state chip, times and
counts, and its results once it has them. Under it the innermost step or
sequence picture - or, when the deciding step has `graph:`, the live graph of
that stream, read from <run folder>/streams/ - and nothing when there is none
(nor for a graph in a run without a run folder). An open question with a
picture of its own owns the picture area while it is open, and the run's view
(a graph caught up) comes back when it is answered; a question without one
leaves the run's view where it is. Outside a run there is no card and the area
shows the logo - or, once a run has ended, the logo marked "TESTS PASSED" or
"TESTS FAILED", with the run's verdict counts in badges above it, until the
next run or another recipe; the run's graph is torn down when it ends.

**Looking back at a step** (gui.md §19): a click on a step's name or Result
during or after a run puts that step in the card, marked LOOKING BACK, with
its verdict, duration and results, and shows the picture it had, if any - or
the graph it had, the whole stream file drawn once. It ends when the next step starts, a
question arrives, the running step is clicked, or the operator clicks anywhere
outside the step table (gui.py watches for that). While a question is open a
click shows nothing new: the question needs the area.

**The log's header row** (gui.md §8): the LOG OUTPUT title, an icon once a
WARNING or ERROR has reached the panel (the worst one; it goes when the panel is
cleared), and one checkable button per filter group - DEBUG, INFO, WARNING,
ERROR. A
click filters the panel at once and emits `log_filter_changed`, which the GUI
saves as `[gui] log_show_<group>`; `set_log_filter()` sets the buttons from the
configuration without emitting.
"""

import time
from collections.abc import Callable
from uuid import UUID

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSplitter,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from pypts.hmi.gui.interaction_panel import InteractionPanel, run_info_text
from pypts.hmi.gui.log_panel import LEVEL_GROUPS, LogPanel
from pypts.hmi.gui.palette import get_palette
from pypts.hmi.gui.resources import RUN_FAILED_IMAGE, RUN_PASSED_IMAGE
from pypts.hmi.gui.run_display import RunDisplay
from pypts.hmi.gui.top_bar import svg_icon
from pypts.logger.log import log
from pypts.messages.common_messages import ResultType, StepOutcome
from pypts.messages.run_events import (
    RecipeLoaded,
    UserPathRequest,
    UserPromptRequest,
    UserTextRequest,
)
from pypts.stream_handler import stream_csv_path


def run_result_image(result: ResultType) -> str | None:
    """
    Which end-of-run picture a run's result gets: PASS and DONE passed,
    FAIL, ERROR and STOP failed. SKIP tested nothing, so it keeps the plain
    logo (None).
    """
    if result in (ResultType.PASS, ResultType.DONE):
        return RUN_PASSED_IMAGE
    if result in (ResultType.FAIL, ResultType.ERROR, ResultType.STOP):
        return RUN_FAILED_IMAGE
    return None


#: Side of the worst-level icon beside the LOG OUTPUT title, in pixels.
LOG_ALERT_ICON_SIZE = 14

#: The icon's tooltip, per worst level.
LOG_ALERT_TOOLTIPS = {
    "WARNING": "A warning reached the log since it was last cleared.",
    "ERROR": "An error reached the log since it was last cleared.",
}

#: The log's height when the window opens, in pixels; the boundary above it
#: can be dragged from there.
LOG_START_HEIGHT = 190

#: Qt's "no maximum" for a widget's size (QWIDGETSIZE_MAX in C++).
QWIDGETSIZE_MAX = 16777215

#: The pin button's tooltip, log shown and log pinned down (folded away).
LOG_PIN_TOOLTIP = "Pin the log down: fold it away, the header stays to bring it back."
LOG_UNPIN_TOOLTIP = "Unpin the log: bring it back at the height it had."

#: The pin icon: outlined while the log is shown, filled ({fill}) once pinned down.
_PIN_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16"'
    ' fill="none" stroke="{color}" stroke-width="1.4" stroke-linecap="round"'
    ' stroke-linejoin="round">'
    '<path d="M5 1.5h6"/>'
    '<path d="M6.5 1.5v4.5L4 9.5h8L9.5 6V1.5" fill="{fill}"/>'
    '<path d="M8 9.5v5"/>'
    "</svg>"
)


class CenterContent(QWidget):
    """Right-side column: the interaction panel + the log panel."""

    #: The operator toggled a log filter button: (group, shown).
    log_filter_changed = Signal(str, bool)

    def __init__(self) -> None:
        super().__init__()
        self._pending: tuple[object, Callable[[str | None], None]] | None = None
        # The open question's own picture. Only a question that has one takes
        # the picture area away from the run.
        self._pending_image_path: str | None = None
        # The step being looked back at (gui.md §19), None for none.
        self._reviewing: UUID | None = None
        # The run's folder, from RunStarted: where its stream files are. Kept
        # after the run for look-backs, until the next run or recipe; "" for none.
        self._run_dir = ""
        self.run_display = RunDisplay()

        self.interaction = InteractionPanel(self.run_display)
        self.interaction.response_given.connect(self._on_interaction_response)
        self.interaction.cancelled.connect(self.cancel_pending)

        log_label = QLabel("LOG OUTPUT")
        log_label.setObjectName("sectionLabel")
        self.log_panel = LogPanel()
        self.log_panel.worst_level_changed.connect(self._show_log_alert)

        #: Shows the worst level the panel received, hidden while there is none.
        self.log_alert_icon = QLabel()
        self.log_alert_icon.setObjectName("logAlertIcon")
        self.log_alert_icon.setVisible(False)

        #: Filter group -> its button, in LEVEL_GROUPS order.
        self.log_filter_buttons: dict[str, QPushButton] = {}
        log_header = QHBoxLayout()
        log_header.setContentsMargins(0, 0, 0, 0)
        log_header.setSpacing(4)
        log_header.addWidget(log_label)
        log_header.addWidget(self.log_alert_icon)
        log_header.addStretch(1)
        for group in LEVEL_GROUPS:
            log_header.addWidget(self._log_filter_button(group))

        self._dark = False
        #: The pin: folds the log away to its header row, and back
        #: (set_log_collapsed()). An icon only; checked while pinned down.
        self.log_collapse_button = QPushButton()
        self.log_collapse_button.setObjectName("logPinButton")
        self.log_collapse_button.setCheckable(True)
        self.log_collapse_button.setToolTip(LOG_PIN_TOOLTIP)
        self.log_collapse_button.toggled.connect(self.set_log_collapsed)
        self._refresh_pin_icon()
        log_header.addSpacing(8)
        log_header.addWidget(self.log_collapse_button)

        #: The header row and the panel, under the splitter handle.
        self.log_section = QWidget()
        log_column = QVBoxLayout(self.log_section)
        log_column.setContentsMargins(0, 4, 0, 0)
        log_column.setSpacing(4)
        log_column.addLayout(log_header)
        log_column.addWidget(self.log_panel, stretch=1)

        # The boundary between the picture area and the log can be dragged.
        self.log_splitter = QSplitter(Qt.Orientation.Vertical)
        self.log_splitter.setChildrenCollapsible(False)
        self.log_splitter.addWidget(self.interaction)
        self.log_splitter.addWidget(self.log_section)
        self.log_splitter.setStretchFactor(0, 1)
        self.log_splitter.setStretchFactor(1, 0)
        self.log_splitter.setSizes([LOG_START_HEIGHT * 4, LOG_START_HEIGHT])
        #: The splitter's sizes before the log was collapsed, to go back to.
        self._sizes_before_collapse: list[int] = []

        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        column.addWidget(self.log_splitter)

    def _log_filter_button(self, group: str) -> QPushButton:
        """One checkable filter button, on (its lines shown) to start with."""
        button = QPushButton(group)
        button.setObjectName("logLevelButton")
        button.setProperty("level", group)
        button.setCheckable(True)
        button.setChecked(True)
        button.setToolTip(f"Show or hide {group} lines in this panel. The log file keeps them.")

        def on_toggled(shown: bool) -> None:
            self._on_log_filter_toggled(group, shown)

        button.toggled.connect(on_toggled)
        self.log_filter_buttons[group] = button
        return button

    def set_log_collapsed(self, collapsed: bool) -> None:
        """
        Fold the log away to its header row, or bring it back at the height it
        had. The button stays in the header, so the log can always come back.
        """
        if collapsed == self.is_log_collapsed():
            return
        if collapsed:
            self._sizes_before_collapse = self.log_splitter.sizes()
            self.log_panel.setVisible(False)
            # Down to the bottom of the pane: the header row's height and no
            # more, and the picture area takes all the rest - not a gap where
            # the log was. Nothing left to drag, so the handle goes too.
            header_height = self.log_section.sizeHint().height()
            self.log_section.setMaximumHeight(header_height)
            total = sum(self._sizes_before_collapse)
            self.log_splitter.setSizes([max(total - header_height, 0), header_height])
            self.log_splitter.handle(1).setVisible(False)
            self.log_collapse_button.setToolTip(LOG_UNPIN_TOOLTIP)
        else:
            self.log_section.setMaximumHeight(QWIDGETSIZE_MAX)
            self.log_splitter.handle(1).setVisible(True)
            self.log_panel.setVisible(True)
            if self._sizes_before_collapse:
                self.log_splitter.setSizes(self._sizes_before_collapse)
            self.log_collapse_button.setToolTip(LOG_PIN_TOOLTIP)
        self.log_collapse_button.blockSignals(True)
        self.log_collapse_button.setChecked(collapsed)
        self.log_collapse_button.blockSignals(False)
        self._refresh_pin_icon()

    def _refresh_pin_icon(self) -> None:
        palette = get_palette(self._dark)
        if self.log_collapse_button.isChecked():
            fill = palette.text_muted
        else:
            fill = "none"
        svg = _PIN_SVG.format(color=palette.text_muted, fill=fill)
        self.log_collapse_button.setIcon(svg_icon(svg))

    def is_log_collapsed(self) -> bool:
        """Logical state: not Qt visibility of an unshown window."""
        return self.log_panel.isHidden()

    # --- Compatibility properties for tests ------------------------------------

    @property
    def prompt_message(self):
        return self.interaction.message_label

    @property
    def option_buttons(self):
        return self.interaction._buttons

    # --- The log's header row -------------------------------------------------

    def set_log_filter(self, shown: dict[str, bool]) -> None:
        """
        Set the filter buttons - and the panel - from the configuration.

        Args:
            shown: filter group -> whether its lines are shown. A group not
                named keeps its button as it is.

        Does not emit `log_filter_changed`: nothing changed that needs saving.
        """
        for group, is_shown in shown.items():
            button = self.log_filter_buttons[group]
            button.blockSignals(True)
            button.setChecked(is_shown)
            button.blockSignals(False)
            self.log_panel.set_group_shown(group, is_shown)

    def _on_log_filter_toggled(self, group: str, shown: bool) -> None:
        self.log_panel.set_group_shown(group, shown)
        self.log_filter_changed.emit(group, shown)

    def _show_log_alert(self, level: str) -> None:
        """The panel's worst level changed: show its icon, or none once cleared."""
        if level == "ERROR":
            standard_icon = QStyle.StandardPixmap.SP_MessageBoxCritical
        elif level == "WARNING":
            standard_icon = QStyle.StandardPixmap.SP_MessageBoxWarning
        else:
            self.log_alert_icon.clear()
            self.log_alert_icon.setToolTip("")
            self.log_alert_icon.setVisible(False)
            return
        icon = self.style().standardIcon(standard_icon)
        self.log_alert_icon.setPixmap(icon.pixmap(LOG_ALERT_ICON_SIZE, LOG_ALERT_ICON_SIZE))
        self.log_alert_icon.setToolTip(LOG_ALERT_TOOLTIPS[level])
        self.log_alert_icon.setVisible(True)

    # --- Dark mode -------------------------------------------------------------

    def set_dark(self, dark: bool) -> None:
        self._dark = dark
        self.interaction.set_dark(dark)
        self.log_panel.set_dark(dark)
        self._refresh_pin_icon()

    # --- The questions ---------------------------------------------------------

    def show_prompt(
        self, request: UserPromptRequest, answer: Callable[[str | None], None]
    ) -> None:
        self.cancel_pending()
        self._pending = (request.request_id, answer)
        self.interaction.set_prompt(
            request.message,
            [{"label": opt, "value": opt} for opt in request.options],
            request.image_path,
        )
        self._question_shown(request.image_path)

    def show_text_request(
        self, request: UserTextRequest, answer: Callable[[str | None], None]
    ) -> None:
        """The free-text question. Same contract as show_prompt(), same panel."""
        self.cancel_pending()
        self._pending = (request.request_id, answer)
        self.interaction.set_text_prompt(request.message, request.image_path)
        self._question_shown(request.image_path)

    def show_path_request(
        self, request: UserPathRequest, answer: Callable[[str | None], None]
    ) -> None:
        """The file-or-folder question. Same contract as show_prompt(), same panel."""
        self.cancel_pending()
        self._pending = (request.request_id, answer)
        self.interaction.set_path_prompt(request.message, request.select, request.image_path)
        self._question_shown(request.image_path)

    def _question_shown(self, image_path: str | None) -> None:
        """
        A question without a picture of its own puts the run's view back over
        the logo the panel drew for it - the operator keeps seeing the run.
        A question also ends a look back at a step: it needs the operator.
        """
        self._end_review()
        self._pending_image_path = image_path
        self._show_run_view()

    def show_idle(self) -> None:
        self.interaction.set_idle()

    # --- Looking back at a step ------------------------------------------------

    def review_step(self, step_id: UUID) -> None:
        """
        A click on a step row: show the picture that step had, or its card.

        Nothing before the first run since the recipe was loaded, nothing while a
        question is open, and the step running now is simply the live view.
        """
        if self._pending is not None:
            log.debug("Step %s clicked: a question is open, nothing to look back at.", step_id)
            return
        review = self.run_display.review(step_id)
        if review is None:
            log.debug("Step %s clicked: no run to look back at.", step_id)
            return
        if self.run_display.running and self.run_display.is_running_step(step_id):
            log.debug("Step %s clicked: it is the running step, the live view.", step_id)
            self.close_review()
            return
        log.debug("Looking back at step '%s' (%s).", review.step.step_name, review.state)
        self._reviewing = step_id
        graph_path = None
        if review.graph and self._run_dir:
            graph_path = stream_csv_path(self._run_dir, review.graph)
        self.interaction.show_review(review, graph_path)

    def is_reviewing(self) -> bool:
        return self._reviewing is not None

    def close_review(self) -> None:
        """
        Back to the live view during a run, to the end-of-run picture after one.
        Nothing to do when no step is being looked at.
        """
        if self._reviewing is None:
            return
        self._end_review()
        if self.run_display.running:
            self._show_run_view()
        else:
            self.show_idle()

    def _end_review(self) -> None:
        """
        Forget the step looked at; the header follows the run again, or goes
        when there is none. The caller repaints the picture area.
        """
        self._reviewing = None
        if self.run_display.running:
            self.interaction.show_live_header()
        else:
            self.interaction.hide_header()

    # --- The picture area during a run -----------------------------------------

    def set_recipe(self, recipe: RecipeLoaded | None) -> None:
        """The recipe whose pictures the run will show; None when unloaded."""
        self.run_display.set_recipe(recipe)
        self._end_review()
        # The last run's streams belonged to the recipe it ran.
        if self.interaction.is_showing_graph():
            self.show_idle()
        self.interaction.stream_graph.forget_run()
        self._run_dir = ""
        self.interaction.run_header.stop()
        # The last run's verdict belonged to the recipe it ran.
        self.interaction.set_run_result(None)

    def run_started(self, run_dir: str) -> None:
        """`run_dir` is RunStarted.run_dir: the run's folder, "" when it has none."""
        self._run_dir = run_dir
        self.interaction.stream_graph.forget_run()
        self.interaction.set_run_result(None)
        self.run_display.run_started(time.monotonic())
        self._end_review()
        self.interaction.run_header.start()
        self._show_run_view()

    def run_finished(self, result: ResultType, recipe_name: str) -> None:
        """
        Back to the logo, marked with how the run ended, with the run's recipe,
        run time and counts above it, and no header: the run's pictures and
        graph belong to the run. Its steps can still be looked back at.
        """
        run_time = time.monotonic() - self.run_display.run_started_at
        # The graph goes, and its stream files are let go of: the run is over.
        self.interaction.stream_graph.forget_run()
        self.run_display.run_finished()
        self._end_review()
        self.interaction.run_header.stop()
        self.cancel_pending()
        self.show_idle()
        self.interaction.set_run_result(
            run_result_image(result),
            dict(self.run_display.counts),
            run_info_text(recipe_name, run_time),
        )

    def sequence_started(self, sequence_name: str) -> None:
        self.run_display.sequence_started(sequence_name)
        self._show_run_view()

    def sequence_finished(self, sequence_name: str) -> None:
        self.run_display.sequence_finished(sequence_name)
        self._show_run_view()

    def step_started(self, step_id: UUID) -> None:
        # The next step: the live view comes back (gui.md §19).
        self._end_review()
        self.run_display.step_started(step_id, time.monotonic())
        self._show_run_view()

    def step_finished(self, outcome: StepOutcome) -> None:
        self.run_display.step_finished(outcome, time.monotonic())
        self._show_run_view()

    def _show_run_view(self) -> None:
        """
        The header on the running step, and the run's picture or graph under
        it - no picture area when none applies, nor for a graph in a run
        without a run folder. A question with a picture keeps the picture
        area, and a step looked back at keeps both.
        """
        if not self.run_display.running:
            return
        if self._reviewing is not None:
            return
        self.interaction.run_header.refresh()
        if self._pending is not None and self._pending_image_path:
            return
        graph = self.run_display.graph
        if graph:
            if self._run_dir:
                self.interaction.show_graph(graph, stream_csv_path(self._run_dir, graph))
            else:
                # No run folder: no stream file to wait for (gui.md §18).
                self.interaction.show_no_picture()
            return
        image_path = self.run_display.image_path
        if image_path:
            self.interaction.set_image(image_path)
        else:
            # The step card above says it all: no picture area at all.
            self.interaction.show_no_picture()

    def cancel_pending(self) -> None:
        """Decline whatever question is still open. Idempotent."""
        if self._pending is not None:
            self._answer(None)

    def _on_interaction_response(self, value: str) -> None:
        self._answer(value)

    def _answer(self, value: str | None) -> None:
        """The exactly-once gate: clear first, then call, then back to idle."""
        if self._pending is None:
            return
        _request_id, answer = self._pending
        self._pending = None
        self._pending_image_path = None
        answer(value)
        self.interaction.set_idle()
        self._show_run_view()
