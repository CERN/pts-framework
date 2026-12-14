"""
The HAL server's own log file: plain Python logging, standard library only.

One file per machine (per log folder), `hal.log`, appended to by every HAL that starts there;
each start writes a marker record first (start_marker()), so a reader can find where a HAL's
records begin. At LOG_ROLL_BYTES the file is renamed `hal_<YYYYmmdd_HHMMSS>.log` and a new
`hal.log` begins; the rolled files are kept, never deleted.

One record per line, `;`-separated: the time to the millisecond, the level name, the logger
name, the message. A record whose message runs over several lines (a traceback) continues on
lines that do not match RECORD_START, so a reader can tell the next record from the rest of
this one. The file is flushed after every record, so a reader of the growing file never waits
for a buffer.

start_log_file() puts one handler on the root logger and returns the file's path;
stop_log_file(path) takes it off again and restores the root level (the HAL keeps its file
for its whole life; tests and a second server in one process need the stop).
"""

import contextlib
import logging
import os
import re
import sys
import time
from pathlib import Path

LOG_FORMAT = "%(asctime)s.%(msecs)03d;%(levelname)s;%(name)s;%(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

#: Below DEBUG (10), as PyPTS defines it in `pypts/logger/levels.py`; registered on import.
TRACE = 5
logging.addLevelName(TRACE, "TRACE")

#: The start of a record's first line; any other line continues the record before it.
RECORD_START = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3};")

#: The file every HAL started on a log folder appends to.
LOG_FILE_NAME = "hal.log"

#: The size at which `hal.log` is rolled over (user decision 2026-12-14: 20 MB, so a file opens
#: in an editor in about two seconds on a low-end PC; the rolled files are all kept).
LOG_ROLL_BYTES = 20 * 1024 * 1024

#: The handlers start_log_file() installed, by file path, each with the root level before it;
#: the last one started is the first stop_log_file() takes off.
_installed: dict[Path, list[tuple[logging.Handler, int]]] = {}


def default_log_dir() -> Path:
    r"""
    Where the HAL writes its log when no `--log-dir` is given: `%LOCALAPPDATA%\pyhal\logs` on
    Windows, else `$XDG_STATE_HOME/pyhal/logs`, falling back to `~/.local/state/pyhal/logs`.
    """
    if sys.platform == "win32":
        base_text = os.environ.get("LOCALAPPDATA", "")
        if base_text:
            base = Path(base_text)
        else:
            base = Path.home() / "AppData" / "Local"
    else:
        base_text = os.environ.get("XDG_STATE_HOME", "")
        if base_text:
            base = Path(base_text)
        else:
            base = Path.home() / ".local" / "state"
    return base / "pyhal" / "logs"


def start_marker(pid: int) -> str:
    """The message of the record a HAL of process `pid` writes first into its log file."""
    return f"===== HAL started, pid {pid} ====="


def _roll_stamp() -> str:
    """The local time a rolled file is named after: `YYYYmmdd_HHMMSS`."""
    return time.strftime("%Y%m%d_%H%M%S")


class _RollingFileHandler(logging.FileHandler):
    """
    A FileHandler on `hal.log`, appending, that renames the file `hal_<YYYYmmdd_HHMMSS>.log`
    (`_2`, `_3` ... within one second) once a record would take it past LOG_ROLL_BYTES, and
    carries on in a new `hal.log`. A rename that fails (on Windows, a reader holding the file
    open at that moment) is tried again at the next record; the record is written either way.
    """

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if self._is_full():
                self._roll_over()
        except Exception:  # noqa: BLE001 - logging must never raise into the caller
            self.handleError(record)
        super().emit(record)

    def _is_full(self) -> bool:
        try:
            size = os.path.getsize(self.baseFilename)
        except OSError:
            return False
        return size >= LOG_ROLL_BYTES

    def _roll_over(self) -> None:
        if self.stream is not None:
            self.stream.close()
            self.stream = None
        folder = Path(self.baseFilename).parent
        stem = f"hal_{_roll_stamp()}"
        target = folder / f"{stem}.log"
        number = 1
        while target.exists():
            number = number + 1
            target = folder / f"{stem}_{number}.log"
        # A rename that fails leaves the same file in use; the next record tries again.
        with contextlib.suppress(OSError):
            os.rename(self.baseFilename, target)
        # FileHandler.emit() opens the stream again (append mode) when it is None.


def start_log_file(log_dir: Path, level: int) -> Path:
    """
    Start writing `hal.log` in `log_dir` (the folder created if missing), appending to what
    is there: a handler on the root logger, flushed per record, and the root logger set to
    `level`. The first record, written whatever `level` is, is start_marker() of this process.

    Returns:
        The absolute path of the file.
    """
    folder = Path(log_dir).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / LOG_FILE_NAME
    # A FileHandler is a StreamHandler, which flushes after every record it writes.
    handler = _RollingFileHandler(path, mode="a", encoding="utf-8")
    handler.setFormatter(logging.Formatter(LOG_FORMAT, DATE_FORMAT))
    marker = logging.LogRecord(
        "pyhal", logging.INFO, __file__, 0, start_marker(os.getpid()), None, None
    )
    # Straight to the handler: the marker is written even when `level` is above INFO.
    handler.handle(marker)
    root = logging.getLogger()
    _installed.setdefault(path, []).append((handler, root.level))
    root.addHandler(handler)
    root.setLevel(level)
    return path


def stop_log_file(path: Path) -> None:
    """
    Take the handler start_log_file() last started on `path` off the root logger, close it,
    and set the root level back to what it was when that handler started. `path` may be given
    in any spelling of the file: it is resolved before it is looked up.
    """
    key = Path(path).resolve()
    entries = _installed.get(key)
    if not entries:
        return
    handler, previous_level = entries.pop()
    if not entries:
        del _installed[key]
    root = logging.getLogger()
    root.removeHandler(handler)
    handler.close()
    root.setLevel(previous_level)
