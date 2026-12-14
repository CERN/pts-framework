"""
One PyPTS window per user: a second start brings the first one forward.

The GUI process listens on a local socket (`InstanceServer`, a QLocalServer -
a named pipe on Windows, a socket file on Linux) named after the user. The
launcher, in GUI mode and before it starts anything, calls
`show_running_instance()`: if something answers on that name it is asked to
show its window, and the launcher exits instead of opening a second one. An
operator who minimised or lost the window behind others gets it back rather
than a second PyPTS fighting the first over the bench.

A name, not a PID file: a PID file cannot bring another process's window
forward by itself, and a stale one can point at an unrelated process that
reused the number. A socket that nobody listens on is simply not there.

Only the launcher checks (`pypts.api.open_gui()` does not), but every GUI
process listens, so the window found is whichever GUI is up.
"""

import getpass
import re
import sys

from PySide6.QtCore import QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from pypts.logger.log import log

#: What a second start sends, and the only thing the server acts on.
SHOW_REQUEST = b"show"

#: How long a second start waits for the first to answer and to read the request.
CONNECT_TIMEOUT_MS = 500

#: AllowSetForegroundWindow's "any process" - user32's ASFW_ANY.
_ASFW_ANY = -1


def server_name() -> str:
    """`pypts-gui-<user>`, the user name reduced to letters, digits, `-` and `_`."""
    user = re.sub(r"[^A-Za-z0-9_-]", "_", getpass.getuser())
    return f"pypts-gui-{user}"


def show_running_instance(name: str | None = None) -> bool:
    """
    Ask a running PyPTS GUI of this user to show its window.

    True when one answered and was asked; False when there is none - start
    normally. Runs before logging is set up, so it logs nothing. `name`
    replaces server_name(), for tests.
    """
    if name is None:
        name = server_name()
    socket = QLocalSocket()
    socket.connectToServer(name)
    if not socket.waitForConnected(CONNECT_TIMEOUT_MS):
        return False
    # Windows lets only the foreground process hand the foreground on. This
    # process was just started by the operator, so it has it: pass it on, or
    # the old window would only flash in the taskbar.
    _allow_set_foreground_window()
    socket.write(SHOW_REQUEST)
    socket.flush()
    socket.waitForBytesWritten(CONNECT_TIMEOUT_MS)
    socket.disconnectFromServer()
    return True


def _allow_set_foreground_window() -> None:
    if sys.platform != "win32":
        return
    import ctypes

    ctypes.windll.user32.AllowSetForegroundWindow(_ASFW_ANY)


class InstanceServer(QObject):
    """The GUI's half: emits `show_requested` for every second start."""

    show_requested = Signal()

    def __init__(self, name: str | None = None, parent: QObject | None = None) -> None:
        """`name` replaces server_name(), for tests."""
        super().__init__(parent)
        if name is None:
            name = server_name()
        self._name = name
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._server.newConnection.connect(self._on_new_connection)

    def listen(self) -> bool:
        """
        Start listening; False, logged, when the name cannot be taken.

        A socket file left by a GUI that was killed would make listen() fail on
        Linux, so it is removed first. The launcher found nobody answering on
        the name just before this process was started, so there is no live
        server to remove.
        """
        name = self._name
        QLocalServer.removeServer(name)
        if not self._server.listen(name):
            log.debug(
                "Not listening for a second start on '%s': %s",
                name,
                self._server.errorString(),
            )
            return False
        log.debug("Listening for a second start on '%s'.", name)
        return True

    def close(self) -> None:
        self._server.close()

    def _on_new_connection(self) -> None:
        """
        Read the request then and there, and drop the connection.

        Waiting here - at most CONNECT_TIMEOUT_MS, and only when a second start
        knocks - is simpler than following the socket through signals: the
        request is four bytes sent right after connecting, and it may already
        be in before any readyRead could be connected.
        """
        socket = self._server.nextPendingConnection()
        # Qt returns null when no connection is pending; PySide6's stubs say it never does.
        if socket is None:
            return  # type: ignore[unreachable]
        if not socket.bytesAvailable():
            socket.waitForReadyRead(CONNECT_TIMEOUT_MS)
        data = bytes(socket.readAll().data())
        socket.abort()
        socket.deleteLater()
        if data.startswith(SHOW_REQUEST):
            log.debug("A second start of PyPTS asked for this window.")
            self.show_requested.emit()
        else:
            log.debug("Ignored %d unexpected bytes on the single-instance socket.", len(data))
