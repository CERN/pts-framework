"""
The HAL monitor's Info window: the HAL's pid, version, bench file and log file, as the last
poll saw them. Opened from the menu bar's *Info*; not modal, kept by the window and updated
by every poll while it is open, so it is never stale. While no HAL answers every value is "-".
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout, QLabel, QVBoxLayout, QWidget

#: The window's width, in pixels; a longer path wraps.
INFO_WIDTH = 520


class InfoDialog(QDialog):
    """PID, version, bench file and log file of the HAL the monitor shows."""

    def __init__(self, port: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"HAL info \N{EM DASH} 127.0.0.1:{port}")
        self.setModal(False)
        self.pid_label = _value_label()
        self.version_label = _value_label()
        self.bench_label = _value_label()
        self.log_label = _value_label()

        form = QFormLayout()
        form.addRow("PID:", self.pid_label)
        form.addRow("Version:", self.version_label)
        form.addRow("Bench file:", self.bench_label)
        form.addRow("Log file:", self.log_label)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.close)

        column = QVBoxLayout(self)
        column.addLayout(form)
        column.addWidget(buttons)
        self.resize(INFO_WIDTH, self.sizeHint().height())

    def show_values(self, pid: str, version: str, bench: str, log: str) -> None:
        self.pid_label.setText(pid)
        self.version_label.setText(version)
        self.bench_label.setText(bench)
        self.log_label.setText(log)


def _value_label() -> QLabel:
    label = QLabel("-")
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setWordWrap(True)
    return label
