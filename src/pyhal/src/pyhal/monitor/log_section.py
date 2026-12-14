"""
The HAL monitor's log: the HAL log's records, coloured by level and filtered by it, under a
header row - LOG OUTPUT, an icon once a WARNING or ERROR has arrived, one button per level
group and the pin that folds the log away.

A copy of PyPTS's LOG OUTPUT panel (`pypts/hmi/gui/log_panel.py` and the header of
`center_view.py`), made to look and behave the same; `pyhal` never imports `pypts`. Two
differences: TRACE records are in the DEBUG group (the HAL logs at TRACE), and the DEBUG group
starts hidden. The window owns the splitter, so it does the folding (`MonitorWindow
.set_log_collapsed()`); this widget only reports the pin.

`LogPanel` is fed display lines - `format_record()`: level first - and decides two things per
line: its filter group (a line that does not start with a level, the rest of a multi-line
record, belongs to the record above it) and the worst level seen since the last clear. Every
line is remembered (up to MAX_REMEMBERED_LINES, hidden ones included), so turning a group back
on brings its lines back where they were.
"""

import logging

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QFont, QTextCharFormat, QTextCursor, QTextDocument, QTextOption
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from pyhal.hal_log import TRACE
from pyhal.monitor.style import LOG_LEVEL_COLORS, LOG_TEXT_MUTED, PIN_SVG, TEXT_MUTED, svg_icon

#: The filter groups, in the order their buttons are shown, and the levels in each.
LEVEL_GROUPS: dict[str, tuple[str, ...]] = {
    "DEBUG": ("DEBUG", "TRACE"),
    "INFO": ("INFO",),
    "WARNING": ("WARNING", "WARN"),
    "ERROR": ("ERROR", "CRITICAL"),
}

#: The groups shown when the window opens.
DEFAULT_HIDDEN_GROUPS = ("DEBUG",)

#: The groups the worst-level icon reports, least severe first.
ALERT_GROUPS = ("WARNING", "ERROR")

#: Lines shown at most - the widget's own rolling buffer.
MAX_SHOWN_LINES = 2000

#: Lines remembered at most, shown or hidden.
MAX_REMEMBERED_LINES = 10000

#: The width of the level column of a display line.
LEVEL_WIDTH = 9

#: The level names a display line may start with, with their colours.
_LINE_COLOURS = dict(LOG_LEVEL_COLORS)
_LINE_COLOURS["TRACE"] = LOG_LEVEL_COLORS["DEBUG"]

LOG_PIN_TOOLTIP = "Pin the log down: fold it away, the header stays to bring it back."
LOG_UNPIN_TOOLTIP = "Unpin the log: bring it back at the height it had."
LOG_ALERT_TOOLTIPS = {
    "WARNING": "A WARNING has arrived in this log.",
    "ERROR": "An ERROR has arrived in this log.",
}
LOG_ALERT_ICON_SIZE = 14


def level_name(level: int) -> str:
    """A level's name, TRACE included."""
    if level == TRACE:
        return "TRACE"
    return logging.getLevelName(level)


def format_record(level: int, stamp: str, message: str) -> list[str]:
    """
    One record as display lines: `LEVEL    HH:MM:SS  message`, and the record's further lines
    (a traceback) as they are, so they keep their indentation.
    """
    lines = message.split("\n")
    first = f"{level_name(level):<{LEVEL_WIDTH}}{stamp}  {lines[0]}"
    return [first, *lines[1:]]


def group_of_level(level: str) -> str | None:
    """The filter group a level belongs to, or None for a level in no group."""
    for group, levels in LEVEL_GROUPS.items():
        if level in levels:
            return group
    return None


