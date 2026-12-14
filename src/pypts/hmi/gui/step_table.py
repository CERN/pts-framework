# SPDX-FileCopyrightText: 2025 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
The LeftSidebar content: the step table, which *is* the run's result view.

The one mechanic everything hangs on, inherited from the old GUI (gui.md
section 2): **rows are keyed by step id, not by index.** Each name cell
carries its step's UUID in the UserRole, and every update finds its row by
that id - so the table tolerates any event order, and a step is updated twice
(Running... then the verdict) without anyone tracking a cursor.

The second thing a name cell carries is that step's `StepSource` - the whole
sequence the step belongs to, as written, and the step's lines in it - which
the click panel shows (`step_yaml_popup.py`). It rides the same item as the id
for the same reason: one place per row, nothing parallel to keep in step with
the rows, and it survives the theme repaint, which only rebuilds the Result
column.

**Groups fold.** A row that stands for a called sequence (`StepSummary.is_group`)
carries an arrow, and the rows under it - every following row that is deeper -
fold away under it. Nothing is removed: a folded row is only hidden, so every
update that finds its row by step id still finds it. Groups start folded; a click
on a group's name, or a double-click anywhere on its row, folds or unfolds it,
and the table's right-click menu expands or collapses them all.

**The right-click menu** also opens files in the machine's default editor:
"Open recipe in text editor" - the loaded recipe - and "Open Python file" - the
`StepSource.python_file` of the row under the pointer, greyed out when the row
has none. The table only asks (`open_recipe_requested`,
`open_python_file_requested`); the window, which knows the recipe's path and
reports what cannot be opened, does the opening. Both work during a run too.

