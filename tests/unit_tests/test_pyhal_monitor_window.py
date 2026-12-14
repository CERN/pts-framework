"""
Unit tests for the HAL monitor's window (src/pyhal/src/pyhal/monitor/window.py).

Each test runs a HalServer in threads of the test process, on a free port, with real driver
processes, as test_pyhal_monitor_link.py does; raw sockets stand in for the other clients.
The window runs offscreen (tests/conftest.py). Every test closes its window and waits for the
window's worker threads, so nothing is left running.
"""

import logging
import multiprocessing
import os
import socket
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, Qt, QTimer

from pyhal import connection_driver, hal_log
from pyhal.hal_log import TRACE
from pyhal.monitor import __main__ as monitor_main
from pyhal.monitor import log_section, style
from pyhal.monitor import window as window_module
from pyhal.monitor.window import MonitorWindow
from pyhal.protocol import codec, messages
from pyhal.server import HalServer

LOOPBACK = "pyhal.drivers.loopback.LoopbackDriver"
WAIT_MS = 20000


class Client:
    """One raw connection: reads the first message (hello) at once, then lines on request."""

    def __init__(self, port: int) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=30)
        self.stream = self.sock.makefile("rb")
        self.hello = self.receive()

    def receive(self):
        line = codec.read_line(self.stream)
        if line is None:
            return None
        return codec.decode(line, messages.HAL_KINDS)

    def request(self, kind: str, **fields):
        message = messages.build(messages.CLIENT_KINDS, kind, **fields)
        self.sock.sendall(codec.encode(message))
        return self.receive()

    def beat(self) -> None:
        """One `beat`: from then on the HAL counts this connection as a client."""
        self.sock.sendall(codec.encode(messages.Beat()))

    def close(self) -> None:
        self.stream.close()
        self.sock.close()


def _stop(hal: HalServer) -> None:
    """Stop a server with a shutdown, unless it has exited already."""
    if not hal._exited.is_set():
        try:
            client = Client(hal.port)
            if isinstance(client.hello, messages.Hello):
                client.request("shutdown")
            client.close()
        except OSError:
            pass
    waiter = threading.Thread(target=hal.serve_until_stopped)
    waiter.start()
    waiter.join(timeout=120)
    assert not waiter.is_alive(), "the HAL server did not exit"


def _free_port() -> int:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def _wait_for_status(spare: Client, condition, seconds: float = 10.0) -> messages.StatusReport:
    """Poll `status` on a spare connection until condition(report) holds: sync on the wire."""
    deadline = time.monotonic() + seconds
    while True:
        report = spare.request("status")
        assert isinstance(report, messages.StatusReport)
        if condition(report):
            return report
        assert time.monotonic() < deadline, f"status never matched: {report}"
        time.sleep(0.02)


def _wait_for_connections(hal: HalServer, count: int, seconds: float = 10.0) -> None:
    """Wait until the HAL has `count` connections: it has seen the others go."""
    deadline = time.monotonic() + seconds
    while True:
        with hal._lock:
            connections = len(hal._connections)
        if connections == count:
            return
        assert time.monotonic() < deadline, f"the HAL still has {connections} connection(s)"
        time.sleep(0.02)


def _marking_bench(tmp_path: Path) -> tuple[str, Path]:
    marks = tmp_path / "marks.txt"
    text = (
        f"[loop1]\ndriver = {LOOPBACK}\n"
        f"[m1]\ndriver = hal_test_drivers.MarkingDriver\nmarks = {marks}\ntag = m1\n"
        f"[m2]\ndriver = hal_test_drivers.MarkingDriver\nmarks = {marks}\ntag = m2\n"
    )
    return text, marks


def _table(window: MonitorWindow) -> dict[str, list[str]]:
    """The device boxes: name -> [device type, state, last error]."""
    rows: dict[str, list[str]] = {}
    for name, box in window.device_grid.boxes.items():
        rows[name] = [box.device_type, box.state, box.last_error]
    return rows


@pytest.fixture
def start_hal(tmp_path):
    """start_hal(bench_text, port=0, **options) -> a started HalServer; stopped afterwards."""
    started: list[HalServer] = []

    def start(bench_text: str = f"[loop1]\ndriver = {LOOPBACK}\n", port: int = 0, **options):
        bench = tmp_path / "bench.ini"
        bench.write_text(bench_text, encoding="utf-8")
        hal = HalServer(bench, port, **options)
        hal.start()
        started.append(hal)
        return hal

    yield start
    for hal in started:
        _stop(hal)
    assert multiprocessing.active_children() == []
    left = [
        thread.name
        for thread in threading.enumerate()
        if thread.name.startswith("HAL ") and thread.is_alive()
    ]
    assert left == []


