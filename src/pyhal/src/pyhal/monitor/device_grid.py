"""
The HAL monitor's devices: one box per bench device, in rows that reflow with the window's
width, in a scroll area that shows its scroll bars when the boxes do not fit. The CERN logo is
a big, faint watermark in the top right corner, behind the boxes.

**A box** (`DeviceBox`): a thin bar on top in the colour of the device's state (`style
.STATE_COLOURS`: open green, failed red, configured grey), the device's name, its family as a
chip in the family's colour (`style.FAMILY_COLOURS`, also the box's frame), its state and its
last error (cut to one line; the whole text in the tooltip). A double-click emits
`DeviceGrid.device_activated` with the device's name: the window opens its panel.

**No HAL answering** (`DeviceGrid.show_unreachable()`): the boxes stay as the last poll saw
them, every bar grey and every state *not reachable*, so the bench stays in view. The next
answer replaces them.
"""

from typing import Any

from PySide6.QtCore import QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPaintEvent
from PySide6.QtWidgets import (
    QFrame,
    QLabel,
    QLayout,
    QLayoutItem,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
    QWidgetItem,
)

from pyhal.monitor.style import GREY, WINDOW, family_colour, load_cern_logo, state_colour

#: A box's size, in pixels.
BOX_WIDTH = 210
BOX_HEIGHT = 112

#: The space between boxes and around them, in pixels.
BOX_SPACING = 12

#: The height of the state bar on top of a box, in pixels.
STATE_BAR_HEIGHT = 6

#: The watermark: its height, in pixels, and how strongly it is drawn (0 to 1).
WATERMARK_HEIGHT = 260
WATERMARK_OPACITY = 0.10

#: The state a box shows while no HAL answers.
UNREACHABLE_STATE = "not reachable"


class FlowLayout(QLayout):
    """Items left to right, wrapping to the next row at the edge (Qt's flow layout example)."""

    def __init__(self, parent: QWidget | None = None, spacing: int = BOX_SPACING) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._spacing = spacing
        self.setContentsMargins(spacing, spacing, spacing, spacing)

    def addItem(self, item: QLayoutItem) -> None:  # noqa: N802 - Qt's name
        self._items.append(item)

    def insert_widget(self, index: int, widget: QWidget) -> None:
        """Put a widget at a place in the order."""
        self.addChildWidget(widget)
        self._items.insert(index, QWidgetItem(widget))
        self.invalidate()

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:  # noqa: N802 - Qt's name
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    # Qt's takeAt() returns a null item past the end; PySide6's stub says it never does.
    def takeAt(self, index: int) -> QLayoutItem | None:  # type: ignore[override]  # noqa: N802 - Qt's name
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self) -> Qt.Orientation:  # noqa: N802 - Qt's name
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802 - Qt's name
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802 - Qt's name
        return self._arrange(QRect(0, 0, width, 0), move=False)

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802 - Qt's name
        super().setGeometry(rect)
        self._arrange(rect, move=True)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt's name
        return self.minimumSize()

    def minimumSize(self) -> QSize:  # noqa: N802 - Qt's name
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        return size + QSize(margins.left() + margins.right(), margins.top() + margins.bottom())

    def _arrange(self, rect: QRect, move: bool) -> int:
        """Place the items (or only measure, move=False); the height they take."""
        margins = self.contentsMargins()
        area = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())
        x = area.x()
        y = area.y()
        row_height = 0
        for item in self._items:
            hint = item.sizeHint()
            next_x = x + hint.width() + self._spacing
            if next_x - self._spacing > area.right() + 1 and row_height > 0:
                x = area.x()
                y = y + row_height + self._spacing
                next_x = x + hint.width() + self._spacing
                row_height = 0
            if move:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x = next_x
            row_height = max(row_height, hint.height())
        return y + row_height - rect.y() + margins.bottom()


