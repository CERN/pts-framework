# SPDX-FileCopyrightText: 2026 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from pypts.hmi.gui.palette import UNKNOWN_VERDICT, get_palette
from pypts.hmi.gui.resources import (
    RUN_FAILED_IMAGE,
    RUN_PASSED_IMAGE,
    load_cern_logo_pixmap,
    load_no_image_pixmap,
    load_run_result_pixmap,
    make_placeholder_pixmap,
)
from pypts.hmi.gui.run_display import RunDisplay, StepReview
from pypts.hmi.gui.run_header import RunHeader, elapsed_text
from pypts.hmi.gui.stream_graph import StreamGraph
from pypts.hmi.gui.summary_panel import SummaryBadge
from pypts.messages.common_messages import ResultType

#: The verdicts counted above the end-of-run logo, after TOTAL. STOP is left
#: out: a stopped run says so on its logo.
END_OF_RUN_COUNTS = (
    ResultType.PASS,
    ResultType.DONE,
    ResultType.SKIP,
    ResultType.FAIL,
    ResultType.ERROR,
)

def run_info_text(recipe_name: str, seconds: float) -> str:
    """The lines above the end-of-run badges: the recipe and how long the run took."""
    return f"Recipe: {recipe_name}\nRun time: {elapsed_text(seconds)}"


#: The button every prompt carries beyond the recipe's own options, so the
#: operator is never trapped in front of a question they cannot answer. It is
#: not one of the options: it emits `cancelled`, not `response_given`, so a
#: recipe that happens to offer its own "Cancel" option keeps it distinct.
CANCEL_LABEL = "Cancel"

#: The path page's button that opens the operating system's file or folder chooser.
BROWSE_LABEL = "Browse..."

#: What a UserPathRequest's `select` may say - the same two words the step uses.
SELECT_FILE = "file"
SELECT_FOLDER = "folder"


def missing_image_text(image_path: str) -> str:
    """
    What the operator reads under "No image available": why the picture is
    not there, and what to do about it. The path is already absolute - the
    recipe's relative `image_path` was resolved against its own folder at load.
    """
    if not os.path.exists(image_path):
        return (
            f"This picture could not be found:\n{image_path}\n"
            "Check image_path in the recipe. A relative path is read from the "
            "recipe's own folder, so the file must be there under exactly that name."
        )
    return (
        f"This file could not be shown as a picture:\n{image_path}\n"
        "Check that image_path in the recipe points to a picture (PNG or JPG), "
        "and that the file is not damaged."
    )


def path_problem(text: str, select: str) -> str:
    """
    Why `text` cannot answer a path question, in the operator's words - or ""
    when it can.

    `select` is "file" or "folder". A relative path is checked against this
    process's working directory, which is also what the answer is resolved
    against before it is sent, so the check and the answer agree.
    """
    text = text.strip()
    if select == SELECT_FOLDER:
        wanted = "folder"
    else:
        wanted = "file"
    if not text:
        return f"Type the path of a {wanted}, or use {BROWSE_LABEL}"
    path = Path(text)
    if not path.exists():
        return f"No such {wanted}."
    if select == SELECT_FOLDER and not path.is_dir():
        return "That is a file - a folder is asked for."
    if select != SELECT_FOLDER and not path.is_file():
        return "That is a folder - a file is asked for."
    return ""