**Engineering mode** (Edit -> Engineering Mode, `set_engineering_mode()`) turns
the table into a picker, and the click panel off. A click selects rows - Ctrl
adds or removes one, Shift a range - painted in the palette's
`engineering_selection`; `retest_exclusions()` is what Space then leaves out.
Every name cell grows a tick box; an unticked row is greyed and
`left_out_exclusions()` is what Start then leaves out. A group row acts for
everything under it, a group is folded by double-click only, and both
selection and ticks are frozen while a run is in progress. Nothing of it
outlives the rows: a new sequence shown, the table cleared, or the mode
switched off, starts from every row ticked and none selected.
"""

from collections.abc import Callable
from uuid import UUID

from PySide6.QtCore import (
    QEvent,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QPoint,
    QRect,
    QRectF,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QBrush, QColor, QCursor, QFontMetrics, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QHeaderView,
    QMenu,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from pypts.hmi.gui.palette import UNKNOWN_VERDICT, get_palette
from pypts.hmi.gui.step_yaml_popup import StepYamlPopup
from pypts.logger.log import log
from pypts.messages.common_messages import ResultType, StepOutcome
from pypts.messages.run_events import SequenceSummary, StepStarted
from pypts.recipe.step_source import StepSource
from pypts.utilities.common import describe_step_values

#: What the two pre-verdict states say in the cell. Upper-cased and stripped of
#: the dots, each is its own key in the chip table - so the Result column is
#: coloured from one place whatever state a row is in.
_PENDING_TEXT = "Pending"
_RUNNING_TEXT = "Running..."

#: Step name: wide enough for a generated name like "Add numbers [a=100, b=250]",
#: and draggable, because how much room a name needs is the operator's call.
_NAME_WIDTH = 220

#: Result: fixed and narrow. It only ever holds Pending / Running... / a verdict,
#: so every pixel beyond that is taken from the description.
_RESULT_WIDTH = 90

#: Where a row's StepSource lives, beside the step id in UserRole. Both are on
#: the name cell (column 0) - see the module docstring.
_YAML_ROLE = Qt.ItemDataRole.UserRole + 1

#: The row's depth in the call tree, whether it stands for a called sequence, and
#: - for a group - whether it is unfolded. On the name cell with the rest.
_DEPTH_ROLE = Qt.ItemDataRole.UserRole + 2

#: How far outside the box round the fold arrow a click still counts as on it.
_ARROW_SLACK_PX = 1

#: Space between the fold arrow's glyph and the box drawn round it.
_ARROW_BOX_PAD_PX = 1

#: How strongly the dark theme's accent is drawn for that box.
_DARK_BOX_ALPHA = 0.6

#: The corner radius of that box.
_ARROW_BOX_RADIUS_PX = 3
_GROUP_ROLE = Qt.ItemDataRole.UserRole + 3
_EXPANDED_ROLE = Qt.ItemDataRole.UserRole + 4
#: The step's own name, without the indentation and the arrow the cell shows.
_NAME_ROLE = Qt.ItemDataRole.UserRole + 5
#: Engineering mode: whether the row is ticked, as last settled by this widget.
#: Kept beside Qt's own check state so a change of it can be told apart from
#: every other itemChanged the cell emits (a background, a font).
_TICK_ROLE = Qt.ItemDataRole.UserRole + 6

#: What a group's name starts with, folded and unfolded.
_FOLDED_ARROW = "\u25b8"
_UNFOLDED_ARROW = "\u25be"

#: How far one level of the call tree is indented in the name column.
_INDENT = "    "

#: Before a group's arrow: room for the box drawn round it at the cell's edge.
_ARROW_LEAD = " "

#: The columns a resting pointer opens the YAML panel over, and the ones the
#: row highlight paints: the step name and the description. The Result cell is
#: left out on purpose: it has its own tooltip (the reason and the measured
#: values), and its background *is* the verdict chip, so tinting it would make
#: PASS a different green on whichever row the panel is open on.
_POPUP_COLUMNS = (0, 1)

#: How long the pointer rests on a step's name or description before the YAML
#: panel opens (gui.md §12). A click shows the step on the right instead.
HOVER_DELAY_MS = 500

#: How often an open panel looks at where the pointer is.
_POINTER_CHECK_MS = 100

#: Slack, in pixels, around the pointer's way from the clicked cell to the panel.
_CORRIDOR_SLACK = 12


def step_numbers(depths: list[int]) -> list[str]:
    """
    The row numbers the vertical header shows, from each row's depth, in order:
    1, 2, 2.1, 2.2, 2.2.1, 3 - a row's number is its parent's, then its place
    among its siblings. So folding a group does not make the numbers skip.
    """
    numbers = []
    #: The place at each level of the row before, from the top level down.
    places: list[int] = []
    for depth in depths:
        if len(places) > depth:
            del places[depth + 1 :]
            places[depth] += 1
        else:
            # One level deeper than the row before - or more, which a
            # well-formed summary never sends; each missing level counts as 1.
            while len(places) <= depth:
                places.append(1)
        numbers.append(".".join(str(place) for place in places))
    return numbers


def arrow_box(option: QStyleOptionViewItem, widget: QWidget, depth: int) -> QRect:
    """
    The square drawn round a group's fold arrow, in viewport coordinates.

    One calculation for the drawing (`_FoldArrowDelegate`) and the click
    (`StepTableContent.arrow_span()`), so what looks like the control is the
    control. Where the cell's text starts comes from the style itself
    (`SE_ItemViewItemText`), so the tick box engineering mode puts before the
    name is allowed for; the arrow follows the depth indent, on the first line
    of a name that wraps.
    """
    text_rect = widget.style().subElementRect(
        QStyle.SubElement.SE_ItemViewItemText, option, widget
    )
    # PySide6's stubs do not declare QStyleOptionViewItem's fields (font, rect, text,
    # displayAlignment); they exist at runtime and are the documented way to read one.
    metrics = QFontMetrics(option.font)  # type: ignore[attr-defined]
    # The style draws the text this far inside its rectangle.
    margin = widget.style().pixelMetric(QStyle.PixelMetric.PM_FocusFrameHMargin, None, widget)
    lead = metrics.horizontalAdvance(_INDENT * depth + _ARROW_LEAD)
    glyph_left = text_rect.left() + margin + lead
    glyph_width = metrics.horizontalAdvance(_FOLDED_ARROW)
    alignment = option.displayAlignment  # type: ignore[attr-defined]
    flags = alignment.value | Qt.TextFlag.TextWordWrap.value
    block = metrics.boundingRect(text_rect, flags, option.text)  # type: ignore[attr-defined]
    line_centre = block.top() + metrics.height() // 2
    side = max(glyph_width, metrics.ascent()) + 2 * _ARROW_BOX_PAD_PX
    centre = glyph_left + glyph_width // 2
    return QRect(centre - side // 2, line_centre - side // 2, side, side)


class _FoldArrowDelegate(QStyledItemDelegate):
    """
    The name column's painter: the cell as usual, then a small rounded square
    round a group's fold arrow, so it reads as something to click.

    Drawn, not part of the text: the cell's text, and with it the folding, the
    YAML panel and the tests that read it, stays exactly as it was.
    """

    def __init__(self, table: QTableWidget) -> None:
        super().__init__(table)
        self._table = table
        self.dark = False

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        super().paint(painter, option, index)
        if not index.data(_GROUP_ROLE):
            return
        cell = QStyleOptionViewItem(option)
        self.initStyleOption(cell, index)
        box = arrow_box(cell, self._table, index.data(_DEPTH_ROLE) or 0)
        palette = get_palette(self.dark)
        # Light: the toolbar buttons' soft blue. Dark: their grey is lost on
        # the charcoal rows, so the dark theme's accent, toned down.
        colour = QColor(palette.button_border)
        if self.dark:
            colour = QColor(palette.accent_text)
            colour.setAlphaF(_DARK_BOX_ALPHA)
        pen = QPen(colour)
        pen.setWidth(1)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(
            QRectF(box).adjusted(0.5, 0.5, -0.5, -0.5), _ARROW_BOX_RADIUS_PX, _ARROW_BOX_RADIUS_PX
        )
        painter.restore()


def _name_text(name: str, depth: int, is_group: bool, expanded: bool) -> str:
    """
    What a name cell shows: indented by depth, a group with its arrow.

    A step of the sequence itself that is not a group reads exactly as its name.
    """
    prefix = _INDENT * depth
    if not is_group:
        return prefix + name
    arrow = _FOLDED_ARROW
    if expanded:
        arrow = _UNFOLDED_ARROW
    return f"{prefix}{_ARROW_LEAD}{arrow} {name}"


def _set_brush_if_changed(item: QTableWidgetItem, role: Qt.ItemDataRole, color: str | None) -> None:
    """Set a cell's colour role to `color` (None: the table's own), unless it already is."""
    current = item.data(role)
    current_name = None
    if isinstance(current, QBrush):
        current_name = current.color().name().lower()
    if color is None:
        if current is not None:
            item.setData(role, None)
        return
    if current_name != QColor(color).name().lower():
        item.setData(role, QBrush(QColor(color)))


def read_only(item: QTableWidgetItem) -> QTableWidgetItem:
    item.setFlags(item.flags() ^ Qt.ItemFlag.ItemIsEditable)
    return item


class StepTableContent(QWidget):
    """Three columns: Step name (bold), Description, Result.

    Sizing: the name is draggable, the result is fixed and narrow, and the
    description stretches into what is left - so the one column with real prose
    in it gets the room. Rows are sized to their contents, so a description that
    wraps onto three lines gets a row three lines tall instead of being clipped.
    """

    #: Right-click "Open recipe in text editor".
    open_recipe_requested = Signal()
    #: Right-click "Open Python file", with the row's `StepSource.python_file`.
    open_python_file_requested = Signal(str)
    #: A click in the name or description of a row that is not a group's fold
    #: control. pypts does not use it; the Recipe Editor v2 selects the step.
    row_clicked = Signal(int)
    #: pypts (YAML panel on): a click on a step's name or Result, with the
    #: row's step id - the window shows that step's picture or card (gui.md §19).
    step_clicked = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self._dark = False
        self._running = False
        #: The run's last result per step that was not SKIP - what a SKIP
        #: (a stopped or halted pass) shows instead. Emptied when a run starts.
        self._kept_outcomes: dict[UUID, StepOutcome] = {}
        self.table = QTableWidget()
        self.table.setObjectName("stepTable")
        self.table.setColumnCount(3)
        self.table.setHorizontalHeaderLabels(["Step name", "Description", "Result"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)

        # Qt's own selection is off: it paints the whole row, the Result cell
        # included, and a selection tint over a verdict chip is a different
        # PASS green on the row that happens to be selected. The click
        # highlight below is painted per cell instead, so the chips are left
        # exactly as `_state_item()` made them.
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)

        # Long text wraps onto more lines instead of being cut off with an
        # ellipsis - which is what makes the row heights below worth having.
        self.table.setWordWrap(True)
        self.table.setTextElideMode(Qt.TextElideMode.ElideNone)

        # Rows grow to fit what is in them, and keep doing so afterwards: the
        # description rewraps whenever the window or a column is resized, and
        # ResizeToContents is what re-measures the row when it does.
        self.table.verticalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )

        # The description takes every pixel the other two do not: it is the
        # column whose text actually wraps.
        header = self.table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, _NAME_WIDTH)
        self.table.setColumnWidth(2, _RESULT_WIDTH)
        # The box round a group's fold arrow.
        self._name_delegate = _FoldArrowDelegate(self.table)
        self.table.setItemDelegateForColumn(0, self._name_delegate)

        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.addWidget(self.table)

        # The panel. Resting the pointer HOVER_DELAY_MS on a step's name or
        # description opens it; it closes when the pointer is neither on that
        # row, nor on the panel, nor on its way between the two. The pointer is
        # *looked at* on a timer rather than followed through enter and leave
        # events: the panel is a window of its own, and moving onto it to
        # scroll is exactly a leave the table would otherwise act on. A click
        # does not open it - a click shows the step on the right (§19).
        self.yaml_popup = StepYamlPopup(self)
        self.table.cellClicked.connect(self._clicked_cell)
        #: Where the last mouse press landed, in viewport coordinates - what tells
        #: a click on a group's arrow from a click elsewhere on its name.
        self._press_position: QPoint | None = None
        self.table.viewport().installEventFilter(self)
        self.table.cellDoubleClicked.connect(self._double_clicked_cell)
        # cellEntered needs mouse tracking: without it Qt reports a cell only
        # while a button is held.
        self.table.setMouseTracking(True)
        self.table.cellEntered.connect(self._entered_cell)
        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.setInterval(HOVER_DELAY_MS)
        self._hover_timer.timeout.connect(self._hover_rested)
        # The row the pointer is resting on, -1 for none.
        self._hover_row = -1

        # Open recipe / Open Python file, Expand all / Collapse all.
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)
        self._pointer_timer = QTimer(self)
        self._pointer_timer.setInterval(_POINTER_CHECK_MS)
        self._pointer_timer.timeout.connect(self._check_pointer)

        # The row the panel is open on, and therefore the row the highlight is
        # painted on: -1 for none. One row at a time - the panel shows one step.
        self._active_row = -1
        # Where the click was, in global coordinates: one end of the corridor
        # the pointer may cross to reach the panel.
        self._clicked_at = QPoint()

        # Engineering mode. The selected rows, and the row a Shift-click
        # extends a range from (-1 for none).
        self._engineering = False
        self._selected_rows: set[int] = set()
        self._anchor_row = -1
        # Set by a tick box changing, read by the click that changed it: Qt
        # emits itemChanged and then cellClicked for the same release, and a
        # click on a tick box must not also move the selection.
        self._tick_just_changed = False
        self.table.itemChanged.connect(self._item_changed)

        # Whether a rest opens the YAML panel. Always on in pypts; the Recipe
        # Editor v2 shows the YAML beside the table and turns it off.
        self._click_panel = True
        #: Called with the right-click menu and its row (-1 below the rows),
        #: to add entries of a tool's own. None in pypts.
        self.context_menu_extender: Callable[[QMenu, int], None] | None = None

    # --- Filling ---------------------------------------------------------------

    def show_sequence(
        self, sequence: SequenceSummary, yaml_sources: tuple[StepSource, ...] = ()
    ) -> None:
        """
        One row per step, Result 'Pending', the step id stored in the row.

        `yaml_sources` is one `StepSource` per row, in the same order, from
        `recipe.step_source`. It is optional and may be short: a row without one
        simply has no panel, which is what a recipe the GUI could not read back
        off disk gets.
        """
        self.stop_hover()
        self.hide_yaml_popup()
        self.table.setRowCount(len(sequence.steps))
        depths = [step.depth for step in sequence.steps]
        for row, number in enumerate(step_numbers(depths)):
            self.table.setVerticalHeaderItem(row, QTableWidgetItem(number))
        for row, step in enumerate(sequence.steps):
            name_item = read_only(QTableWidgetItem(step.step_name))
            name_item.setData(Qt.ItemDataRole.UserRole, str(step.step_id))
            name_item.setData(_NAME_ROLE, step.step_name)
            name_item.setData(_DEPTH_ROLE, step.depth)
            name_item.setData(_GROUP_ROLE, step.is_group)
            name_item.setData(_EXPANDED_ROLE, False)
            name_item.setText(_name_text(step.step_name, step.depth, step.is_group, False))
            if row < len(yaml_sources):
                name_item.setData(_YAML_ROLE, yaml_sources[row])
            name_font = name_item.font()
            name_font.setBold(True)
            name_item.setFont(name_font)
            self.table.setItem(row, 0, name_item)

            self.table.setItem(row, 1, read_only(QTableWidgetItem(step.description)))
            self.table.setItem(row, 2, self._pending_item())

        # Every group starts folded.
        self._apply_folding()

        # New rows: nothing selected, everything ticked.
        self._selected_rows = set()
        self._anchor_row = -1
        if self._engineering:
            self._add_tick_boxes()

        # ResizeToContents keeps the heights right from here on; this one call
        # is for right now, before the table has been laid out and while the
        # stretch column still has its pre-layout width.
        self.table.resizeRowsToContents()

    def clear(self) -> None:
        """No rows at all - the recipe was unloaded."""
        self.stop_hover()
        self.hide_yaml_popup()
        self.table.setRowCount(0)
        self._selected_rows = set()
        self._anchor_row = -1

    # --- Folding ---------------------------------------------------------------

    def is_group_row(self, row: int) -> bool:
        item = self.table.item(row, 0)
        return item is not None and bool(item.data(_GROUP_ROLE))

    def is_expanded(self, row: int) -> bool:
        item = self.table.item(row, 0)
        return item is not None and bool(item.data(_EXPANDED_ROLE))

    def set_expanded(self, row: int, expanded: bool) -> None:
        """Unfold or fold one group row. A row that is not a group is left alone."""
        if not self.is_group_row(row):
            return
        self._mark_expanded(row, expanded)
        self._apply_folding()

    def toggle_row(self, row: int) -> None:
        self.set_expanded(row, not self.is_expanded(row))

    def has_groups(self) -> bool:
        """Whether any row folds - what the Fold all / Unfold all buttons need."""
        return any(self.is_group_row(row) for row in range(self.table.rowCount()))

    def expand_all(self) -> None:
        self._set_all_expanded(True)

    def collapse_all(self) -> None:
        self._set_all_expanded(False)

    def _set_all_expanded(self, expanded: bool) -> None:
        for row in range(self.table.rowCount()):
            if self.is_group_row(row):
                self._mark_expanded(row, expanded)
        self._apply_folding()

    def _mark_expanded(self, row: int, expanded: bool) -> None:
        """The flag and the arrow, which say the same thing."""
        item = self.table.item(row, 0)
        if item is None:
            return
        item.setData(_EXPANDED_ROLE, expanded)
        name = item.data(_NAME_ROLE)
        item.setText(_name_text(name, int(item.data(_DEPTH_ROLE) or 0), True, expanded))

    def _apply_folding(self) -> None:
        """
        Hide every row under a folded group, show every other one.

        One pass down the table: rows are in call-tree order, so a group's rows
        are the ones after it that are deeper than it. After a folded group,
        everything deeper than it is hidden; the first row at its depth or
        shallower ends the fold.
        """
        folded_at: int | None = None
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            depth = 0
            if item is not None:
                depth = int(item.data(_DEPTH_ROLE) or 0)
            if folded_at is not None and depth > folded_at:
                self.table.setRowHidden(row, True)
                continue
            folded_at = None
            self.table.setRowHidden(row, False)
            if self.is_group_row(row) and not self.is_expanded(row):
                folded_at = depth
        if self._active_row >= 0 and self.table.isRowHidden(self._active_row):
            self.hide_yaml_popup()

    def _visible_row_for(self, row: int) -> int:
        """The row itself, or the nearest group above it that is showing."""
        if not self.table.isRowHidden(row):
            return row
        item = self.table.item(row, 0)
        depth = 0
        if item is not None:
            depth = int(item.data(_DEPTH_ROLE) or 0)
        for above in range(row - 1, -1, -1):
            above_item = self.table.item(above, 0)
            if above_item is None:
                continue
            above_depth = int(above_item.data(_DEPTH_ROLE) or 0)
            if above_depth < depth:
                if not self.table.isRowHidden(above):
                    return above
                depth = above_depth
        return row

    def _show_context_menu(self, position: QPoint) -> None:
        menu = self._build_context_menu(self.table.rowAt(position.y()))
        menu.exec(self.table.viewport().mapToGlobal(position))

    def _build_context_menu(self, row: int) -> QMenu:
        """The right-click menu for `row`, -1 when the click was below the rows."""
        menu = QMenu(self.table)
        open_recipe = menu.addAction("Open recipe in text editor")
        open_recipe.setEnabled(self.table.rowCount() > 0)
        open_recipe.triggered.connect(lambda _checked=False: self.open_recipe_requested.emit())

        python_file = self._python_file(row)
        open_python = menu.addAction("Open Python file")
        open_python.setEnabled(bool(python_file))
        if python_file:
            open_python.setToolTip(python_file)
            open_python.triggered.connect(
                lambda _checked=False: self.open_python_file_requested.emit(python_file)
            )
        menu.setToolTipsVisible(True)

        menu.addSeparator()
        expand = menu.addAction("Expand all")
        collapse = menu.addAction("Collapse all")
        expand.triggered.connect(lambda _checked=False: self.expand_all())
        collapse.triggered.connect(lambda _checked=False: self.collapse_all())
        if self.context_menu_extender is not None:
            self.context_menu_extender(menu, row)
        return menu

    def _python_file(self, row: int) -> str:
        """The row's `StepSource.python_file`; "" for no row, or a row without one."""
        if row < 0:
            return ""
        item = self.table.item(row, 0)
        if item is None:
            return ""
        source = item.data(_YAML_ROLE)
        if not isinstance(source, StepSource):
            return ""
        return source.python_file

    def reset_to_pending(self) -> None:
        """Back to 'Pending' everywhere - a new run starts from a clean table."""
        self._kept_outcomes = {}
        self.hide_yaml_popup()
        for row in range(self.table.rowCount()):
            self.table.setItem(row, 2, self._pending_item())

    # --- The click panel -------------------------------------------------------

    def set_running(self, running: bool) -> None:
        """
        Whether a recipe is executing - a hold included: paused is still running.

        The start of a run closes the panel, since every row is about to be
        reset; after that a rest opens it during the run as between runs. A
        run only rewrites the Result column, which neither the panel nor the
        row highlight touches. The engineering selection is what the gate
        freezes.

        The table goes grey for the run: the `running` property switches the
        stylesheet's `QTableWidget#stepTable[running="true"]` rule on, and a
        property change needs a re-polish to be seen.
        """
        self._running = running
        if running:
            self.stop_hover()
            self.hide_yaml_popup()
        self.table.setProperty("running", running)
        self.table.style().unpolish(self.table)
        self.table.style().polish(self.table)
        self.table.viewport().update()
        if self._engineering:
            # Frozen, not cleared: the same selection is there to run again.
            self._set_tick_boxes_enabled(not running)

    def hide_yaml_popup(self) -> None:
        """Close the panel and drop the row highlight - they are one gesture."""
        self._pointer_timer.stop()
        self.yaml_popup.hide()
        self._clear_highlight()

    def _clicked_cell(self, row: int, column: int) -> None:
        """
        A click anywhere on a row - name, description or Result: close the
        panel and emit `step_clicked`, which shows the step on the right
        (gui.md §19). A group's name is the exception: it folds the group.

        The YAML panel never opens on a click; it opens on a rest (`_entered_cell`).
        """
        self.stop_hover()
        if self._engineering:
            on_arrow = column == 0 and self.is_group_row(row) and self._press_on_arrow(row)
            if on_arrow and not self._tick_just_changed:
                # The arrow folds in engineering mode too; the rest of the row selects.
                self.hide_yaml_popup()
                self.toggle_row(row)
                return
            self._engineering_click(row)
            return
        if column == 0 and self.is_group_row(row):
            # A group's name is its fold control - during a run too.
            self.hide_yaml_popup()
            self.toggle_row(row)
            return
        if not self._click_panel:
            # The Recipe Editor v2's selection: name and description select.
            if column not in _POPUP_COLUMNS:
                self.hide_yaml_popup()
                return
            self.highlight_row(row)
            self.row_clicked.emit(row)
            return
        self.hide_yaml_popup()
        self.step_clicked.emit(self._row_step_id(row))

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt virtual
        """Note where each mouse press on the table lands; never consumes it."""
        if (
            watched is self.table.viewport()
            and event.type() == QEvent.Type.MouseButtonPress
            and isinstance(event, QMouseEvent)
        ):
            self._press_position = event.position().toPoint()
        return super().eventFilter(watched, event)

    def _press_on_arrow(self, row: int) -> bool:
        """Whether the last press landed on `row`'s fold arrow (a group's name cell)."""
        if self._press_position is None:
            return False
        left, right = self.arrow_span(row)
        return left <= self._press_position.x() <= right

    def arrow_span(self, row: int) -> tuple[int, int]:
        """
        The fold arrow of a group row, as (left, right) in viewport x: the box
        drawn round it (`arrow_box()`), a pixel either side.
        """
        box = self.arrow_box(row)
        return box.left() - _ARROW_SLACK_PX, box.right() + _ARROW_SLACK_PX

    def arrow_box(self, row: int) -> QRect:
        """The box round `row`'s fold arrow, in viewport coordinates."""
        index = self.table.model().index(row, 0)
        option = QStyleOptionViewItem()
        # PySide6's stubs do not declare the field; see the module's arrow_box().
        option.rect = self.table.visualRect(index)  # type: ignore[attr-defined]
        self._name_delegate.initStyleOption(option, index)
        item = self.table.item(row, 0)
        if item is None:
            depth = 0
        else:
            depth = item.data(_DEPTH_ROLE) or 0
        return arrow_box(option, self.table, depth)

    # --- The hover that opens the panel ---------------------------------------

    def _entered_cell(self, row: int, column: int) -> None:
        """
        The pointer reached a cell. On a name or description, start the rest
        that opens the panel - unless it is already open on that row, or the
        rest is already running for it. On the Result, no rest.
        """
        if self._engineering or not self._click_panel:
            return
        if column not in _POPUP_COLUMNS:
            self.stop_hover()
            return
        if row == self._active_row and self.yaml_popup.isVisible():
            return
        if row == self._hover_row and self._hover_timer.isActive():
            return
        self._hover_row = row
        self._hover_timer.start()

    def stop_hover(self) -> None:
        """Forget a rest in progress. The panel, if open, stays."""
        self._hover_timer.stop()
        self._hover_row = -1

    def _hover_rested(self) -> None:
        """
        The rest is over. Open the panel - if the pointer is still on that
        row's name or description: it may have left the table, which Qt does
        not report as a cell.
        """
        row = self._hover_row
        self._hover_row = -1
        if row < 0 or row >= self.table.rowCount() or self.table.isRowHidden(row):
            return
        if not self._row_rect(row).contains(QCursor.pos()):
            log.debug("Step table rest on row %d: the pointer left, no panel.", row)
            return
        self.open_yaml_popup(row)

    def open_yaml_popup(self, row: int) -> None:
        """
        Highlight `row` and show its YAML beside the pointer.

        The one place that opens the panel, so it carries the no-fragment case
        too rather than trusting every caller to have checked. It opens during
        a run as well.
        """
        item = self.table.item(row, 0)
        source = None
        if item is not None:
            source = item.data(_YAML_ROLE)
        if not isinstance(source, StepSource) or not source.text:
            log.debug("Step table row %d: no recipe text for this row.", row)
            self.hide_yaml_popup()
            return
        self._highlight_row(row)
        self._clicked_at = QCursor.pos()
        self.yaml_popup.show_for(
            source.text,
            source.first_line,
            source.last_line,
            self._clicked_at.x(),
            self._clicked_at.y(),
        )
        self._pointer_timer.start()
        if source.highlights:
            log.debug(
                "Step table row %d: panel shown, lines %d-%d highlighted.",
                row,
                source.first_line,
                source.last_line,
            )
        else:
            log.debug("Step table row %d: panel shown, a whole sequence.", row)

    def _double_clicked_cell(self, row: int, column: int) -> None:
        """
        A double-click on a group row folds or unfolds it - once.

        A double-click arrives as a click followed by a double-click. On the name
        the click has already toggled the group, so the double-click adds nothing;
        on the description or the Result the click showed the step on the right,
        and this toggles.

        In engineering mode a click selects, so the double-click is the only
        fold control, on every column.
        """
        if not self.is_group_row(row):
            return
        if column == 0 and not self._engineering:
            return
        self.hide_yaml_popup()
        self.toggle_row(row)

    def _check_pointer(self) -> None:
        """The timer's tick: close the panel once the pointer has wandered off."""
        self.pointer_moved_to(QCursor.pos())

    def pointer_moved_to(self, global_position: QPoint) -> None:
        """
        Keep the panel while the pointer is where the gesture allows; close it otherwise.

        Allowed: the row's name and description cells, the panel itself - so
        the wheel can scroll it - and the corridor between where the pointer
        rested and the panel's nearest corner, so the way there does not close
        it. Anything else - another row, the Result column, outside the table -
        ends the gesture; resting on the next row opens it there in turn.
        """
        if not self.yaml_popup.isVisible() or self._active_row < 0:
            self.hide_yaml_popup()
            return
        if self._row_rect(self._active_row).contains(global_position):
            return
        panel = self.yaml_popup.frameGeometry()
        if panel.contains(global_position):
            return
        if self._corridor(panel).contains(global_position):
            return
        self.hide_yaml_popup()

    def _row_rect(self, row: int) -> QRect:
        """The row's name and description cells, in global coordinates."""
        area = QRect()
        viewport = self.table.viewport()
        for column in _POPUP_COLUMNS:
            item = self.table.item(row, column)
            if item is None:
                continue
            cell = self.table.visualItemRect(item)
            area = area.united(QRect(viewport.mapToGlobal(cell.topLeft()), cell.size()))
        return area

    def _corridor(self, panel: QRect) -> QRect:
        """The box between the click and the panel's corner nearest to it."""
        corner_x = panel.left()
        if self._clicked_at.x() > panel.center().x():
            corner_x = panel.right()
        corner_y = panel.top()
        if self._clicked_at.y() > panel.center().y():
            corner_y = panel.bottom()
        box = QRect(self._clicked_at, QPoint(corner_x, corner_y)).normalized()
        return box.adjusted(-_CORRIDOR_SLACK, -_CORRIDOR_SLACK, _CORRIDOR_SLACK, _CORRIDOR_SLACK)

    def set_click_panel_enabled(self, enabled: bool) -> None:
        """
        Whether the YAML panel opens on a rest and a click emits `step_clicked`
        (pypts: always). Off, there is no panel, and a click on the name or the
        description highlights the row and emits `row_clicked` instead.
        """
        self._click_panel = enabled
        if not enabled:
            self.stop_hover()
            self.hide_yaml_popup()

    def set_result_column_visible(self, visible: bool) -> None:
        """Show or hide the Result column (pypts: always shown; Recipe Editor v2 hides it)."""
        self.table.setColumnHidden(2, not visible)

    def highlight_row(self, row: int) -> None:
        """The click highlight on `row`, for a tool that selects rows itself."""
        self._highlight_row(row)

    def clear_highlight(self) -> None:
        self._clear_highlight()

    def _highlight_row(self, row: int) -> None:
        """
        Tint the row the panel is open on, in the row-number column's own blue.

        The Result cell is skipped - see `_POPUP_COLUMNS`.
        """
        self._clear_highlight()
        tint = QColor(get_palette(self._dark).header_background)
        for column in _POPUP_COLUMNS:
            item = self.table.item(row, column)
            if item is not None:
                item.setBackground(tint)
        self._active_row = row

    def _clear_highlight(self) -> None:
        """Back to the table's own painting: no brush at all, not a white one."""
        if self._active_row < 0:
            return
        for column in _POPUP_COLUMNS:
            item = self.table.item(self._active_row, column)
            if item is not None:
                item.setData(Qt.ItemDataRole.BackgroundRole, None)
        self._active_row = -1

    # --- Engineering mode ------------------------------------------------------

    @property
    def engineering_mode(self) -> bool:
        return self._engineering

    def set_engineering_mode(self, on: bool) -> None:
        """
        Switch the picker on or off. Either way it starts clean.

        On: the click panel closes and stays off, every name cell gets a ticked
        tick box. Off: tick boxes, grey and selection are all removed, and the
        table is the ordinary one again.
        """
        if on == self._engineering:
            return
        self.stop_hover()
        self.hide_yaml_popup()
        self._selected_rows = set()
        self._anchor_row = -1
        self._engineering = on
        if on:
            self._add_tick_boxes()
        else:
            self._remove_tick_boxes()
        log.debug("Step table engineering mode: %s.", on)

    def retest_exclusions(self) -> tuple[UUID, ...] | None:
        """
        What Space leaves out: every row that is not to run, in row order.

        A step runs when it is selected and ticked. A group runs when anything
        under it runs - it is the way in - or, with nothing under it, when it
        is selected and ticked itself. None when nothing would run at all.
        """
        row_count = self.table.rowCount()
        runs = [False] * row_count
        # Bottom-up, so a group's verdict can read its rows' verdicts.
        for row in range(row_count - 1, -1, -1):
            chosen = row in self._selected_rows and self._is_ticked(row)
            descendants = self._descendant_rows(row)
            if descendants:
                runs[row] = any(runs[child] for child in descendants)
            else:
                runs[row] = chosen
        if not any(runs):
            return None
        excluded = []
        for row in range(row_count):
            if not runs[row]:
                excluded.append(self._row_step_id(row))
        return tuple(excluded)

    def left_out_exclusions(self) -> tuple[UUID, ...]:
        """What Start leaves out: every unticked row, in row order. () outside the mode."""
        if not self._engineering:
            return ()
        excluded = []
        for row in range(self.table.rowCount()):
            if not self._is_ticked(row):
                excluded.append(self._row_step_id(row))
        return tuple(excluded)

    def selected_rows(self) -> list[int]:
        return sorted(self._selected_rows)

    def is_ticked(self, row: int) -> bool:
        return self._is_ticked(row)

    def set_ticked(self, row: int, ticked: bool) -> None:
        """Tick or untick one row as a click on its box would - cascade included."""
        item = self.table.item(row, 0)
        if item is None or not self._engineering:
            return
        state = Qt.CheckState.Unchecked
        if ticked:
            state = Qt.CheckState.Checked
        item.setCheckState(state)
        # Not a click on the box, so no click is coming to be swallowed.
        self._tick_just_changed = False

    def _engineering_click(
        self, row: int, modifiers: Qt.KeyboardModifier | None = None
    ) -> None:
        """
        One click in engineering mode: the selection, never the panel.

        Plain click: this row alone. Ctrl: this row in or out. Shift: every
        showing row from the last plain or Ctrl click to this one. A group row
        takes everything under it along. `modifiers` is read off the keyboard
        when not given - a test gives it.
        """
        if self._tick_just_changed:
            # The click landed on a tick box; _item_changed() has dealt with it.
            self._tick_just_changed = False
            return
        if self._running:
            log.debug("Step table click on row %d: the selection is frozen during a run.", row)
            return
        if modifiers is None:
            modifiers = QApplication.keyboardModifiers()
        if modifiers & Qt.KeyboardModifier.ShiftModifier and self._anchor_row >= 0:
            first = min(self._anchor_row, row)
            last = max(self._anchor_row, row)
            chosen: set[int] = set()
            for in_range in range(first, last + 1):
                if not self.table.isRowHidden(in_range):
                    chosen.add(in_range)
                    chosen.update(self._descendant_rows(in_range))
            self._selected_rows = chosen
        elif modifiers & Qt.KeyboardModifier.ControlModifier:
            rows = {row}
            rows.update(self._descendant_rows(row))
            if row in self._selected_rows:
                self._selected_rows -= rows
            else:
                self._selected_rows |= rows
            self._anchor_row = row
        else:
            self._selected_rows = {row}
            self._selected_rows.update(self._descendant_rows(row))
            self._anchor_row = row
        for any_row in range(self.table.rowCount()):
            self._paint_engineering_row(any_row)
        # One full repaint, so no cell is left showing the old tint.
        self.table.viewport().update()
        log.debug("Step table selection: %d rows.", len(self._selected_rows))

    def _item_changed(self, item: QTableWidgetItem) -> None:
        """
        A tick box was clicked: cascade it and repaint.

        Unticking a row unticks everything under it; ticking one ticks
        everything under it and every group above it, so a ticked step is never
        hidden inside an unticked group. Every other itemChanged - a background,
        a font - is told apart by _TICK_ROLE and ignored.
        """
        if not self._engineering or item.column() != 0:
            return
        if item.data(Qt.ItemDataRole.CheckStateRole) is None:
            return
        ticked = item.checkState() == Qt.CheckState.Checked
        if ticked == bool(item.data(_TICK_ROLE)):
            return
        self._tick_just_changed = True
        # The click that caused this, if any, is handled before the event loop
        # turns again; a tick changed from the keyboard has no click to follow.
        QTimer.singleShot(0, self._forget_tick_change)
        row = item.row()
        rows = [row]
        rows.extend(self._descendant_rows(row))
        if ticked:
            rows.extend(self._ancestor_rows(row))
        self.table.blockSignals(True)
        try:
            for changed in rows:
                self._store_tick(changed, ticked)
        finally:
            self.table.blockSignals(False)
        word = "unticked"
        if ticked:
            word = "ticked"
        log.debug("Step table row %d %s, with %d more.", row, word, len(rows) - 1)

    def _forget_tick_change(self) -> None:
        self._tick_just_changed = False

    def _add_tick_boxes(self) -> None:
        self.table.blockSignals(True)
        try:
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 0)
                if item is None:
                    continue
                if not self._running:
                    item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                self._store_tick(row, True)
        finally:
            self.table.blockSignals(False)

    def _remove_tick_boxes(self) -> None:
        self.table.blockSignals(True)
        try:
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 0)
                if item is None:
                    continue
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                # No check state at all is what makes Qt stop drawing the box.
                item.setData(Qt.ItemDataRole.CheckStateRole, None)
                item.setData(_TICK_ROLE, None)
                self._paint_engineering_row(row)
        finally:
            self.table.blockSignals(False)

    def _set_tick_boxes_enabled(self, enabled: bool) -> None:
        self.table.blockSignals(True)
        try:
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 0)
                if item is None:
                    continue
                if enabled:
                    item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                else:
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
        finally:
            self.table.blockSignals(False)

    def _store_tick(self, row: int, ticked: bool) -> None:
        """Qt's check state and _TICK_ROLE, set together, then the row repainted."""
        item = self.table.item(row, 0)
        if item is None:
            return
        state = Qt.CheckState.Unchecked
        if ticked:
            state = Qt.CheckState.Checked
        item.setCheckState(state)
        item.setData(_TICK_ROLE, ticked)
        self._paint_engineering_row(row)

    def _is_ticked(self, row: int) -> bool:
        """Outside engineering mode every row counts as ticked."""
        item = self.table.item(row, 0)
        if item is None or item.data(_TICK_ROLE) is None:
            return True
        return bool(item.data(_TICK_ROLE))

    def _paint_engineering_row(self, row: int) -> None:
        """
        Name and description: the selection tint and the grey of an unticked row.

        The Result cell is left alone, as by the click highlight - its
        background is the verdict chip. Outside engineering mode this puts the
        two cells back to the table's own painting.

        Colours only: the text itself - font, wording - never changes, so a
        row keeps its exact size and place. Only what differs is written,
        because every write is a dataChanged and the rows are sized to their
        contents.
        """
        selected = self._engineering and row in self._selected_rows
        greyed = self._engineering and not self._is_ticked(row)
        palette = get_palette(self._dark)
        background = None
        if selected:
            background = palette.engineering_selection
        foreground = None
        if greyed:
            foreground = palette.text_muted
        for column in _POPUP_COLUMNS:
            item = self.table.item(row, column)
            if item is None:
                continue
            _set_brush_if_changed(item, Qt.ItemDataRole.BackgroundRole, background)
            _set_brush_if_changed(item, Qt.ItemDataRole.ForegroundRole, foreground)

    def _descendant_rows(self, row: int) -> list[int]:
        """Every row under a group - the following rows that are deeper. [] for a step."""
        if not self.is_group_row(row):
            return []
        depth = self._row_depth(row)
        rows = []
        for below in range(row + 1, self.table.rowCount()):
            if self._row_depth(below) <= depth:
                break
            rows.append(below)
        return rows

    def _ancestor_rows(self, row: int) -> list[int]:
        """Every group this row sits inside, nearest first."""
        depth = self._row_depth(row)
        rows = []
        for above in range(row - 1, -1, -1):
            if depth == 0:
                break
            above_depth = self._row_depth(above)
            if above_depth < depth:
                rows.append(above)
                depth = above_depth
        return rows

    def _row_depth(self, row: int) -> int:
        item = self.table.item(row, 0)
        if item is None:
            return 0
        return int(item.data(_DEPTH_ROLE) or 0)

    def _row_step_id(self, row: int) -> UUID:
        item = self.table.item(row, 0)
        if item is None:
            raise LookupError(f"Step table row {row} has no name cell.")
        return UUID(str(item.data(Qt.ItemDataRole.UserRole)))

    # --- Updating, by step id --------------------------------------------------

    def mark_running(self, event: StepStarted) -> None:
        row = self._find_row(event.step_id)
        if row is None:
            return
        item = self._state_item(_RUNNING_TEXT)
        font = item.font()
        font.setBold(True)
        item.setFont(font)
        self.table.setItem(row, 2, item)
        # A step inside a folded group stays folded: the table follows the run to
        # the group row that is showing instead.
        self._scroll_to_row(row)

    def scroll_to_step(self, step_id: UUID) -> None:
        """Bring a step's row into view - the Summary tab's failure links (gui.md §14)."""
        row = self._find_row(step_id)
        if row is not None:
            self._scroll_to_row(row)

    def _scroll_to_row(self, row: int) -> None:
        """The row into view - or, folded away, the group row that is showing."""
        shown_item = self.table.item(self._visible_row_for(row), 0)
        if shown_item is not None:
            self.table.scrollToItem(shown_item, QAbstractItemView.ScrollHint.EnsureVisible)

    def show_outcome(self, outcome: StepOutcome) -> None:
        """
        A step's result on its row. Within one run a SKIP never replaces a
        result the row already has - an engineering pass that was stopped
        leaves the earlier passes' results showing.
        """
        row = self._find_row(outcome.step_id)
        if row is None:
            return
        if outcome.result is ResultType.SKIP:
            kept = self._kept_outcomes.get(outcome.step_id)
            if kept is not None:
                outcome = kept
        else:
            self._kept_outcomes[outcome.step_id] = outcome
        item = self._state_item(str(outcome.result))
        # The reason first, then the values - on every verdict, so a PASS row
        # says what was measured too.
        tooltip_lines = describe_step_values(
            dict(outcome.inputs), dict(outcome.outputs), dict(outcome.expectations)
        )
        if outcome.error_info:
            tooltip_lines.insert(0, outcome.error_info)
        if tooltip_lines:
            item.setToolTip("\n".join(tooltip_lines))
        self.table.setItem(row, 2, item)

    # --- Theme -----------------------------------------------------------------

    def set_dark(self, dark: bool) -> None:
        """
        Repaint the Result column for the new theme.

        The chips are the one thing in this table the stylesheet cannot reach -
        they are set per item - so a theme change has to come through here or the
        verdicts keep the old theme's colours for the rest of the run. The state
        each row is in is read back from the cell's own text: it is the verdict
        name, or Pending / Running..., which is exactly the chip key.
        """
        # The click highlight is painted in the outgoing theme's blue, so it
        # goes with the theme rather than being repainted: the panel it belongs
        # to is a momentary thing, and a theme switch ends the gesture.
        self.hide_yaml_popup()
        self._dark = dark
        self._name_delegate.dark = dark
        self.yaml_popup.set_dark(dark)
        if self._engineering:
            for row in range(self.table.rowCount()):
                self._paint_engineering_row(row)
        for row in range(self.table.rowCount()):
            cell = self.table.item(row, 2)
            if cell is None:
                continue
            repainted = self._state_item(cell.text())
            repainted.setToolTip(cell.toolTip())
            self.table.setItem(row, 2, repainted)

    def _state_item(self, text: str) -> QTableWidgetItem:
        """One Result cell: the state's text on the current theme's chip."""
        chip = get_palette(self._dark).verdicts.get(text.upper().rstrip("."), None)
        if chip is None:
            chip = UNKNOWN_VERDICT
        item = read_only(QTableWidgetItem(text))
        item.setBackground(QColor(chip.background))
        item.setForeground(QColor(chip.text))
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        return item

    def _pending_item(self) -> QTableWidgetItem:
        return self._state_item(_PENDING_TEXT)

    def _find_row(self, step_id: UUID) -> int | None:
        """The UserRole scan. A miss is logged, not raised - the run goes on."""
        wanted = str(step_id)
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) == wanted:
                return row
        log.debug("No table row for step %s; a different sequence is displayed.", step_id)
        return None