@pytest.fixture
def make_window(qtbot):
    """make_window(port) -> a shown MonitorWindow; closed and waited for after."""
    windows: list[MonitorWindow] = []

    def make(port: int) -> MonitorWindow:
        window = MonitorWindow(port)
        qtbot.addWidget(window)
        window.show()
        windows.append(window)
        return window

    yield make
    for window in windows:
        window.close()
        assert window.wait_for_workers(30), "a worker of the window did not end"


def test_the_window_shows_the_hal_and_its_devices(start_hal, make_window, qtbot, tmp_path):
    bench_text, _marks = _marking_bench(tmp_path)
    hal = start_hal(bench_text, log_path="C:/logs/hal.log")
    other = Client(hal.port)
    assert isinstance(other.request("open", device="m1"), messages.Opened)
    window = make_window(hal.port)
    assert window.windowTitle() == f"HAL monitor \N{EM DASH} 127.0.0.1:{hal.port}"
    qtbot.waitUntil(lambda: window.state_label.text() == "running", timeout=WAIT_MS)
    # A HAL in threads of the test process reports the test process's pid.
    assert window.pid_label.text() == str(os.getpid())
    assert window.version_label.text() == messages.hal_version()
    assert window.bench_label.text() == str((tmp_path / "bench.ini").resolve())
    assert window.log_label.text() == "C:/logs/hal.log"
    # The monitor's own connection is not counted.
    assert window.clients_label.text() == "1"
    assert window.activity_label.text() == "idle"
    assert window.queued_label.text() == "0"
    assert window.refreshed_label.text() != ""
    report = other.request("status")
    expected = {
        row["name"]: [row["device_type"], row["state"], row["last_error"] or ""]
        for row in report.devices
    }
    assert _table(window) == expected
    assert [cells[1] for cells in expected.values()] == ["configured", "open", "configured"]
    # The open device's family is known: its chip is in the family's colour.
    box = window.device_grid.boxes["m1"]
    assert box.family_chip.text() == "Other"
    assert style.FAMILY_COLOURS["Other"] in box.styleSheet()
    assert style.GREEN in box.state_bar.styleSheet()
    assert style.GREY in window.device_grid.boxes["m2"].state_bar.styleSheet()
    assert window.close_all_button.isEnabled()
    assert window.stop_button.isEnabled()
    other.close()


def test_a_hal_that_starts_later_is_picked_up(start_hal, make_window, qtbot):
    port = _free_port()
    window = make_window(port)
    qtbot.waitUntil(lambda: window.state_label.text() == "not reachable", timeout=WAIT_MS)
    start_hal(port=port)
    qtbot.waitUntil(lambda: window.state_label.text() == "running", timeout=WAIT_MS)
    assert _table(window) == {"loop1": ["", "configured", ""]}


def test_closing_the_window_leaves_the_bench_alone(start_hal, qtbot, tmp_path):
    bench_text, marks = _marking_bench(tmp_path)
    hal = start_hal(bench_text)
    spare = Client(hal.port)
    assert isinstance(spare.request("open", device="m1"), messages.Opened)
    window = MonitorWindow(hal.port)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: window.state_label.text() == "running", timeout=WAIT_MS)
    # The window's poll asks only `status`: the HAL counts spare alone.
    assert spare.request("status").clients == 1
    _wait_for_connections(hal, 2)
    window.close()
    assert window.wait_for_workers(30)
    # Once the HAL has seen the monitor go, every line it sent has been taken: a close_all
    # or shutdown it sent would be queued before the `info` below.
    _wait_for_connections(hal, 1)
    info = spare.request("info", device="m1")
    assert info.is_open is True
    assert marks.read_text(encoding="utf-8").splitlines() == ["connect m1"]
    spare.close()


def test_close_all_asks_nothing_and_shows_the_result(
    start_hal, make_window, qtbot, tmp_path, monkeypatch
):
    monkeypatch.setattr(connection_driver, "RESCUE_TIMEOUT_S", 1.0)
    bench_text, marks = _marking_bench(tmp_path)
    hal = start_hal(bench_text, call_timeout_s=1.0)
    other = Client(hal.port)
    assert isinstance(other.request("open", device="m1"), messages.Opened)
    assert isinstance(other.request("open", device="m2"), messages.Opened)
    Path(str(marks) + ".tdhang.m2").write_text("", encoding="utf-8")
    questions: list[str] = []
    warnings: list[str] = []

    def confirm(parent, title, text):
        questions.append(text)
        return False

    def warn(parent, title, text):
        warnings.append(text)

    monkeypatch.setattr(window_module, "confirm", confirm)
    monkeypatch.setattr(window_module, "warn", warn)
    window = make_window(hal.port)
    qtbot.waitUntil(lambda: window.state_label.text() == "running", timeout=WAIT_MS)
    assert window.engineering_banner.text() == window_module.ENGINEERING_BANNER_TEXT
    tooltip = window.close_all_button.toolTip()
    assert "Every open device is torn down, also those of other clients." in tooltip
    # No question: the click closes every device.
    qtbot.mouseClick(window.close_all_button, Qt.MouseButton.LeftButton)
    assert questions == []
    qtbot.waitUntil(lambda: warnings != [], timeout=60000)
    assert "m2" in warnings[0]
    assert "Not torn down: m2" in window.statusBar().currentMessage()
    assert "teardown m1" in marks.read_text(encoding="utf-8").splitlines()
    qtbot.waitUntil(lambda: _table(window)["m1"][1] == "configured", timeout=WAIT_MS)
    assert window.close_all_button.isEnabled()
    other.close()