class InteractionPanel(QWidget):
    response_given = Signal(str)
    cancelled = Signal()

    def __init__(self, display: RunDisplay | None = None, parent=None):
        super().__init__(parent)
        self._dark = False
        self._logo_pixmap = load_cern_logo_pixmap(get_palette(False).logo_tint)
        self._no_image_pixmap = load_no_image_pixmap()
        self._run_passed_pixmap = load_run_result_pixmap(RUN_PASSED_IMAGE)
        self._run_failed_pixmap = load_run_result_pixmap(RUN_FAILED_IMAGE)
        # What the idle picture says about the last run: None (the plain logo),
        # RUN_PASSED_IMAGE or RUN_FAILED_IMAGE. Set by set_run_result().
        self._run_result_image: str | None = None
        # The last run's verdict counts, shown above its logo; None outside
        # that time. Set by set_run_result().
        self._run_counts: dict[ResultType, int] | None = None
        # The last run's recipe and run time, shown above its badges; "" outside
        # that time. Set by set_run_result().
        self._run_info = ""
        self._selected_button_index = -1
        self._current_image_path: str | None = None
        self._mode = "idle"

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self._frame = QFrame()
        self._frame.setObjectName("interactionFrame")
        self._frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        layout.addWidget(self._frame)

        self._inner = QVBoxLayout(self._frame)
        self._inner.setContentsMargins(16, 16, 16, 16)
        self._inner.setSpacing(12)

        # The header: the running step - or the one looked back at - above
        # everything else, for the whole run (gui.md §18, §19). Hidden outside one.
        if display is None:
            display = RunDisplay()
        self.run_header = RunHeader(display)
        self.run_header.setVisible(False)
        self._inner.addWidget(self.run_header)

        # Above the end-of-run badges, on the left: the run's recipe and run
        # time (run_info_text()). Shown exactly with the badges.
        self.run_info_label = QLabel()
        self.run_info_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.run_info_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.run_info_label.setVisible(False)
        self._inner.addWidget(self.run_info_label)

        # Above the end-of-run logo: TOTAL and the END_OF_RUN_COUNTS, as the
        # Summary tab draws them. Shown exactly while that logo is on screen.
        self.run_counts_row = QWidget()
        counts_layout = QHBoxLayout(self.run_counts_row)
        counts_layout.setContentsMargins(0, 0, 0, 0)
        counts_layout.setSpacing(8)
        self.total_badge = SummaryBadge("TOTAL")
        counts_layout.addWidget(self.total_badge)
        self.count_badges: dict[ResultType, SummaryBadge] = {}
        for result_type in END_OF_RUN_COUNTS:
            badge = SummaryBadge(result_type.name)
            self.count_badges[result_type] = badge
            counts_layout.addWidget(badge)
        counts_layout.addStretch()
        self.run_counts_row.setVisible(False)
        self._inner.addWidget(self.run_counts_row)

        # The picture area: the picture, the logo, or "No image available".
        # During a run it is hidden when no picture applies - the step card
        # above says everything (gui.md §18); show_no_picture().
        self.image_label = QLabel()
        self.image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image_label.setMinimumHeight(220)
        self._inner.addWidget(self.image_label, stretch=1)

        # The graph takes the picture area's place while a step with `graph:`
        # runs, or when one is looked back at (gui.md §18, §19). Hidden otherwise:
        # every way of showing a picture, or none, stops and hides it.
        self.stream_graph = StreamGraph()
        self.stream_graph.setMinimumHeight(220)
        self.stream_graph.setVisible(False)
        self._inner.addWidget(self.stream_graph, stretch=1)

        # Under "No image available": why, and what to do (gui.md §18). The
        # path can be selected, so it can be copied into a file browser.
        self.missing_image_label = QLabel()
        self.missing_image_label.setWordWrap(True)
        self.missing_image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.missing_image_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.missing_image_label.setVisible(False)
        self._inner.addWidget(self.missing_image_label)

        self.message_label = QLabel()
        self.message_label.setWordWrap(True)
        self.message_label.setVisible(False)
        self._inner.addWidget(self.message_label)

        self._button_row = QWidget()
        self._button_layout = QHBoxLayout(self._button_row)
        self._button_layout.setContentsMargins(0, 0, 0, 0)
        self._button_layout.setSpacing(8)
        self._button_layout.addStretch()
        self._button_row.setVisible(False)
        self._inner.addWidget(self._button_row)

        self._buttons: list[QPushButton] = []

        # The text row is the free-text half of the panel, used by set_text_prompt()
        # instead of the button row. It is built once and hidden, the way the button
        # row is, so a prompt only ever toggles visibility.
        self._text_row = QWidget()
        text_layout = QHBoxLayout(self._text_row)
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.setSpacing(8)
        self.text_input = QLineEdit()
        self.text_input.setMaximumWidth(360)
        self.text_input.textChanged.connect(self._refresh_text_ok_enabled)
        self.text_input.returnPressed.connect(self._text_accepted)
        self.text_ok_button = QPushButton("OK")
        self.text_ok_button.setObjectName("primaryBtn")
        self.text_ok_button.clicked.connect(self._text_accepted)
        self.text_cancel_button = QPushButton(CANCEL_LABEL)
        self.text_cancel_button.setObjectName("stopBtn")
        self.text_cancel_button.clicked.connect(self.cancelled.emit)
        text_layout.addStretch()
        text_layout.addWidget(self.text_input)
        text_layout.addWidget(self.text_ok_button)
        text_layout.addWidget(self.text_cancel_button)
        text_layout.addStretch()
        self._text_row.setVisible(False)
        self._inner.addWidget(self._text_row)

        # The path page is the third question, used by set_path_prompt(): a field
        # the path lands in, Browse beside it, a hint under it saying why OK is
        # disabled, and OK + Cancel on a row of their own. Built once and hidden,
        # like the other two rows.
        self._path_select = SELECT_FILE
        self._path_page = QWidget()
        path_layout = QVBoxLayout(self._path_page)
        path_layout.setContentsMargins(0, 0, 0, 0)
        path_layout.setSpacing(6)

        path_field_row = QHBoxLayout()
        path_field_row.setSpacing(8)
        self.path_input = QLineEdit()
        self.path_input.textChanged.connect(self._refresh_path_ok_enabled)
        self.path_input.returnPressed.connect(self._path_accepted)
        self.path_browse_button = QPushButton(BROWSE_LABEL)
        self.path_browse_button.clicked.connect(self._browse_for_path)
        path_field_row.addWidget(self.path_input, stretch=1)
        path_field_row.addWidget(self.path_browse_button)
        path_layout.addLayout(path_field_row)

        self.path_hint_label = QLabel()
        self.path_hint_label.setWordWrap(True)
        path_layout.addWidget(self.path_hint_label)

        path_button_row = QHBoxLayout()
        path_button_row.setSpacing(8)
        self.path_ok_button = QPushButton("OK")
        self.path_ok_button.setObjectName("primaryBtn")
        self.path_ok_button.clicked.connect(self._path_accepted)
        self.path_cancel_button = QPushButton(CANCEL_LABEL)
        self.path_cancel_button.setObjectName("stopBtn")
        self.path_cancel_button.clicked.connect(self.cancelled.emit)
        path_button_row.addStretch()
        path_button_row.addWidget(self.path_ok_button)
        path_button_row.addWidget(self.path_cancel_button)
        path_layout.addLayout(path_button_row)

        self._path_page.setVisible(False)
        self._inner.addWidget(self._path_page)

        # Takes the room the picture area leaves when it is hidden, so the
        # step card and a question stay at the top instead of spreading out.
        self._inner.addStretch()

        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.set_idle()

    def set_dark(self, dark: bool):
        self._dark = dark
        palette = get_palette(dark)
        # The logo is artwork, not a stylesheet colour, so it is reloaded rather
        # than restyled - dark tints it, light draws the file as it is.
        self._logo_pixmap = load_cern_logo_pixmap(palette.logo_tint)
        self.run_header.set_dark(dark)
        self.stream_graph.set_dark(dark)
        frame_bg = palette.panel_background
        border = palette.border
        text_color = palette.text
        self._frame.setStyleSheet(
            "QFrame#interactionFrame {"
            f"background-color:{frame_bg}; border:1px solid {border}; border-radius:8px;"
            "}"
        )
        self.message_label.setStyleSheet(
            f"font-size:13px; font-weight:500; color:{text_color}; padding:4px 0;"
        )
        self.path_hint_label.setStyleSheet(f"font-size:11px; color:{palette.text_muted};")
        self.missing_image_label.setStyleSheet(f"font-size:12px; color:{palette.text};")
        for result_type, badge in self.count_badges.items():
            chip = palette.verdicts.get(result_type.name, UNKNOWN_VERDICT)
            badge.set_colors(chip.background, chip.text)
        # TOTAL is not a verdict: the highlight, as on the Summary tab.
        self.total_badge.set_colors(palette.menu_highlight, palette.menu_highlight_text)
        self._refresh_visual()

    def set_idle(self):
        self.clear_buttons()
        self.message_label.clear()
        self.message_label.setVisible(False)
        self._button_row.setVisible(False)
        self._text_row.setVisible(False)
        self.text_input.clear()
        self._path_page.setVisible(False)
        self.path_input.clear()
        self._mode = "idle"
        self._set_image_from_path(None)

    def is_idle(self) -> bool:
        """No question on screen. Logical state, not Qt visibility: a child of
        a window that has not been shown reports isVisible() False whatever was
        asked of it."""
        return self._mode == "idle"

    def set_prompt(self, message: str, buttons: list[dict], image_path: str | None = None):
        self._text_row.setVisible(False)
        self._path_page.setVisible(False)
        self._set_image_from_path(image_path)
        self.message_label.setText(message)
        self.message_label.setVisible(bool(message))
        self.clear_buttons()
        for index, button_def in enumerate(buttons):
            label = button_def.get("label", "")
            value = button_def.get("value", label)
            self.add_button(label, value, primary=index == 0)
        # Always last, and never primary, so Enter on a freshly shown prompt
        # answers rather than declines. It joins _buttons like any other, so
        # the arrow keys reach it.
        self.add_button(CANCEL_LABEL, CANCEL_LABEL, on_click=self.cancelled.emit)
        self._button_row.setVisible(True)
        self._mode = "prompt"
        if self._buttons:
            self._set_selected_button(0)
            self._buttons[0].setFocus(Qt.FocusReason.OtherFocusReason)
            self.setFocus(Qt.FocusReason.OtherFocusReason)

    def set_text_prompt(self, message: str, image_path: str | None = None):
        """
        The free-text prompt: same picture and message, a line edit instead of
        buttons.

        It answers through the same two signals a button prompt does -
        `response_given` with the typed text, `cancelled` from Cancel - so
        CenterContent's exactly-once gate, RunFinished and a superseding
        request all reach it with no special case of their own.

        OK stays disabled while the field is empty. That is the whole of the
        "no empty answers" rule: the operator can type something or cancel,
        and no recipe has to spell an `allow_empty` out.
        """
        self.clear_buttons()
        self._button_row.setVisible(False)
        self._path_page.setVisible(False)
        self._set_image_from_path(image_path)
        self.message_label.setText(message)
        self.message_label.setVisible(bool(message))
        self.text_input.clear()
        self._refresh_text_ok_enabled()
        self._text_row.setVisible(True)
        self._mode = "text"
        self.text_input.setFocus(Qt.FocusReason.OtherFocusReason)

    def _text_accepted(self):
        text = self.text_input.text().strip()
        if text:
            self.response_given.emit(text)

    def _refresh_text_ok_enabled(self):
        self.text_ok_button.setEnabled(bool(self.text_input.text().strip()))

    def set_path_prompt(
        self, message: str, select: str = SELECT_FILE, image_path: str | None = None
    ):
        """
        The path prompt: same picture and message, a path field with Browse
        beside it instead of buttons. `select` is "file" or "folder".

        It answers through the same two signals as the other prompts -
        `response_given` with the path, `cancelled` from Cancel - so
        CenterContent's exactly-once gate, RunFinished and a superseding
        request all reach it with no special case of their own.

        OK is enabled only while the field holds an existing path of the right
        kind, and the hint under the field says why when it is not. What is
        sent is always absolute: a relative path would otherwise be resolved
        in the CORE process, against a working directory the operator never
        saw.
        """
        self.clear_buttons()
        self._button_row.setVisible(False)
        self._text_row.setVisible(False)
        self._set_image_from_path(image_path)
        self.message_label.setText(message)
        self.message_label.setVisible(bool(message))
        self._path_select = select
        self.path_input.clear()
        self._refresh_path_ok_enabled()
        self._path_page.setVisible(True)
        self._mode = "path"
        self.path_input.setFocus(Qt.FocusReason.OtherFocusReason)

    def _path_accepted(self):
        text = self.path_input.text().strip()
        if path_problem(text, self._path_select):
            return
        self.response_given.emit(str(Path(text).resolve()))

    def _refresh_path_ok_enabled(self):
        problem = path_problem(self.path_input.text(), self._path_select)
        self.path_ok_button.setEnabled(not problem)
        self.path_hint_label.setText(problem)

    def _browse_for_path(self):
        """
        Open the operating system's chooser and put what was chosen in the
        field. It starts in the folder of what the field already holds, when
        that exists; otherwise Qt chooses. A cancelled chooser changes nothing.
        """
        current = Path(self.path_input.text().strip())
        start_folder = ""
        if self.path_input.text().strip():
            if current.is_dir():
                start_folder = str(current.resolve())
            elif current.is_file():
                start_folder = str(current.resolve().parent)

        if self._path_select == SELECT_FOLDER:
            chosen = QFileDialog.getExistingDirectory(
                self.window(), "Select a folder", start_folder
            )
        else:
            chosen, _selected_filter = QFileDialog.getOpenFileName(
                self.window(), "Select a file", start_folder
            )
        if chosen:
            # Path() puts the platform's own separators back: Qt hands out "/".
            self.path_input.setText(str(Path(chosen)))

    def set_image(self, image_path: str | None):
        """The picture area shows `image_path`; None shows the logo."""
        self._set_image_from_path(image_path)

    def set_run_result(
        self,
        result_image: str | None,
        counts: dict[ResultType, int] | None = None,
        info: str = "",
    ):
        """
        What the idle picture shows instead of the plain logo:
        `RUN_PASSED_IMAGE`, `RUN_FAILED_IMAGE`, or None for the logo itself -
        and `counts`, the run's verdict counts, in badges above it; None for none.
        `info` (run_info_text()) goes above the badges, on the left.
        """
        self._run_result_image = result_image
        self._run_counts = counts
        self._run_info = info
        self.run_info_label.setText(info)
        if counts is not None:
            total = 0
            for count in counts.values():
                total += count
            self.total_badge.update_count(total)
            for result_type, badge in self.count_badges.items():
                badge.update_count(counts.get(result_type, 0))
        self._refresh_visual()

    def is_showing_run_counts(self) -> bool:
        """Logical state, like is_idle(): not Qt visibility of an unshown window."""
        return not self.run_counts_row.isHidden()

    def _refresh_run_counts(self):
        """The badges and the run's info are on screen exactly with the logo, after a run."""
        shown = self._run_counts is not None and self.is_showing_logo()
        self.run_counts_row.setVisible(shown)
        self.run_info_label.setVisible(shown and self._run_info != "")

    def run_result_shown(self) -> str | None:
        """The end-of-run picture on screen now, or None when it is not one."""
        if self.image_label.isHidden():
            return None
        if self._current_image_path:
            return None
        return self._run_result_image

    def is_showing_logo(self) -> bool:
        """The picture area with no picture named: the logo (plain or end-of-run)."""
        if self.image_label.isHidden():
            return False
        return not self._current_image_path

    def show_no_picture(self):
        """During a run, no picture applies: the picture area goes (gui.md §18)."""
        self._hide_graph()
        self._current_image_path = None
        self.image_label.setVisible(False)
        self._refresh_missing_image_text()
        self._refresh_run_counts()

    def is_showing_picture_area(self) -> bool:
        """
        The picture, the logo or a graph is on screen. Logical state, like
        is_idle(): not Qt visibility of an unshown window.
        """
        return not self.image_label.isHidden() or self.is_showing_graph()

    # --- The graph (gui.md §18, §19) ---------------------------------------------

    def show_graph(self, name: str, csv_path: Path):
        """The picture area becomes the live graph of stream `name`, following `csv_path`."""
        self._show_graph_instead_of_picture()
        self.stream_graph.show_live(name, csv_path)

    def show_static_graph(self, name: str, csv_path: Path) -> bool:
        """
        The picture area becomes the whole of `csv_path`, drawn once. False,
        with nothing changed, when the file does not exist.
        """
        if not self.stream_graph.show_static(name, csv_path):
            return False
        self._show_graph_instead_of_picture()
        return True

    def is_showing_graph(self) -> bool:
        """Logical state, like is_idle(): not Qt visibility of an unshown window."""
        return not self.stream_graph.isHidden()

    def _show_graph_instead_of_picture(self):
        self._current_image_path = None
        self.image_label.setVisible(False)
        self._refresh_missing_image_text()
        self._refresh_run_counts()
        self.stream_graph.setVisible(True)

    def _hide_graph(self):
        """Stop the graph and hide it; its per-stream state is kept for its return."""
        self.stream_graph.stop()
        self.stream_graph.setVisible(False)

    # --- The header (gui.md §18, §19) --------------------------------------------

    def show_live_header(self):
        """The header on, following the running step."""
        self.run_header.show_live()
        self.run_header.setVisible(True)

    def hide_header(self):
        self.run_header.show_live()
        self.run_header.setVisible(False)

    def is_showing_header(self) -> bool:
        """Logical state, like is_idle(): not Qt visibility of an unshown window."""
        return not self.run_header.isHidden()

    def show_review(self, review: StepReview, graph_path: Path | None = None):
        """
        Look back at one step (gui.md §19): the step card stands on it, and the
        picture area shows the picture it had - or goes, when it had none.

        A step that had a graph gets the whole of its stream file at
        `graph_path`, drawn once; with no such file (or no path: a run without
        a run folder) the picture area goes.
        """
        self.run_header.show_review(review)
        self.run_header.setVisible(True)
        if review.graph:
            if graph_path is None or not self.show_static_graph(review.graph, graph_path):
                self.show_no_picture()
        elif review.image_path:
            self._set_image_from_path(review.image_path)
        else:
            self.show_no_picture()

    def is_showing_review(self) -> bool:
        """A step is being looked back at."""
        return self.is_showing_header() and self.run_header.is_reviewing()

    def add_button(self, label: str, value: str, primary: bool = False, on_click=None):
        """One prompt button. `on_click` replaces the default answer-with-value
        wiring - it is what makes Cancel decline instead of answering."""
        button = QPushButton(label)
        button.setProperty("promptSelected", False)
        if primary:
            button.setObjectName("primaryBtn")
        elif label.lower() in {"abort", "stop", "cancel"}:
            button.setObjectName("stopBtn")
        if on_click is None:
            button.clicked.connect(
                lambda _checked=False, response=value: self.response_given.emit(response)
            )
        else:
            button.clicked.connect(lambda _checked=False: on_click())
        button.installEventFilter(self)
        self._button_layout.insertWidget(self._button_layout.count() - 1, button)
        self._buttons.append(button)

    def clear_buttons(self):
        for button in self._buttons:
            self._button_layout.removeWidget(button)
            button.deleteLater()
        self._buttons.clear()
        self._selected_button_index = -1

    def current_pixmap(self) -> QPixmap | None:
        return self.image_label.pixmap()

    def _set_image_from_path(self, image_path: str | None):
        self._hide_graph()
        self._current_image_path = image_path
        self.image_label.setVisible(True)
        self._refresh_visual()

    def _refresh_visual(self):
        """The picture page, and the explanation under it when it is "No image available"."""
        self._paint_picture_page()
        self._refresh_missing_image_text()
        self._refresh_run_counts()

    def _refresh_missing_image_text(self):
        """Shown exactly while "No image available" is on screen; hidden otherwise."""
        if self.is_showing_no_image() and self._current_image_path:
            self.missing_image_label.setText(missing_image_text(self._current_image_path))
            self.missing_image_label.setVisible(True)
        else:
            self.missing_image_label.clear()
            self.missing_image_label.setVisible(False)

    def is_showing_missing_image_text(self) -> bool:
        """Logical state, like is_idle(): not Qt visibility of an unshown window."""
        return not self.missing_image_label.isHidden()

    def _paint_picture_page(self):
        """
        Redraw the picture page: the picture, or - when one was named but the
        file is missing or will not load - "No image available", or with
        none named the logo. A wrong picture is never replaced by the logo,
        which would look like nothing was asked for.
        """
        image_path = self._current_image_path
        if not image_path:
            self._refresh_idle_visual()
            return
        if os.path.exists(image_path):
            pixmap = QPixmap(image_path)
            if not pixmap.isNull():
                self.image_label.setPixmap(
                    pixmap.scaled(640, 320, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                )
                self.image_label.setText("")
                return
        no_image = self._no_image_pixmap
        if no_image is None or no_image.isNull():
            no_image = make_placeholder_pixmap(420, 220, "No image available")
        self.image_label.setPixmap(
            no_image.scaled(420, 220, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        )
        self.image_label.setText("")

    def is_showing_no_image(self) -> bool:
        """A picture was named and it could not be shown."""
        image_path = self._current_image_path
        if not image_path:
            return False
        if self.image_label.isHidden():
            return False
        return not os.path.exists(image_path) or QPixmap(image_path).isNull()

    def _refresh_idle_visual(self):
        if self._run_result_image == RUN_PASSED_IMAGE:
            pixmap = self._run_passed_pixmap
        elif self._run_result_image == RUN_FAILED_IMAGE:
            pixmap = self._run_failed_pixmap
        else:
            pixmap = self._logo_pixmap
        if pixmap is None or pixmap.isNull():
            pixmap = self._logo_pixmap
        if pixmap is None or pixmap.isNull():
            pixmap = make_placeholder_pixmap(420, 220)
        self.image_label.setPixmap(
            pixmap.scaled(420, 220, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        )
        self.image_label.setText("")

    def eventFilter(self, watched, event):  # noqa: N802 - Qt virtual
        if watched in self._buttons and event.type() == QEvent.Type.FocusIn:
            index = self._buttons.index(watched)
            self._set_selected_button(index)
        elif watched in self._buttons and event.type() == QEvent.Type.KeyPress:
            if self._handle_navigation_key(event.key()):
                return True
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event):  # noqa: N802 - Qt virtual
        if self._handle_navigation_key(event.key()):
            event.accept()
            return
        super().keyPressEvent(event)

    def _handle_navigation_key(self, key: int) -> bool:
        if not self._buttons:
            return False

        if key in (Qt.Key.Key_Right, Qt.Key.Key_Down):
            self._move_selection(1)
            return True
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Up):
            self._move_selection(-1)
            return True
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            selected = self.selected_button()
            if selected is not None:
                selected.click()
                return True
        return False

    def _move_selection(self, offset: int):
        if not self._buttons:
            return
        if self._selected_button_index < 0:
            next_index = 0
        else:
            next_index = (self._selected_button_index + offset) % len(self._buttons)
        self._set_selected_button(next_index)
        self._buttons[next_index].setFocus(Qt.FocusReason.OtherFocusReason)

    def _set_selected_button(self, index: int):
        if index < 0 or index >= len(self._buttons):
            return
        self._selected_button_index = index
        for button_index, button in enumerate(self._buttons):
            is_selected = button_index == index
            if button.property("promptSelected") != is_selected:
                button.setProperty("promptSelected", is_selected)
                button.style().unpolish(button)
                button.style().polish(button)
                button.update()

    def selected_button(self) -> QPushButton | None:
        if 0 <= self._selected_button_index < len(self._buttons):
            return self._buttons[self._selected_button_index]
        return None
