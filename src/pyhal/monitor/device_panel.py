"""
A device panel: one device of the HAL, its operations offered as forms a person fills in and
calls, each with its result beside it. Opened from the monitor window (double-click a device,
or select it and press *Open device panel*); one window per device.

**Generic.** The panel knows nothing of any driver. It opens the device and builds itself from
the `opened` answer: one box per operation, titled with its signature, its docstring under the
title, one field per parameter (the annotation and the default as the field's grey hint), a
*Call* button and the result. What is typed is read by the parameter's annotation
(`arguments.py`). A driver gets a useful panel by having type hints and docstrings on its
public methods, nothing more.

**What it sends.** `open` when the panel opens (and on *Open again*), `call` per *Call*,
`close` on *Close device*; each on a short connection of its own (`MonitorLink`). No check is
made that another client - a PyPTS run - is using the device: a call goes through whatever runs
(user decision 2026-12-02). Closing the panel sends nothing: the device stays open as the last
call left it (D36); *Close device* runs its teardown (a PSU's outputs go off), and the next
call opens it again.

**Threads.** As in window.py: every link call runs on a worker `threading.Thread`, which
reports back through a signal of `_PanelSignals`, so the slot runs on the GUI thread. One call
per operation at a time (its *Call* button is disabled while it runs); calls of different
operations may run together - the HAL takes them one at a time. A result that arrives after the
panel was closed is dropped.
"""

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QCloseEvent, QFontDatabase
from PySide6.QtWidgets import (
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from pyhal.monitor.arguments import (
    ArgumentError,
    build_call,
    field_hint,
    format_result,
    signature_text,
)
from pyhal.monitor.link import MonitorLink
from pyhal.protocol import messages

log = logging.getLogger(__name__)

#: The colours the panel uses, the window's own.
GREEN = "#2e9e44"
GREY = "#8a8a8a"
RED = "#e03030"

#: The height of one operation's result box, in lines of text.
RESULT_LINES = 6


class _PanelSignals(QObject):
    """The workers' way back to the GUI thread."""

    #: The device was opened: the Opened, or None and the error text.
    opened = Signal(object, str)
    #: A call ended: the operation, its result, the error text ("" when none), seconds taken.
    called = Signal(str, object, str, float)
    #: Close device ended: the error text ("" when none).
    device_closed = Signal(str)


class _OperationBox:
    """The widgets of one operation: its fields, its Call button and its result."""

    def __init__(self, description: dict[str, Any]) -> None:
        self.name = str(description.get("name", ""))
        self.parameters: list[dict[str, Any]] = list(description.get("parameters", []))
        self.box = QGroupBox(signature_text(description))
        layout = QVBoxLayout(self.box)
        doc = str(description.get("doc", "")).strip()
        if doc:
            doc_label = QLabel(doc)
            doc_label.setWordWrap(True)
            doc_label.setStyleSheet(f"color: {GREY};")
            doc_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(doc_label)
        self.fields: dict[str, QLineEdit] = {}
        if self.parameters:
            form = QFormLayout()
            for parameter in self.parameters:
                name = str(parameter.get("name", ""))
                field = QLineEdit()
                field.setPlaceholderText(field_hint(parameter))
                field.setToolTip(field_hint(parameter))
                label = name
                if parameter.get("required"):
                    label = name + " *"
                form.addRow(label, field)
                self.fields[name] = field
            layout.addLayout(form)
        row = QHBoxLayout()
        self.call_button = QPushButton("Call")
        row.addWidget(self.call_button)
        self.state_label = QLabel("")
        row.addWidget(self.state_label, 1)
        layout.addLayout(row)
        self.result_view = QPlainTextEdit()
        self.result_view.setReadOnly(True)
        self.result_view.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        line_height = self.result_view.fontMetrics().lineSpacing()
        self.result_view.setFixedHeight(line_height * RESULT_LINES + 12)
        self.result_view.setPlaceholderText("The result appears here.")
        layout.addWidget(self.result_view)

    def texts(self) -> dict[str, str]:
        return {name: field.text() for name, field in self.fields.items()}


class DevicePanel(QWidget):
    """The panel of one device on the HAL at 127.0.0.1:<link.port>."""

    def __init__(self, link: MonitorLink, device: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # A window of its own, also when it has the monitor as its parent (it closes with it).
        self.setWindowFlag(Qt.WindowType.Window, True)
        self.link = link
        self.device = device
        #: The operation boxes by operation name; empty until the device has opened.
        self.boxes: dict[str, _OperationBox] = {}
        #: The "no operations" line, when the device has none.
        self._empty_label: QLabel | None = None
        self._closed = False
        self._workers: list[threading.Thread] = []

        self._signals = _PanelSignals()
        self._signals.opened.connect(self._show_opened)
        self._signals.called.connect(self._show_result)
        self._signals.device_closed.connect(self._show_device_closed)

        self.setWindowTitle(f"{device} \N{EM DASH} HAL device panel")
        self._build()
        self.resize(720, 760)
        self.open_device()

    # --- the widgets ---------------------------------------------------------------

    def _build(self) -> None:
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        self.title_label = QLabel(f"<b>{self.device}</b>")
        header.addWidget(self.title_label)
        self.type_label = QLabel("")
        header.addWidget(self.type_label)
        header.addStretch(1)
        self.reopen_button = QPushButton("Open again")
        self.reopen_button.setToolTip("Open the device on the HAL again (or reuse it, if open).")
        self.reopen_button.clicked.connect(self.open_device)
        header.addWidget(self.reopen_button)
        self.close_device_button = QPushButton("Close device")
        self.close_device_button.setToolTip(
            "Close the device on the HAL: its teardown runs (outputs off). "
            "The next call opens it again."
        )
        self.close_device_button.clicked.connect(self.close_device)
        header.addWidget(self.close_device_button)
        layout.addLayout(header)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.status_label)

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.operations_widget = QWidget()
        self.operations_layout = QVBoxLayout(self.operations_widget)
        self.operations_layout.addStretch(1)
        self.scroll_area.setWidget(self.operations_widget)
        layout.addWidget(self.scroll_area, 1)

    def _set_status(self, text: str, colour: str) -> None:
        self.status_label.setText(text)
        self.status_label.setStyleSheet(f"color: {colour};")

    # --- open ----------------------------------------------------------------------

    def open_device(self) -> None:
        """Open the device on a worker; the panel fills when the HAL answers."""
        if self._closed:
            return
        self.reopen_button.setEnabled(False)
        self._set_status(f"Opening '{self.device}' on the HAL...", GREY)
        signals = self._signals
        link = self.link
        device = self.device

        def run() -> None:
            try:
                opened = link.open_device(device)
            except Exception as exc:
                log.debug("The panel of '%s' could not open it.", device, exc_info=True)
                signals.opened.emit(None, str(exc) or type(exc).__name__)
                return
            signals.opened.emit(opened, "")

        self._start_worker(f"HAL panel open {device}", run)

    def _show_opened(self, opened: messages.Opened | None, error: str) -> None:
        if self._closed:
            return
        self.reopen_button.setEnabled(True)
        if opened is None:
            self._set_status(f"Could not open '{self.device}': {error}", RED)
            return
        self.type_label.setText(f"({opened.device_type})")
        count = len(opened.signatures)
        self._set_status(
            f"Open on the HAL at 127.0.0.1:{self.link.port}: {count} operation(s). "
            "Closing this panel leaves the device open.",
            GREEN,
        )
        self._show_operations(opened.signatures)

    def _show_operations(self, signatures: list[dict[str, Any]]) -> None:
        """One box per operation; built again on every open, since the bench may have changed."""
        for box in self.boxes.values():
            box.box.setParent(None)
            box.box.deleteLater()
        self.boxes = {}
        if self._empty_label is not None:
            self._empty_label.setParent(None)
            self._empty_label.deleteLater()
            self._empty_label = None
        if not signatures:
            self._empty_label = QLabel("This device has no operations.")
            self._empty_label.setStyleSheet(f"color: {GREY};")
            self.operations_layout.insertWidget(0, self._empty_label)
            return
        for index, description in enumerate(signatures):
            box = _OperationBox(description)
            box.call_button.clicked.connect(self._call_pressed(box))
            self.operations_layout.insertWidget(index, box.box)
            self.boxes[box.name] = box

    # --- calls ---------------------------------------------------------------------

    def _call_pressed(self, box: _OperationBox) -> Callable[[], None]:
        def pressed() -> None:
            self.call(box.name)

        return pressed

    def call(self, operation: str) -> None:
        """Call the operation with what its fields hold, on a worker."""
        box = self.boxes.get(operation)
        if box is None or self._closed:
            return
        try:
            args, kwargs = build_call(box.parameters, box.texts())
        except ArgumentError as exc:
            self._show_call_text(box, f"Not called: {exc}", RED)
            return
        box.call_button.setEnabled(False)
        box.state_label.setText("running...")
        box.state_label.setStyleSheet(f"color: {GREY};")
        signals = self._signals
        link = self.link
        device = self.device

        def run() -> None:
            started = time.monotonic()
            try:
                value = link.call(device, operation, args, kwargs)
            except Exception as exc:
                log.debug(
                    "The panel's call of '%s' on '%s' failed.", operation, device, exc_info=True
                )
                seconds = time.monotonic() - started
                signals.called.emit(operation, None, str(exc) or type(exc).__name__, seconds)
                return
            signals.called.emit(operation, value, "", time.monotonic() - started)

        self._start_worker(f"HAL panel call {device}.{operation}", run)

    def _show_result(self, operation: str, value: object, error: str, seconds: float) -> None:
        if self._closed:
            return
        box = self.boxes.get(operation)
        if box is None:
            return
        box.call_button.setEnabled(True)
        stamp = time.strftime("%H:%M:%S")
        if error:
            box.state_label.setText(f"failed at {stamp} ({seconds:.2f} s)")
            self._show_call_text(box, error, RED)
        else:
            box.state_label.setText(f"returned at {stamp} ({seconds:.2f} s)")
            box.state_label.setStyleSheet(f"color: {GREEN};")
            box.result_view.setStyleSheet("")
            box.result_view.setPlainText(format_result(value))

    def _show_call_text(self, box: _OperationBox, text: str, colour: str) -> None:
        box.state_label.setStyleSheet(f"color: {colour};")
        box.result_view.setStyleSheet(f"color: {colour};")
        box.result_view.setPlainText(text)

    # --- close device --------------------------------------------------------------

    def close_device(self) -> None:
        """Close the device on the HAL (its teardown runs), on a worker."""
        if self._closed:
            return
        self.close_device_button.setEnabled(False)
        self._set_status(f"Closing '{self.device}'...", GREY)
        signals = self._signals
        link = self.link
        device = self.device

        def run() -> None:
            try:
                link.close_device(device)
            except Exception as exc:
                log.debug("The panel could not close '%s'.", device, exc_info=True)
                signals.device_closed.emit(str(exc) or type(exc).__name__)
                return
            signals.device_closed.emit("")

        self._start_worker(f"HAL panel close {device}", run)

    def _show_device_closed(self, error: str) -> None:
        if self._closed:
            return
        self.close_device_button.setEnabled(True)
        if error:
            self._set_status(f"Could not close '{self.device}': {error}", RED)
        else:
            self._set_status(
                f"'{self.device}' is closed: its teardown ran. The next call opens it again.",
                GREY,
            )

    # --- workers and closing -------------------------------------------------------

    def _start_worker(self, name: str, target: Callable[[], None]) -> threading.Thread:
        self._workers = [worker for worker in self._workers if worker.is_alive()]
        thread = threading.Thread(target=target, name=name, daemon=True)
        self._workers.append(thread)
        thread.start()
        return thread

    @property
    def closed(self) -> bool:
        """Whether the panel has been closed; a closed panel is not shown again."""
        return self._closed

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt's name
        """Sends nothing: the device stays open as the last call left it (D36)."""
        self._closed = True
        event.accept()

    def wait_for_workers(self, timeout: float) -> bool:
        """Wait for every worker of the panel, at most `timeout` s in all; True when all ended."""
        deadline = time.monotonic() + timeout
        for worker in list(self._workers):
            worker.join(max(deadline - time.monotonic(), 0.0))
        return not any(worker.is_alive() for worker in self._workers)