def test_actions_do_not_block_the_gui(start_hal, make_window, qtbot, monkeypatch):
    hal = start_hal()
    other = Client(hal.port)
    assert isinstance(other.request("open", device="loop1"), messages.Opened)
    answers: list = []

    def sleep_call():
        call = messages.Call(device="loop1", operation="sleep", args=[2.0], kwargs={})
        other.sock.sendall(codec.encode(call))
        answers.append(other.receive())

    sleeper = threading.Thread(target=sleep_call)
    sleeper.start()
    monkeypatch.setattr(window_module, "confirm", lambda parent, title, text: True)
    monkeypatch.setattr(window_module, "warn", lambda parent, title, text: None)
    window = make_window(hal.port)
    qtbot.waitUntil(lambda: window.state_label.text() == "busy", timeout=WAIT_MS)
    assert window.activity_label.text().startswith("running sleep on loop1 since ")
    ticks: list[float] = []
    ticker = QTimer()
    ticker.setInterval(50)
    ticker.timeout.connect(lambda: ticks.append(time.monotonic()))
    ticker.start()
    try:
        qtbot.mouseClick(window.close_all_button, Qt.MouseButton.LeftButton)
        # The click returned at once; the action runs on a worker.
        assert not window.close_all_button.isEnabled()
        assert "Closing all devices" in window.statusBar().currentMessage()
        qtbot.waitUntil(
            lambda: "Every device was torn down." in window.statusBar().currentMessage(),
            timeout=WAIT_MS,
        )
    finally:
        ticker.stop()
    sleeper.join(30)
    assert isinstance(answers[0], messages.Result)
    # The close_all waited behind the 2 s sleep while the event loop kept turning.
    assert len(ticks) >= 10
    assert window.close_all_button.isEnabled()
    other.close()


def _record(handle, level: str, message: str) -> None:
    handle.write(f"2026-11-23 10:00:00.000;{level};pyhal;{message}\n")


def test_the_log_view_shows_new_records_and_filters_by_level(
    start_hal, make_window, qtbot, tmp_path
):
    log_file = tmp_path / "hal.log"
    log_file.write_text("", encoding="utf-8")
    hal = start_hal(log_path=str(log_file))
    window = make_window(hal.port)
    qtbot.waitUntil(lambda: window.tailed_log == str(log_file), timeout=WAIT_MS)
    with open(log_file, "a", encoding="utf-8") as handle:
        _record(handle, "DEBUG", "a debug line")
        _record(handle, "INFO", "an info line")
        _record(handle, "WARNING", "a warning line")
        _record(handle, "ERROR", "an error line")
        _record(handle, "INFO", "the last line")
    qtbot.waitUntil(lambda: "the last line" in window.log_panel.toPlainText(), timeout=WAIT_MS)
    # DEBUG hidden by default; the level first, then the time the record arrived.
    buttons = window.log_section.filter_buttons
    assert not buttons["DEBUG"].isChecked()
    assert all(buttons[group].isChecked() for group in ("INFO", "WARNING", "ERROR"))
    lines = window.log_panel.toPlainText().splitlines()
    width = log_section.LEVEL_WIDTH
    assert [(line.split()[0], line[width:].split("  ", 1)[1]) for line in lines] == [
        ("INFO", "an info line"),
        ("WARNING", "a warning line"),
        ("ERROR", "an error line"),
        ("INFO", "the last line"),
    ]
    assert len(lines[0][log_section.LEVEL_WIDTH :].split()[0]) == len("10:00:00")
    # The worst level seen shows as an icon by the title.
    assert window.log_panel.worst_level == "ERROR"
    assert window.log_section.alert_icon.isVisibleTo(window)
    buttons["INFO"].click()
    assert [line.split()[0] for line in window.log_panel.toPlainText().splitlines()] == [
        "WARNING",
        "ERROR",
    ]
    buttons["DEBUG"].click()
    buttons["INFO"].click()
    assert len(window.log_panel.toPlainText().splitlines()) == 5
    assert "a debug line" in window.log_panel.toPlainText()


