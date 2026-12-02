# SPDX-FileCopyrightText: 2025 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
Unit tests for the shared frontend half (src/pypts/hmi/hmi_client.py).

Only the exit handshake so far. `wait_until_stopped()` is what a frontend's main
thread blocks in after asking CORE to shut down, so both of its branches decide
whether the application exits at all: it returns as soon as the polling thread
has handled StopHmi, it has no deadline of its own, and a CORE that has gone
silent ends it through the CORE watch.

The tests drive the client's real queues.
"""

import logging
import queue
import threading
import time

import pytest

from pypts.hmi.hmi_client import HmiClient
from pypts.messages import QueueWrapper
from pypts.messages.core_hmi_communication import HmiStopped, StartSequence
from pypts.messages.run_events import PauseSequence, ResumeSequence, RunPaused, RunResumed

#: What a frontend is expected to do in: the "returns at once" case must not
#: come anywhere near this.
PROMPT_S = 1.0


@pytest.fixture
def client():
    """
    A bare HmiClient on plain queues - no window, no shell, no CORE - plus the
    queue it sends on, so a test can read what reached CORE without going
    through the module under test.
    """
    to_core: queue.Queue = queue.Queue()
    from_core: queue.Queue = queue.Queue()
    instance = HmiClient(to_core=QueueWrapper(to_core), from_core=QueueWrapper(from_core))
    return instance, to_core


def drain(a_queue):
    """Everything waiting on a queue right now, as a list."""
    messages = []
    while True:
        try:
            messages.append(a_queue.get_nowait())
        except queue.Empty:
            return messages


def test_wait_until_stopped_returns_as_soon_as_stop_arrives(client, caplog):
    """
    The normal exit. CORE answers, the polling thread calls stop(), and the wait
    must end there, not a polling interval or more later.
    """
    instance, _to_core = client

    acknowledge = threading.Timer(0.05, instance.stop)
    acknowledge.start()
    try:
        started = time.monotonic()
        with caplog.at_level(logging.WARNING):
            instance.wait_until_stopped()
        elapsed = time.monotonic() - started
    finally:
        acknowledge.cancel()

    assert elapsed < PROMPT_S, f"waited {elapsed:.2f}s for a stop that had already arrived"
    assert instance.running is False
    assert not [r for r in caplog.records if "did not confirm the shutdown" in r.getMessage()]


def test_wait_until_stopped_has_no_deadline(client, caplog):
    """
    An orderly close lets a running test finish, however long it takes, so the
    frontend waits for StopHmi with no grace period of its own.
    """
    instance, _to_core = client

    acknowledge = threading.Timer(0.3, instance.stop)
    acknowledge.start()
    try:
        started = time.monotonic()
        with caplog.at_level(logging.WARNING):
            instance.wait_until_stopped()
        elapsed = time.monotonic() - started
    finally:
        acknowledge.cancel()

    assert elapsed >= 0.25
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_silent_core_ends_the_wait(client, monkeypatch):
    """
    The one fallback: CORE stops beating, the CORE watch on the polling thread
    stops the frontend, and the wait returns. stop() still tells CORE.
    """
    instance, to_core = client
    monkeypatch.setattr(instance.core_watch, "is_lost", lambda: True)

    polling_thread = threading.Timer(0.05, instance.check_core_is_alive)
    polling_thread.start()
    try:
        instance.wait_until_stopped()
    finally:
        polling_thread.cancel()

    assert instance.running is False
    assert HmiStopped() in drain(to_core)


def test_request_shutdown_asks_for_the_orderly_close_by_default(client):
    from pypts.messages.core_hmi_communication import ShutdownRequested

    instance, to_core = client

    instance.request_shutdown()
    instance.request_shutdown(immediate=True)

    assert drain(to_core) == [ShutdownRequested(), ShutdownRequested(immediate=True)]


def test_hmi_stopped_is_sent_even_if_the_frontend_teardown_fails(client):
    """
    `on_stop()` is the frontend's own teardown - the GUI closes its window in it
    - and stop() carries @catch_and_report_errors(), which swallows. Without the
    try/finally a failure there took the goodbye with it, and CORE spent its
    whole shutdown budget waiting for a frontend that had already gone.
    """
    instance, to_core = client

    def fails():
        raise RuntimeError("the window would not close")

    instance.on_stop = fails

    instance.stop()

    assert instance.running is False
    assert any(isinstance(message, HmiStopped) for message in drain(to_core))


# --------------------------------------------------------------------------
# Watching CORE: the orphan case
# --------------------------------------------------------------------------


def test_a_heartbeat_from_core_is_noted(client):
    """
    The reverse direction of a protocol that used to run one way only. Without
    the branch this message would reach unhandled() and raise.
    """
    from pypts.messages.common_messages import Heartbeat
    from pypts.utilities.heartbeat_manager import CORE

    instance, _ = client
    instance.core_watch.last_seen = time.time() - 60

    instance.handle_core_message(Heartbeat(source=CORE, timestamp=time.time()))

    assert instance.core_watch.silent_for() < 1.0


def test_a_frontend_starts_with_a_watch_that_is_not_already_late(client):
    """
    A watch that began at the epoch reads as silent for fifty-odd years and
    closes the window before the first beat can arrive.
    """
    instance, _ = client

    assert not instance.core_watch.is_silent()
    assert not instance.core_watch.is_lost()


def test_a_briefly_quiet_core_is_reported_but_not_fatal(client, caplog):
    """
    Five seconds of quiet is as likely to be a stall as a death, and this
    threshold only costs a warning - so the frontend stays open.
    """
    from pypts.utilities.heartbeat_manager import HEARTBEAT_TIMEOUT_S

    instance, _ = client
    instance.core_watch.last_seen = time.time() - (HEARTBEAT_TIMEOUT_S + 1)

    with caplog.at_level(logging.DEBUG):
        instance.do_periodic_tasks()

    assert instance.running is True
    assert [r for r in caplog.records if "has stopped responding" in r.getMessage()]


def test_a_quiet_core_is_reported_once_not_once_per_tick(client, caplog):
    """
    The GUI's timer and the CLI's polling thread both call this repeatedly, and
    the silence persists. Without the latch the line explaining the failure is
    buried under copies of itself.
    """
    from pypts.utilities.heartbeat_manager import HEARTBEAT_TIMEOUT_S

    instance, _ = client
    instance.core_watch.last_seen = time.time() - (HEARTBEAT_TIMEOUT_S + 1)

    with caplog.at_level(logging.WARNING):
        for _ in range(30):
            instance.do_periodic_tasks()

    spoken = [r for r in caplog.records if "has stopped responding" in r.getMessage()]
    assert len(spoken) == 1, f"expected one warning, got {len(spoken)}"


def test_a_lost_core_closes_the_frontend(client, caplog):
    """
    The whole reason the reverse heartbeat exists. A CORE killed outright, or
    one whose loop has wedged, would otherwise leave this window open on a run
    that stopped long ago, with nobody left to send StopHmi.
    """
    from pypts.utilities.heartbeat_manager import HEARTBEAT_FATAL_S

    instance, to_core = client
    instance.core_watch.last_seen = time.time() - (HEARTBEAT_FATAL_S + 1)

    with caplog.at_level(logging.DEBUG):
        instance.do_periodic_tasks()

    assert instance.running is False
    assert any(isinstance(message, HmiStopped) for message in drain(to_core))
    assert [r for r in caplog.records if r.levelno == logging.ERROR]


def test_a_frontend_that_is_stopping_does_not_report_the_engine_as_lost(client, caplog):
    """
    A normal shutdown ends with CORE leaving its event loop, so its heartbeats
    stop by design - and the GUI's QTimer goes on firing after `running` is
    False. Without the guard every clean exit ended with a fabricated failure.
    """
    from pypts.utilities.heartbeat_manager import HEARTBEAT_FATAL_S

    instance, _ = client
    instance.running = False
    instance.core_watch.last_seen = time.time() - (HEARTBEAT_FATAL_S + 100)

    with caplog.at_level(logging.DEBUG):
        instance.do_periodic_tasks()

    assert not [r for r in caplog.records if "stopped responding" in r.getMessage()]


# --------------------------------------------------------------------------
# Pause and Resume
# --------------------------------------------------------------------------


def test_pause_and_resume_send_their_commands(client):
    instance, to_core = client

    instance.pause_sequence()
    instance.resume_sequence()

    assert drain(to_core) == [PauseSequence(), ResumeSequence()]


def test_start_sequence_sends_an_ordinary_run_by_default(client):
    instance, to_core = client

    instance.start_sequence("Main")

    assert drain(to_core) == [StartSequence("Main", (), False)]


def test_start_sequence_carries_the_engineering_options(client):
    from uuid import uuid4

    instance, to_core = client
    left_out = (uuid4(),)

    instance.start_sequence("Main", left_out, keep_open=True)

    assert drain(to_core) == [StartSequence("Main", left_out, True)]


def test_end_run_sends_end_run(client):
    from pypts.messages.run_events import EndRun

    instance, to_core = client

    instance.end_run()

    assert drain(to_core) == [EndRun()]


def test_pass_events_and_run_ending_reach_their_hooks(client):
    from pypts.messages.common_messages import ResultType
    from pypts.messages.run_events import PassFinished, PassStarted, RunEnding

    instance, _to_core = client
    seen = []
    instance.show_pass_started = seen.append
    instance.show_pass_finished = seen.append
    instance.show_run_ending = lambda: seen.append("ending")
    started = PassStarted(pass_number=2)
    finished = PassFinished(pass_number=2, result=ResultType.PASS)

    instance.handle_core_message(started)
    instance.handle_core_message(finished)
    instance.handle_core_message(RunEnding())

    assert seen == [started, finished, "ending"]


def test_run_paused_and_run_resumed_reach_their_hooks(client):
    """RunPaused is passed whole, like StepStarted: a frontend that says where
    the run is held needs the step name and both counts."""
    instance, _to_core = client
    seen = []
    instance.show_run_paused = seen.append
    instance.show_run_resumed = lambda: seen.append("resumed")
    paused = RunPaused(step_name="measure", position=4, total=10)

    instance.handle_core_message(paused)
    instance.handle_core_message(RunResumed())

    assert seen == [paused, "resumed"]


def test_the_default_pause_hooks_only_log(client, caplog):
    """The CLI and the API never pause, but they are on the link, so the
    defaults must take the events quietly."""
    instance, to_core = client

    with caplog.at_level(logging.DEBUG):
        instance.show_run_paused(RunPaused(step_name="measure", position=4, total=10))
        instance.show_run_resumed()

    assert "held before step 4/10 'measure'" in caplog.text
    assert "RunResumed received" in caplog.text
    assert drain(to_core) == []


def test_a_run_log_is_handed_to_the_frontend_to_follow(client, monkeypatch):
    """RunStarted names the run log; RunFinished says it is over."""
    from pypts.messages.common_messages import ResultType
    from pypts.messages.run_events import RunFinished, RunStarted

    instance, _ = client
    calls = []
    monkeypatch.setattr(instance, "follow_run_log", lambda path: calls.append(("follow", path)))
    monkeypatch.setattr(instance, "run_log_finished", lambda: calls.append(("finished",)))

    instance.handle_core_message(
        RunStarted(recipe_name="demo", recipe_description="", run_log_path="/r/pypts_1.log")
    )
    instance.handle_core_message(RunFinished(result=ResultType.DONE))

    assert calls == [("follow", "/r/pypts_1.log"), ("finished",)]


def test_a_run_without_a_run_log_asks_nothing_to_be_followed(client, monkeypatch):
    from pypts.messages.run_events import RunStarted

    instance, _ = client
    calls = []
    monkeypatch.setattr(instance, "follow_run_log", lambda path: calls.append(path))

    instance.handle_core_message(RunStarted(recipe_name="demo", recipe_description=""))

    assert calls == []