class LogPanel(QPlainTextEdit):
    """The lines, coloured by level and filtered by group."""

    #: The worst level seen changed: "WARNING", "ERROR", or "" once cleared.
    worst_level_changed = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("logPanel")
        #: Every line received, with its filter group.
        self._lines: list[tuple[str, str | None]] = []
        #: The group of the last record line, which a continuation line joins.
        self._current_group: str | None = None
        #: Groups whose lines are not shown.
        self._hidden: set[str] = set()
        self._worst = ""
        self.setReadOnly(True)
        self.setMaximumBlockCount(MAX_SHOWN_LINES)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setMinimumHeight(60)
        # Monospace also where Courier New is missing (Linux): the style hint makes Qt pick a
        # fixed-pitch face rather than a proportional one.
        font = QFont("Courier New", 9)
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setFixedPitch(True)
        self.setFont(font)

    def set_group_shown(self, group: str, shown: bool) -> None:
        """Show or hide one filter group's lines - the ones already in the panel too."""
        if shown:
            if group not in self._hidden:
                return
            self._hidden.discard(group)
        else:
            if group in self._hidden:
                return
            self._hidden.add(group)
        self.redraw()

    def is_group_shown(self, group: str) -> bool:
        return group not in self._hidden

    @property
    def worst_level(self) -> str:
        """The worst level since the last clear: ERROR, WARNING, or "" for neither."""
        return self._worst

    def redraw(self) -> None:
        """Rebuild the shown text from every remembered line, in the current filter."""
        super().clear()
        for line, group in self._lines:
            if group not in self._hidden:
                self._insert(line)
        self.ensureCursorVisible()

    def append_line(self, line: str) -> None:
        level = _level_of(line)
        if level is not None:
            self._current_group = group_of_level(level)
            group = self._current_group
            self._note_level(group)
        else:
            group = self._current_group
        self._lines.append((line, group))
        if len(self._lines) > MAX_REMEMBERED_LINES:
            del self._lines[: len(self._lines) - MAX_REMEMBERED_LINES]
        if group in self._hidden:
            return
        self._insert(line)
        self.ensureCursorVisible()

    def scroll_to_text(self, text: str) -> None:
        """
        Scroll so the last shown line holding `text` is the top line, or to the first shown
        line when none holds it. The next line appended scrolls to the end again, as always
        (_insert() writes at the end whatever the cursor).
        """
        end = self.textCursor()
        end.movePosition(QTextCursor.MoveOperation.End)
        found = self.document().find(text, end, QTextDocument.FindFlag.FindBackward)
        bar = self.verticalScrollBar()
        if found.isNull():
            bar.setValue(bar.minimum())
            return
        # From the bottom, making the found line visible scrolls up until it is the top line.
        found.clearSelection()
        bar.setValue(bar.maximum())
        self.setTextCursor(found)
        self.ensureCursorVisible()

    def clear(self) -> None:
        """Empty the panel, with the remembered lines and the worst level seen."""
        self._lines = []
        self._current_group = None
        super().clear()
        if self._worst:
            self._worst = ""
            self.worst_level_changed.emit("")

    def _note_level(self, group: str | None) -> None:
        if group is None or group not in ALERT_GROUPS:
            return
        if self._worst and ALERT_GROUPS.index(self._worst) >= ALERT_GROUPS.index(group):
            return
        self._worst = group
        self.worst_level_changed.emit(group)

    def _insert(self, line: str) -> None:
        cursor = self.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        level = _level_of(line)
        rest = QTextCharFormat()
        rest.setForeground(QColor(LOG_TEXT_MUTED))
        if level is not None:
            level_format = QTextCharFormat()
            level_format.setForeground(QColor(_LINE_COLOURS[level]))
            level_format.setFontWeight(QFont.Weight.Medium)
            cursor.insertText(level, level_format)
            cursor.insertText(line[len(level):] + "\n", rest)
        else:
            cursor.insertText(line + "\n", rest)
        self.setTextCursor(cursor)


def _level_of(line: str) -> str | None:
    """The level a display line starts with, or None for a continuation line."""
    for level in _LINE_COLOURS:
        if line.startswith(level + " "):
            return level
    return None