def test_the_log_view_keeps_at_most_its_maximum(make_window, qtbot):
    window = make_window(_free_port())
    for number in range(log_section.MAX_SHOWN_LINES + 20):
        window.add_log_record(logging.INFO, "10:00:00", f"line {number}")
    lines = window.log_panel.toPlainText().splitlines()
    # Every line ends with a newline, so the last of the blocks the panel keeps is empty.
    assert len(lines) == log_section.MAX_SHOWN_LINES - 1
    assert lines[-1].endswith(f"line {log_section.MAX_SHOWN_LINES + 19}")


def test_a_trace_record_is_in_the_debug_group(make_window, qtbot):
    window = make_window(_free_port())
    window.add_log_record(TRACE, "10:00:00", "a trace line")
    assert window.log_panel.toPlainText() == ""
    window.log_section.filter_buttons["DEBUG"].click()
    assert window.log_panel.toPlainText().startswith("TRACE")


def test_the_pin_folds_the_log_away_and_back(make_window, qtbot):
    window = make_window(_free_port())
    devices_before = window.splitter.sizes()[0]
    window.log_section.pin_button.click()
    assert window.is_log_collapsed()
    assert window.splitter.sizes()[0] > devices_before
    window.log_section.pin_button.click()
    assert not window.is_log_collapsed()
    assert window.splitter.sizes()[0] == devices_before


def test_a_multi_line_record_keeps_its_indentation(make_window, qtbot):
    window = make_window(_free_port())
    window.add_log_record(logging.ERROR, "10:00:00", "Traceback:\n    File x, line 1\n  raise")
    text = window.log_panel.toPlainText()
    assert "    File x, line 1" in text
    assert "  raise" in text


def test_a_failing_poll_still_ends_the_poll(start_hal, make_window, qtbot, monkeypatch, caplog):
    hal = start_hal()
    real_status = window_module.MonitorLink.status
    failures = [3]

    def failing_status(link):
        if failures[0] > 0:
            failures[0] = failures[0] - 1
            raise RuntimeError("poll broke")
        return real_status(link)

    monkeypatch.setattr(window_module.MonitorLink, "status", failing_status)
    caplog.set_level(logging.DEBUG, logger="pyhal.monitor.window")
    window = make_window(hal.port)
    qtbot.waitUntil(lambda: window.state_label.text() == "not reachable", timeout=WAIT_MS)
    qtbot.waitUntil(lambda: window.state_label.text() == "running", timeout=WAIT_MS)
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "poll broke" in record.getMessage()
    ]
    assert len(warnings) == 1


def test_stop_asks_first_and_the_window_shows_not_reachable(
    start_hal, make_window, qtbot, tmp_path, monkeypatch
):
    hal = start_hal()
    questions: list[str] = []

    def confirm(parent, title, text):
        questions.append(text)
        return True

    monkeypatch.setattr(window_module, "confirm", confirm)
    monkeypatch.setattr(window_module, "warn", lambda parent, title, text: None)
    window = make_window(hal.port)
    qtbot.waitUntil(lambda: window.state_label.text() == "running", timeout=WAIT_MS)
    qtbot.mouseClick(window.stop_button, Qt.MouseButton.LeftButton)
    assert "Every open device is torn down, also those of other clients." in questions[0]
    assert "Stopping the HAL" in window.statusBar().currentMessage()
    qtbot.waitUntil(
        lambda: window.statusBar().currentMessage()
        == "Stop: The HAL stopped. Every device was torn down.",
        timeout=WAIT_MS,
    )
    assert hal.wait_until_exited(30)
    qtbot.waitUntil(lambda: window.state_label.text() == "not reachable", timeout=WAIT_MS)
    assert not window.stop_button.isEnabled()


def test_closing_during_stop_still_stops_the_hal(
    start_hal, qtbot, tmp_path, monkeypatch, caplog
):
    marks = tmp_path / "marks.txt"
    bench_text = (
        f"[m1]\ndriver = hal_test_drivers.MarkingDriver\nmarks = {marks}\n"
        "slow_teardown_s = 2\n"
    )
    hal = start_hal(bench_text)
    other = Client(hal.port)
    assert isinstance(other.request("open", device="m1"), messages.Opened)
    monkeypatch.setattr(window_module, "confirm", lambda parent, title, text: True)
    monkeypatch.setattr(window_module, "warn", lambda parent, title, text: None)
    caplog.set_level(logging.INFO, logger="pyhal.monitor.window")
    window = MonitorWindow(hal.port)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: window.state_label.text() == "running", timeout=WAIT_MS)
    qtbot.mouseClick(window.stop_button, Qt.MouseButton.LeftButton)
    window.close()
    assert not window.isVisible()
    # What main() does once the event loop has ended.
    window.wait_before_exit()
    assert hal.wait_until_exited(30)
    assert marks.read_text(encoding="utf-8").splitlines() == ["connect", "teardown"]
    assert "Waiting for Stop HAL to finish before the monitor exits." in caplog.text
    assert window.wait_for_workers(30)
    other.close()