class DeviceBox(QFrame):
    """One device: its state bar, name, family chip, state and last error."""

    #: The box was double-clicked: the device's name.
    activated = Signal(str)

    def __init__(self, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.name = name
        self.device_type = ""
        self.state = ""
        self.last_error = ""
        self.setObjectName("deviceBox")
        self.setFixedSize(BOX_WIDTH, BOX_HEIGHT)
        self.setToolTip(f"Double-click to open the panel of {name}.")

        self.state_bar = QFrame()
        self.state_bar.setFixedHeight(STATE_BAR_HEIGHT)
        self.name_label = QLabel(name)
        self.name_label.setObjectName("deviceName")
        self.family_chip = QLabel("")
        self.family_chip.setObjectName("familyChip")
        self.family_chip.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.state_label = QLabel("")
        self.state_label.setObjectName("deviceState")
        self.error_label = QLabel("")
        self.error_label.setObjectName("deviceError")
        self.error_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

        body = QVBoxLayout()
        body.setContentsMargins(10, 6, 10, 8)
        body.setSpacing(4)
        body.addWidget(self.name_label)
        body.addWidget(self.family_chip)
        body.addWidget(self.state_label)
        body.addWidget(self.error_label)
        body.addStretch(1)

        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        column.addWidget(self.state_bar)
        column.addLayout(body)

    def show_row(self, row: dict[str, Any]) -> None:
        """Show one row of a status report's devices."""
        self.device_type = str(row.get("device_type", ""))
        state = str(row.get("state", ""))
        self._show(state, state_colour(state), row.get("last_error") or "")

    def show_unreachable(self) -> None:
        """No HAL answers: the bar grey, the state *not reachable*, the error kept."""
        self._show(UNREACHABLE_STATE, GREY, self.last_error)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt's name
        self.activated.emit(self.name)
        event.accept()

    def _show(self, state: str, bar_colour: str, last_error: str) -> None:
        self.state = state
        self.last_error = last_error
        family = family_colour(self.device_type)
        self.setStyleSheet(
            f"QFrame#deviceBox {{ border: 2px solid {family}; }}"
            f"QLabel#familyChip {{ background-color: {family}; }}"
        )
        self.state_bar.setStyleSheet(
            f"background-color: {bar_colour}; border: none;"
            " border-top-left-radius: 4px; border-top-right-radius: 4px;"
        )
        self.family_chip.setText(self.device_type or "?")
        self.state_label.setText(state)
        metrics = self.error_label.fontMetrics()
        elided = metrics.elidedText(last_error, Qt.TextElideMode.ElideRight, BOX_WIDTH - 24)
        self.error_label.setText(elided)
        self.error_label.setToolTip(last_error)


class _GridContent(QWidget):
    """The boxes' surface: draws the watermark behind them."""

    def __init__(self) -> None:
        super().__init__()
        self._logo = load_cern_logo()
        if self._logo is not None:
            self._logo = self._logo.scaledToHeight(
                WATERMARK_HEIGHT, Qt.TransformationMode.SmoothTransformation
            )

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt's name
        painter = QPainter(self)
        # The surface's own colour, whatever the system's colour scheme is.
        painter.fillRect(self.rect(), QColor(WINDOW))
        if self._logo is None:
            painter.end()
            return
        painter.setOpacity(WATERMARK_OPACITY)
        x = self.width() - self._logo.width() - BOX_SPACING
        painter.drawPixmap(max(x, 0), BOX_SPACING, self._logo)
        painter.end()


class DeviceGrid(QScrollArea):
    """Every bench device as a box, in the order the HAL lists them."""

    #: A box was double-clicked: the device's name.
    device_activated = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("deviceArea")
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.content = _GridContent()
        self.flow = FlowLayout(self.content)
        self.setWidget(self.content)
        #: The boxes by device name, in the order shown.
        self.boxes: dict[str, DeviceBox] = {}

    def show_devices(self, rows: list[dict[str, Any]]) -> None:
        """Show a status report's devices: boxes kept, added or removed to match."""
        names = [str(row.get("name", "")) for row in rows]
        for name in list(self.boxes):
            if name not in names:
                gone = self.boxes.pop(name)
                self.flow.removeWidget(gone)
                gone.deleteLater()
        for index, row in enumerate(rows):
            name = names[index]
            box = self.boxes.get(name)
            if box is None:
                box = DeviceBox(name)
                box.activated.connect(self.device_activated)
                self.boxes[name] = box
                self.flow.insert_widget(index, box)
            box.show_row(row)
        # The order the HAL lists them in, also for a box that came later.
        if list(self.boxes) != names:
            self.boxes = {name: self.boxes[name] for name in names}
            for box in self.boxes.values():
                self.flow.removeWidget(box)
            for index, box in enumerate(self.boxes.values()):
                self.flow.insert_widget(index, box)

    def show_unreachable(self) -> None:
        """No HAL answers: every box greyed, kept until the next answer."""
        for box in self.boxes.values():
            box.show_unreachable()
