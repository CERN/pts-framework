"""
The streams of one run, and the one session that is active in this process.

A StreamSession is to streams what pyhal.run_scope() is to devices:
the Sequencer enters one per run, test code asks the active one through
register_stream(), and a script outside PyPTS does the same with
`with StreamSession(folder):`.
"""

import logging
import os
import threading
from types import TracebackType

from pypts.stream_handler.stream_file import Stream, stream_csv_path

logger = logging.getLogger(__name__)


class StreamError(RuntimeError):
    """No stream can be registered: no session is active."""


class StreamSession:
    """
    The streams of one run. Thread-safe.

    `folder` is the run folder; None means streams are off for this run, and
    registered streams then write nothing.
    """

    def __init__(self, folder: str | os.PathLike[str] | None) -> None:
        self._folder = folder
        self._lock = threading.Lock()
        self._by_name: dict[str, Stream] = {}
        self._all: list[Stream] = []
        self._closed = False
        self._warned_no_folder = False
        #: The names registered in the current pass. A name registered in an
        #: earlier pass of the run but not yet in this one starts its file afresh.
        self._names_this_pass: set[str] = set()

    @property
    def records_streams(self) -> bool:
        return self._folder is not None

    def has_stream(self, name: str) -> bool:
        safe = stream_csv_path("", name).name
        with self._lock:
            return any(stream_csv_path("", known).name == safe for known in self._by_name)

    def begin_pass(self) -> None:
        """
        A new pass of an engineering run begins (the Sequencer calls it).

        From now on, the first registration of a name that an earlier pass
        recorded empties its file: a retest keeps only its own samples.
        Registering it again within the same pass appends, as always.
        """
        with self._lock:
            self._names_this_pass = set()

    def register(self, name: str, unit: str | None = None) -> Stream:
        """
        Open the stream `name`. Registering a name again in the same pass
        opens a new Stream on the same file, which appends; the first
        registration in a later pass (begin_pass()) empties the file first,
        and closes the earlier pass's Streams of that name.
        """
        earlier: list[Stream] = []
        with self._lock:
            fresh = name in self._by_name and name not in self._names_this_pass
            self._names_this_pass.add(name)
            if self._closed:
                logger.debug("Stream '%s' registered after the session closed; not recorded.", name)
                stream = Stream(name, None, unit)
            elif self._folder is None:
                stream = Stream(name, None, unit)
                if not self._warned_no_folder:
                    self._warned_no_folder = True
                    logger.warning("Stream '%s' is not recorded: this run has no run folder.", name)
            else:
                if fresh:
                    for known in self._all:
                        if known.name == name:
                            earlier.append(known)
                    # Closed before the file is emptied, so no late sample of
                    # the earlier pass lands in this pass's file.
                    for known in earlier:
                        known.close()
                    logger.debug("Stream '%s' starts afresh in this pass.", name)
                stream = Stream(name, stream_csv_path(self._folder, name), unit, fresh=fresh)
            self._by_name[name] = stream
            self._all.append(stream)
            return stream

    def close(self) -> None:
        """Close every stream of this session. Never raises."""
        with self._lock:
            self._closed = True
            streams = list(self._all)
        for stream in streams:
            try:
                stream.close()
            except Exception as exc:  # noqa: BLE001 - one stream must not keep the others open
                logger.warning("Stream '%s' did not close: %s", stream.name, exc)

    def __enter__(self) -> "StreamSession":
        _activate(self)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            self.close()
        finally:
            _deactivate(self)


# --- the active stream session ----------------------------------------------------
#
# One per process, not thread-local: test code may push from threads of its own.
# The same shape as the active scope of pyhal.run_scope() (pyhal/client.py).

_active_session: StreamSession | None = None
_active_lock = threading.Lock()


def _activate(session: StreamSession) -> None:
    global _active_session
    with _active_lock:
        if _active_session is not None and _active_session is not session:
            # A script that entered a session and never left it.
            logger.debug("A new stream session replaces one that was never closed.")
        _active_session = session


def _deactivate(session: StreamSession) -> None:
    global _active_session
    with _active_lock:
        if _active_session is session:
            _active_session = None


def register_stream(name: str, unit: str | None = None) -> Stream:
    """
    Open the stream `name` on the active session - what test code calls.

    Raises:
        StreamError: no session is active.
    """
    with _active_lock:
        session = _active_session
    if session is None:
        raise StreamError(
            "No stream session is active. register_stream() works in test code PyPTS is "
            "running, or inside 'with StreamSession(folder):' in a script of your own."
        )
    return session.register(name, unit)