def test_the_log_view_follows_a_new_hal(start_hal, make_window, qtbot, tmp_path):
    log_a = tmp_path / "a.log"
    log_b = tmp_path / "b.log"
    log_a.write_text("", encoding="utf-8")
    log_b.write_text("", encoding="utf-8")
    first = start_hal(log_path=str(log_a))
    window = make_window(first.port)
    qtbot.waitUntil(lambda: window.tailed_log == str(log_a), timeout=WAIT_MS)
    _stop(first)
    qtbot.waitUntil(lambda: window.state_label.text() == "not reachable", timeout=WAIT_MS)
    start_hal(port=first.port, log_path=str(log_b))
    qtbot.waitUntil(lambda: window.tailed_log == str(log_b), timeout=WAIT_MS)
    with open(log_b, "a", encoding="utf-8") as handle:
        _record(handle, "INFO", "a line of the new HAL")
    qtbot.waitUntil(
        lambda: "a line of the new HAL" in window.log_panel.toPlainText(), timeout=WAIT_MS
    )


def test_the_log_view_opens_at_this_hals_start_marker(start_hal, make_window, qtbot, tmp_path):
    # User decision 2026-12-14: hal.log holds earlier HALs too; the view shows them, scrolled
    # to the first line of the HAL it follows (this process's pid: the HAL runs in it).
    log_file = tmp_path / "hal.log"
    with open(log_file, "w", encoding="utf-8") as handle:
        _record(handle, "INFO", hal_log.start_marker(os.getpid() + 1))
        for number in range(200):
            _record(handle, "INFO", f"an earlier HAL's line {number}")
        _record(handle, "INFO", hal_log.start_marker(os.getpid()))
        for number in range(200):
            _record(handle, "INFO", f"this HAL's line {number}")
    hal = start_hal(log_path=str(log_file))
    window = make_window(hal.port)
    panel = window.log_panel
    qtbot.waitUntil(lambda: "this HAL's line 199" in panel.toPlainText(), timeout=WAIT_MS)
    marker = hal_log.start_marker(os.getpid())

    def top_line() -> str:
        return panel.cursorForPosition(QPoint(4, 4)).block().text()

    qtbot.waitUntil(lambda: marker in top_line(), timeout=WAIT_MS)
    assert "an earlier HAL's line 0" in panel.toPlainText()
    # A new record scrolls to the end, as always.
    with open(log_file, "a", encoding="utf-8") as handle:
        _record(handle, "INFO", "a new line")
    qtbot.waitUntil(lambda: "a new line" in panel.toPlainText(), timeout=WAIT_MS)
    last_block = panel.document().blockCount() - 1

    def bottom_block() -> int:
        bottom = panel.viewport().height() - 4
        return panel.cursorForPosition(QPoint(4, bottom)).block().blockNumber()

    # The last line, or the empty one after its newline, is at the bottom of the view.
    qtbot.waitUntil(lambda: bottom_block() >= last_block - 1, timeout=WAIT_MS)


# --- the window never starts or stops a HAL on its own (user decision 2026-11-24) -----------


def _exit_window(qtbot, port: int) -> MonitorWindow:
    """A window as `python -m pyhal --window` opens it: exit_with_hal."""
    window = MonitorWindow(port, exit_with_hal=True)
    qtbot.addWidget(window)
    window.show()
    return window


def _no_start(*args, **kwargs):
    raise AssertionError("the monitor must never start a HAL")


def test_the_window_shows_not_reachable_and_starts_nothing(make_window, qtbot, monkeypatch):
    monkeypatch.setattr(window_module.client, "start_hal", _no_start)
    window = make_window(_free_port())
    qtbot.waitUntil(lambda: window.state_label.text() == "not reachable", timeout=WAIT_MS)
    assert not window.close_all_button.isEnabled()
    assert not window.stop_button.isEnabled()
    assert not hasattr(window, "start_button")
    assert _table(window) == {}
    # Several polls later it still only polls.
    qtbot.wait(int(window_module.REFRESH_S * 2500))
    assert window.state_label.text() == "not reachable"


def test_closing_the_window_asks_nothing_and_leaves_the_hal_running(
    start_hal, qtbot, monkeypatch
):
    hal = start_hal()
    other = Client(hal.port)
    other.beat()

    def no_question(parent, title, text):
        raise AssertionError("closing the window must ask nothing")

    monkeypatch.setattr(window_module, "confirm", no_question)
    window = _exit_window(qtbot, hal.port)
    qtbot.waitUntil(lambda: window.clients_label.text() == "1", timeout=WAIT_MS)
    window.close()
    assert not window.isVisible()
    window.wait_before_exit()
    assert window.wait_for_workers(30)
    assert not hal._exited.is_set()
    assert isinstance(other.request("status"), messages.StatusReport)
    other.close()