class LogSection(QWidget):
    """The header row and the panel under it."""

    #: The pin was pressed: True to fold the log away, False to bring it back.
    pin_toggled = Signal(bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        title = QLabel("LOG OUTPUT")
        title.setObjectName("sectionLabel")
        self.panel = LogPanel()
        self.panel.worst_level_changed.connect(self._show_alert)

        #: The worst level the panel received; hidden while there is none.
        self.alert_icon = QLabel()
        self.alert_icon.setVisible(False)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(4)
        header.addWidget(title)
        header.addWidget(self.alert_icon)
        header.addStretch(1)
        #: Filter group -> its button, in LEVEL_GROUPS order.
        self.filter_buttons: dict[str, QPushButton] = {}
        for group in LEVEL_GROUPS:
            header.addWidget(self._filter_button(group))

        #: The pin: folds the log away to this header row, and back. Checked while pinned.
        self.pin_button = QPushButton()
        self.pin_button.setObjectName("logPinButton")
        self.pin_button.setCheckable(True)
        self.pin_button.setToolTip(LOG_PIN_TOOLTIP)
        self.pin_button.toggled.connect(self.pin_toggled)
        self.show_pinned(False)
        header.addSpacing(8)
        header.addWidget(self.pin_button)

        self._column = QVBoxLayout(self)
        self._column.setContentsMargins(8, 4, 8, 8)
        self._column.setSpacing(4)
        self._column.addLayout(header)
        self._column.addWidget(self.panel, stretch=1)

    def add_record(self, level: int, stamp: str, message: str) -> None:
        for line in format_record(level, stamp, message):
            self.panel.append_line(line)

    def show_pinned(self, pinned: bool) -> None:
        """Set the pin's look and tooltip; emits nothing."""
        self.pin_button.blockSignals(True)
        self.pin_button.setChecked(pinned)
        self.pin_button.blockSignals(False)
        fill = "none"
        tooltip = LOG_PIN_TOOLTIP
        if pinned:
            fill = TEXT_MUTED
            tooltip = LOG_UNPIN_TOOLTIP
        self.pin_button.setIcon(svg_icon(PIN_SVG.format(color=TEXT_MUTED, fill=fill)))
        self.pin_button.setToolTip(tooltip)

    def header_height(self) -> int:
        """The height of the section with the panel folded away."""
        margins = self._column.contentsMargins()
        header_hint = self.pin_button.sizeHint().height()
        for button in self.filter_buttons.values():
            header_hint = max(header_hint, button.sizeHint().height())
        return header_hint + margins.top() + margins.bottom()

    def _filter_button(self, group: str) -> QPushButton:
        shown = group not in DEFAULT_HIDDEN_GROUPS
        button = QPushButton(group)
        button.setObjectName("logLevelButton")
        button.setProperty("level", group)
        button.setCheckable(True)
        button.setChecked(shown)
        button.setToolTip(f"Show or hide {group} lines in this panel. The log file keeps them.")
        self.panel.set_group_shown(group, shown)

        def on_toggled(is_shown: bool) -> None:
            self.panel.set_group_shown(group, is_shown)

        button.toggled.connect(on_toggled)
        self.filter_buttons[group] = button
        return button

    def _show_alert(self, level: str) -> None:
        if level == "ERROR":
            standard_icon = QStyle.StandardPixmap.SP_MessageBoxCritical
        elif level == "WARNING":
            standard_icon = QStyle.StandardPixmap.SP_MessageBoxWarning
        else:
            self.alert_icon.clear()
            self.alert_icon.setToolTip("")
            self.alert_icon.setVisible(False)
            return
        icon = self.style().standardIcon(standard_icon)
        self.alert_icon.setPixmap(icon.pixmap(LOG_ALERT_ICON_SIZE, LOG_ALERT_ICON_SIZE))
        self.alert_icon.setToolTip(LOG_ALERT_TOOLTIPS[level])
        self.alert_icon.setVisible(True)