def test_exit_with_hal_closes_the_window_when_the_hal_goes(start_hal, qtbot, caplog):
    hal = start_hal()
    caplog.set_level(logging.INFO, logger="pyhal.monitor.window")
    window = _exit_window(qtbot, hal.port)
    qtbot.waitUntil(lambda: window.state_label.text() == "running", timeout=WAIT_MS)
    _stop(hal)
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=WAIT_MS)
    window.wait_before_exit()
    assert "has gone; the monitor closes with it." in caplog.text
    assert window.wait_for_workers(30)


def test_exit_with_hal_survives_one_failed_poll(start_hal, qtbot, monkeypatch):
    # One poll without an answer (as a poll slower than POLL_TIMEOUT_S gives) while the HAL
    # runs: the window stays.
    hal = start_hal()
    real_status = window_module.MonitorLink.status
    polls = {"seen": 0, "missed": 0, "after": 0}

    def status_missing_once(link):
        if polls["seen"] >= 1 and polls["missed"] == 0:
            polls["missed"] = 1
            return None
        report = real_status(link)
        if report is not None:
            if polls["missed"] == 1:
                polls["after"] = polls["after"] + 1
            polls["seen"] = polls["seen"] + 1
        return report

    monkeypatch.setattr(window_module.MonitorLink, "status", status_missing_once)
    window = _exit_window(qtbot, hal.port)
    qtbot.waitUntil(lambda: polls["after"] >= 2, timeout=WAIT_MS)
    assert window.isVisible()
    assert window.state_label.text() == "running"
    window.close()
    window.wait_before_exit()
    assert window.wait_for_workers(30)
    assert not hal._exited.is_set()


def test_exit_with_hal_waits_for_a_hal_it_has_seen(qtbot, monkeypatch):
    # No HAL has answered yet: the window stays, and starts none.
    monkeypatch.setattr(window_module.client, "start_hal", _no_start)
    window = _exit_window(qtbot, _free_port())
    qtbot.waitUntil(lambda: window.state_label.text() == "not reachable", timeout=WAIT_MS)
    qtbot.wait(int(window_module.REFRESH_S * 2500))
    assert window.isVisible()
    window.close()
    window.wait_before_exit()
    assert window.wait_for_workers(30)


@pytest.mark.parametrize(
    "option", [["--serve"], ["--bench", "bench.ini"], ["--nonce", "x"], ["--log-level", "INFO"]]
)
def test_the_monitor_has_no_start_options(option, capsys):
    with pytest.raises(SystemExit) as caught:
        monitor_main.main(option)
    assert caught.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err


def test_the_monitor_takes_a_port_and_exit_with_hal():
    parser = monitor_main._build_parser()
    arguments = parser.parse_args(["--port", "29600", "--exit-with-hal"])
    assert arguments.port == 29600
    assert arguments.exit_with_hal is True
    assert parser.parse_args([]).exit_with_hal is False


def test_the_window_does_not_count_itself_among_the_clients(start_hal, make_window, qtbot):
    hal = start_hal()
    window = make_window(hal.port)
    qtbot.waitUntil(lambda: window.state_label.text() == "running", timeout=WAIT_MS)
    assert window.clients_label.text() == "0"
    other = Client(hal.port)
    other.beat()
    qtbot.waitUntil(lambda: window.clients_label.text() == "1", timeout=WAIT_MS)
    other.close()


def _report(pid: int) -> messages.StatusReport:
    return messages.StatusReport(
        pid=pid, version="v", bench="b", log="", clients=0, busy=None, queued=0, devices=[]
    )


def test_exit_with_hal_does_not_latch_onto_another_hal(qtbot, monkeypatch, caplog):
    # The HAL seen first (pid 1) goes and another starter's (pid 2) takes the port at once:
    # no poll finds none, yet the window closes, since pid 2 is not its HAL.
    reports = [_report(1), _report(1), _report(2)]

    def status(link):
        if len(reports) > 1:
            return reports.pop(0)
        return reports[0]

    monkeypatch.setattr(window_module.MonitorLink, "status", status)
    monkeypatch.setattr(window_module.client, "start_hal", _no_start)
    caplog.set_level(logging.INFO, logger="pyhal.monitor.window")
    window = _exit_window(qtbot, _free_port())
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=WAIT_MS)
    assert window.pid_label.text() == "2"
    window.wait_before_exit()
    assert "has gone; the monitor closes with it." in caplog.text
    assert window.wait_for_workers(30)


def test_without_exit_with_hal_another_pid_is_just_shown(make_window, qtbot, monkeypatch):
    reports = [_report(1), _report(2)]

    def status(link):
        if len(reports) > 1:
            return reports.pop(0)
        return reports[0]

    monkeypatch.setattr(window_module.MonitorLink, "status", status)
    window = make_window(_free_port())
    qtbot.waitUntil(lambda: window.pid_label.text() == "2", timeout=WAIT_MS)
    qtbot.wait(int(window_module.REFRESH_S * 2500))
    assert window.isVisible()
    assert window.state_label.text() == "running"


# --- device panels ---------------------------------------------------------------------


def _close_panel(panel) -> None:
    panel.close()
    assert panel.wait_for_workers(30), "a worker of the panel did not end"


def test_a_double_click_on_a_box_opens_its_panel(start_hal, make_window, qtbot):
    hal = start_hal()
    window = make_window(hal.port)
    qtbot.waitUntil(lambda: window.state_label.text() == "running", timeout=WAIT_MS)
    box = window.device_grid.boxes["loop1"]
    qtbot.mouseDClick(box, Qt.MouseButton.LeftButton)
    panel = window.panels["loop1"]
    assert panel.isVisible()
    _close_panel(panel)


# --- the menus and the boxes -----------------------------------------------------------


def test_info_shows_the_hal_and_open_config_opens_its_bench(
    start_hal, make_window, qtbot, monkeypatch, tmp_path
):
    opened: list[str] = []
    monkeypatch.setattr(window_module, "open_file", opened.append)
    window = make_window(_free_port())
    qtbot.waitUntil(lambda: window.state_label.text() == "not reachable", timeout=WAIT_MS)
    assert not window.open_config_action.isEnabled()

    hal = start_hal()
    window = make_window(hal.port)
    qtbot.waitUntil(lambda: window.state_label.text() == "running", timeout=WAIT_MS)
    info = window.show_info()
    assert info.isVisible()
    assert info.pid_label.text() == str(os.getpid())
    assert window.open_config_action.isEnabled()
    window.open_config_action.trigger()
    assert opened == [str((tmp_path / "bench.ini").resolve())]


def test_about_opens_the_same_addresses_as_pypts(make_window, qtbot, monkeypatch):
    # pyhal never imports pypts; the test may, to keep the two the same.
    from pypts.hmi.gui import gui

    opened: list[str] = []
    monkeypatch.setattr(window_module, "open_url", opened.append)
    window = make_window(_free_port())
    window.repository_action.trigger()
    window.documentation_action.trigger()
    assert opened == [gui._REPOSITORY_URL, gui._DOCUMENTATION_URL]
    assert [action.text() for action in window.menuBar().actions()] == ["File", "Info", "About"]


def test_the_boxes_go_grey_when_the_hal_goes(start_hal, make_window, qtbot, monkeypatch):
    hal = start_hal()
    real_status = window_module.MonitorLink.status
    gone = {"yes": False}

    def status(link):
        if gone["yes"]:
            return None
        return real_status(link)

    monkeypatch.setattr(window_module.MonitorLink, "status", status)
    window = make_window(hal.port)
    qtbot.waitUntil(lambda: window.state_label.text() == "running", timeout=WAIT_MS)
    gone["yes"] = True
    qtbot.waitUntil(lambda: window.state_label.text() == "not reachable", timeout=WAIT_MS)
    box = window.device_grid.boxes["loop1"]
    assert box.state == "not reachable"
    assert style.GREY in box.state_bar.styleSheet()
    assert window.info.pid_label.text() == "-"


def test_the_boxes_reflow_and_scroll(make_window, qtbot):
    window = make_window(_free_port())
    rows = [
        {"name": f"dev{index}", "device_type": "PSU", "state": "open", "last_error": None}
        for index in range(40)
    ]
    window.device_grid.show_devices(rows)
    qtbot.waitUntil(lambda: window.device_grid.verticalScrollBar().maximum() > 0, timeout=WAIT_MS)
    assert list(window.device_grid.boxes) == [row["name"] for row in rows]
    # Fewer devices, in another order: the boxes follow.
    window.device_grid.show_devices([rows[3], rows[1]])
    assert list(window.device_grid.boxes) == ["dev3", "dev1"]


def test_a_panel_offers_every_operation_and_calls_it(start_hal, make_window, qtbot):
    hal = start_hal()
    window = make_window(hal.port)
    qtbot.waitUntil(lambda: window.state_label.text() == "running", timeout=WAIT_MS)
    panel = window.open_panel("loop1")
    assert panel is not None
    qtbot.waitUntil(lambda: "echo" in panel.boxes, timeout=WAIT_MS)
    assert panel.type_label.text() == "(Other)"
    other = Client(hal.port)
    opened = other.request("open", device="loop1")
    assert list(panel.boxes) == opened.operations
    echo = panel.boxes["echo"]
    assert echo.box.title() == "echo(value: Any) -> Any"
    echo.fields["value"].setText("[1, 'two']")
    echo.call_button.click()
    qtbot.waitUntil(lambda: echo.result_view.toPlainText() == "[1, 'two']", timeout=WAIT_MS)
    assert echo.state_label.text().startswith("returned at")
    # The same panel again, not a second one.
    assert window.open_panel("loop1") is panel
    other.close()
    _close_panel(panel)


def test_a_panel_shows_the_drivers_error_and_refuses_bad_text(start_hal, make_window, qtbot):
    hal = start_hal()
    window = make_window(hal.port)
    qtbot.waitUntil(lambda: window.state_label.text() == "running", timeout=WAIT_MS)
    panel = window.open_panel("loop1")
    qtbot.waitUntil(lambda: "fail" in panel.boxes, timeout=WAIT_MS)
    fail = panel.boxes["fail"]
    fail.call_button.click()
    assert fail.result_view.toPlainText() == "Not called: 'message' needs a value."
    fail.fields["message"].setText("boom")
    fail.call_button.click()
    qtbot.waitUntil(lambda: "RuntimeError: boom" in fail.result_view.toPlainText(), timeout=WAIT_MS)
    assert fail.state_label.text().startswith("failed at")
    _close_panel(panel)


def test_a_panel_of_a_device_that_cannot_open_says_why(start_hal, make_window, qtbot):
    hal = start_hal("[bad1]\ndriver = no.such.Driver\n")
    window = make_window(hal.port)
    qtbot.waitUntil(lambda: window.state_label.text() == "running", timeout=WAIT_MS)
    panel = window.open_panel("bad1")
    qtbot.waitUntil(lambda: "Could not open 'bad1'" in panel.status_label.text(), timeout=WAIT_MS)
    assert panel.boxes == {}
    assert panel.reopen_button.isEnabled()
    _close_panel(panel)


def test_closing_a_panel_leaves_the_device_open_and_close_device_closes_it(
    start_hal, make_window, qtbot
):
    hal = start_hal()
    window = make_window(hal.port)
    qtbot.waitUntil(lambda: window.state_label.text() == "running", timeout=WAIT_MS)
    panel = window.open_panel("loop1")
    qtbot.waitUntil(lambda: _table(window)["loop1"][1] == "open", timeout=WAIT_MS)
    panel.close_device()
    qtbot.waitUntil(lambda: "is closed" in panel.status_label.text(), timeout=WAIT_MS)
    qtbot.waitUntil(lambda: _table(window)["loop1"][1] == "configured", timeout=WAIT_MS)
    panel.open_device()
    qtbot.waitUntil(lambda: _table(window)["loop1"][1] == "open", timeout=WAIT_MS)
    _close_panel(panel)
    assert panel.closed
    qtbot.wait(int(window_module.REFRESH_S * 1500))
    assert _table(window)["loop1"][1] == "open"
    # A closed panel is replaced when asked for again.
    second = window.open_panel("loop1")
    assert second is not panel
    _close_panel(second)


def test_closing_the_monitor_closes_its_panels(start_hal, qtbot):
    hal = start_hal()
    window = MonitorWindow(hal.port)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: window.state_label.text() == "running", timeout=WAIT_MS)
    panel = window.open_panel("loop1")
    qtbot.waitUntil(lambda: "echo" in panel.boxes, timeout=WAIT_MS)
    window.close()
    assert panel.closed
    assert not panel.isVisible()
    assert panel.wait_for_workers(30)
    assert window.wait_for_workers(30)


def test_open_all_asks_nothing_and_opens_every_device(start_hal, make_window, qtbot, monkeypatch):
    questions: list[str] = []
    warnings: list[str] = []
    monkeypatch.setattr(window_module, "confirm", lambda p, t, text: questions.append(text))
    monkeypatch.setattr(window_module, "warn", lambda p, t, text: warnings.append(text))
    hal = start_hal(f"[loop1]\ndriver = {LOOPBACK}\n[bad]\ndriver = no.such.Driver\n")
    window = make_window(hal.port)
    qtbot.waitUntil(lambda: window.state_label.text() == "running", timeout=WAIT_MS)
    assert window.open_all_button.isEnabled()
    qtbot.mouseClick(window.open_all_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: warnings != [], timeout=60000)
    assert questions == []
    assert "bad: " in warnings[0]
    assert "loop1" not in warnings[0]
    assert "could not open bad" in window.statusBar().currentMessage()
    qtbot.waitUntil(lambda: _table(window)["loop1"][1] == "open", timeout=WAIT_MS)
    assert _table(window)["bad"][1] == "failed"
