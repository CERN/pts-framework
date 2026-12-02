# SPDX-FileCopyrightText: 2025 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
Unit tests for the Sequencer module (src/pypts/sequencer/).

Two halves. The first is real and tests the *threading shape*: a sequence runs
on a thread of its own, and the event loop keeps turning while it does. That
shape exists before the engine does, because the engine cannot be dropped into
the other one - see the module docstring in sequencer.py.

Every test here drives the loop by hand, calling `poll_core()` the way
`main_loop()` would. That is deliberate: it makes "the loop is still able to
run" an assertion rather than a hope, and it keeps the tests free of sleeps
waiting for a background loop to come round.

The second half tests the engine itself, by setting the Sequencer's recipe
and calling `execute_sequence()` directly on the test thread - it is a plain
instance method, so asserting on event ordering needs no thread behind it. The
threading half already proves it runs on its own thread, and one test there
pins the real protocol: RunSequence is what delivers the recipe.
"""

import contextlib
import logging
import multiprocessing
import queue
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from pyhal import DriverError, client
from pyhal.protocol import codec, messages
from pyhal.server import HalServer
from pypts._version import __version__
from pypts.messages import QueueWrapper
from pypts.messages.common_messages import Heartbeat, ModuleError, ResultType
from pypts.messages.core_sequencer_communication import (
    PauseSequence,
    ResumeSequence,
    RunSequence,
    SequencerStopped,
    StopSequence,
    StopSequencer,
)
from pypts.messages.run_events import (
    PassFinished,
    PassStarted,
    RunEnding,
    RunFinished,
    RunMetadata,
    RunPaused,
    RunResumed,
    RunStarted,
    SequenceFinished,
    StepFinished,
    StepStarted,
    UserPathRequest,
    UserPathResponse,
    UserPromptRequest,
    UserPromptResponse,
    UserTextResponse,
)
from pypts.recipe.recipe import Recipe
from pypts.recipe.recipe_parser import current_recipe_version
from pypts.sequencer import sequencer as sequencer_module
from pypts.sequencer.sequencer import OpenRun, Sequencer

WAIT_RECIPE = Path(__file__).parent / "data" / "wait_recipe.yml"

#: The pypts a fixture recipe declares, asked rather than written out so
#: none of them starts warning the day the framework's minor version moves.
CURRENT_VERSION = current_recipe_version() or "0.2"

#: A recipe whose first step errors (negative wait). The default lets the run
#: carry on, so the second step still executes.
FAILING_RECIPE = f"""\
name: Fails
version: {CURRENT_VERSION}
description: The error path.
main_sequence: Main
---
sequence_name: Main
steps:
  - steptype: Wait
    step_name: Bad wait
    wait_time: '-1'
  - steptype: Wait
    step_name: Never runs
    wait_time: '0'
"""

#: The same, with the failing step marked continue_on_error: false - so the run
#: ends there and the second step is recorded SKIP.
HALTING_RECIPE = FAILING_RECIPE.replace(
    "    wait_time: '-1'\n", "    wait_time: '-1'\n    continue_on_error: false\n"
)

#: How long a test waits for the sequence thread to reach a point. Generous,
#: because a loaded CI runner is slow; nothing here waits for it on the happy
#: path, so a passing run does not pay it.
REACHED_TIMEOUT_S = 5.0


@pytest.fixture
def sequencer(tmp_path):
    """
    A Sequencer wired to plain queues, plus those queues.

    `outbox` is what the Sequencer sends to CORE; `inbox` is what CORE sends it.
    Returned raw so a test can put a command in and read the answers out without
    going through the module under test. Its run folders go under tmp_path, not
    into the reports folder of whoever runs the tests.
    """
    outbox: queue.Queue = queue.Queue()
    inbox: queue.Queue = queue.Queue()
    instance = Sequencer(QueueWrapper(outbox), QueueWrapper(inbox))
    instance.reports_dir = lambda: str(tmp_path / "reports")

    yield instance, outbox, inbox

    # A test that fails part way through must not leave a thread running into
    # the next one.
    instance.stop_requested = True
    if instance.sequence_thread is not None:
        instance.sequence_thread.join(timeout=REACHED_TIMEOUT_S)
    # Nor an engineering run open: its devices' scope is the process's.
    if instance.open_run is not None:
        instance.close_run(instance.open_run, teardown=False)


def wait_recipe():
    """The fixture recipe, parsed. Every RunSequence carries one now."""
    return Recipe.from_file(str(WAIT_RECIPE))


def drain(a_queue):
    """Everything waiting on a queue right now, as a list."""
    messages = []
    while True:
        try:
            messages.append(a_queue.get_nowait())
        except queue.Empty:
            return messages


def blocks_until(event: threading.Event, reached: threading.Event):
    """A fake sequence body: says it started, then waits to be let go."""

    def execute(sequence_name: str, *run_options) -> None:
        reached.set()
        event.wait(timeout=REACHED_TIMEOUT_S)

    return execute


def start_a_blocking_sequence(instance, inbox):
    """
    Put a sequence in flight and return the handle that ends it.

    Every test below needs a sequence that is genuinely still running while the
    assertions happen, which a stub that returns immediately cannot provide.
    """
    release = threading.Event()
    reached = threading.Event()
    instance.execute_sequence = blocks_until(release, reached)

    inbox.put(RunSequence(wait_recipe(), "power_on"))
    instance.poll_core()

    assert reached.wait(timeout=REACHED_TIMEOUT_S), "the sequence thread never started"
    return release


# --------------------------------------------------------------------------
# The threading shape
# --------------------------------------------------------------------------


def test_run_sequence_takes_the_recipe_from_the_command(sequencer):
    """
    RunSequence is the only thing that writes `recipe`.

    CORE owns the loaded recipe and hands it over per run, so the Sequencer
    holds nothing between runs and cannot run a recipe it was never given
    (roadmap section 1.40).
    """
    instance, _outbox, inbox = sequencer
    assert instance.recipe is None
    recipe = wait_recipe()
    instance.execute_sequence = lambda sequence_name, *run_options: None

    inbox.put(RunSequence(recipe, "Main"))
    instance.poll_core()

    assert instance.recipe is recipe


def test_run_sequence_returns_while_the_sequence_is_still_running(sequencer):
    """
    The command is not the run. poll_core() has to come back so the loop can
    service the next tick; if RunSequence blocked, everything below would follow.
    """
    instance, _outbox, inbox = sequencer
    release = start_a_blocking_sequence(instance, inbox)

    assert instance.sequence_is_running()

    release.set()


def test_heartbeats_keep_going_while_a_sequence_runs(sequencer):
    """
    The defect this shape exists to prevent: a sequence on the loop thread stops
    do_periodic_tasks(), CORE stops hearing from the module, and every real run
    logs "Heartbeat timeout for module: sequencer" after HEARTBEAT_TIMEOUT_S.
    """
    instance, outbox, inbox = sequencer
    release = start_a_blocking_sequence(instance, inbox)

    # The manager rate-limits itself; a test must not wait a real second for it.
    instance.heartbeat_manager.interval_s = 0.0
    instance.do_periodic_tasks()

    release.set()

    beats = [message for message in drain(outbox) if isinstance(message, Heartbeat)]
    assert beats, "the event loop sent no heartbeat while a sequence was running"
    assert beats[0].source == "sequencer"


def test_stop_sequence_is_received_while_a_sequence_runs(sequencer):
    """
    The abort path. StopSequence has to be *read* mid-run, which is only
    possible because the inbox is drained by a thread the sequence is not on.
    """
    instance, _outbox, inbox = sequencer

    reached = threading.Event()

    def waits_for_the_flag(sequence_name: str, *run_options) -> None:
        reached.set()
        deadline = time.time() + REACHED_TIMEOUT_S
        while not instance.stop_requested and time.time() < deadline:
            time.sleep(0.01)

    instance.execute_sequence = waits_for_the_flag
    inbox.put(RunSequence(wait_recipe(), "power_on"))
    instance.poll_core()
    assert reached.wait(timeout=REACHED_TIMEOUT_S)

    inbox.put(StopSequence())
    instance.poll_core()

    assert instance.stop_requested
    instance.sequence_thread.join(timeout=REACHED_TIMEOUT_S)
    assert not instance.sequence_is_running()


def test_a_step_waiting_for_an_answer_is_woken_by_the_event_loop(sequencer):
    """
    The deadlock blocking_messages.py warns about, made a test.

    The sequence thread blocks in PendingRequests.wait(); the answer arrives on
    the inbox and is handed over by the loop thread. On one thread this hangs
    until the five-minute timeout and the step gets None.
    """
    instance, _outbox, inbox = sequencer

    request_id = uuid4()
    reached = threading.Event()
    answer = {}

    def asks_the_operator(sequence_name: str, *run_options) -> None:
        instance.pending.start(request_id)
        reached.set()
        answer["value"] = instance.pending.wait(request_id, timeout_s=REACHED_TIMEOUT_S)

    instance.execute_sequence = asks_the_operator
    inbox.put(RunSequence(wait_recipe(), "power_on"))
    instance.poll_core()
    assert reached.wait(timeout=REACHED_TIMEOUT_S)

    inbox.put(UserTextResponse(request_id=request_id, text="SN-0001"))
    instance.poll_core()

    instance.sequence_thread.join(timeout=REACHED_TIMEOUT_S)
    assert answer["value"] == "SN-0001"


def test_ask_operator_sends_the_question_and_returns_the_answer(sequencer):
    """
    The whole round trip, on the two threads it really uses.

    ask_operator() runs on the sequence thread and blocks; the answer comes
    back on the inbox and is handed over by the loop thread. This is the seam
    Runtime.ask hands every step, so getting it right here is what makes
    UserInteractionStep work.
    """
    instance, outbox, inbox = sequencer

    request = UserPromptRequest(
        request_id=uuid4(), message="Is the LED lit?", options=("Yes", "No")
    )
    asked = threading.Event()
    answer = {}

    def asks_the_operator(sequence_name: str, *run_options) -> None:
        asked.set()
        answer["value"] = instance.ask_operator(request)

    instance.execute_sequence = asks_the_operator
    inbox.put(RunSequence(wait_recipe(), "power_on"))
    instance.poll_core()
    assert asked.wait(timeout=REACHED_TIMEOUT_S)

    # The question really went out to CORE, unchanged.
    assert request in drain(outbox)

    inbox.put(UserPromptResponse(request_id=request.request_id, choice="Yes"))
    instance.poll_core()

    instance.sequence_thread.join(timeout=REACHED_TIMEOUT_S)
    assert answer["value"] == "Yes"


def test_a_path_answer_reaches_the_step_that_asked_for_it(sequencer):
    """UserLoading's question takes the same round trip: one request out,
    one UserPathResponse back, joined by request_id."""
    instance, outbox, inbox = sequencer

    request = UserPathRequest(
        request_id=uuid4(), message="Select the calibration file", select="file"
    )
    asked = threading.Event()
    answer = {}

    def asks_the_operator(sequence_name: str, *run_options) -> None:
        asked.set()
        answer["value"] = instance.ask_operator(request)

    instance.execute_sequence = asks_the_operator
    inbox.put(RunSequence(wait_recipe(), "power_on"))
    instance.poll_core()
    assert asked.wait(timeout=REACHED_TIMEOUT_S)

    assert request in drain(outbox)

    inbox.put(UserPathResponse(request_id=request.request_id, path="/bench/cal.csv"))
    instance.poll_core()

    instance.sequence_thread.join(timeout=REACHED_TIMEOUT_S)
    assert answer["value"] == "/bench/cal.csv"


def test_ask_operator_gives_up_when_the_run_is_stopped(sequencer):
    """
    Stop must land while a question is on screen, not five minutes later.

    The stop flag is only read between steps, so without the poll inside
    PendingRequests.wait() the sequence thread would sit here for the whole
    timeout: the GUI cancels open prompts on RunFinished, which cannot arrive
    until this very step returns.
    """
    instance, _outbox, inbox = sequencer

    request = UserPromptRequest(request_id=uuid4(), message="Well?", options=("ok",))
    asked = threading.Event()
    answer = {"value": "not set"}

    def asks_the_operator(sequence_name: str, *run_options) -> None:
        asked.set()
        answer["value"] = instance.ask_operator(request)

    instance.execute_sequence = asks_the_operator
    inbox.put(RunSequence(wait_recipe(), "power_on"))
    instance.poll_core()
    assert asked.wait(timeout=REACHED_TIMEOUT_S)

    inbox.put(StopSequence())
    instance.poll_core()

    # Well inside the 300 s timeout: the wait polls the flag every 100 ms.
    instance.sequence_thread.join(timeout=REACHED_TIMEOUT_S)
    assert not instance.sequence_is_running()
    assert answer["value"] is None


def test_a_second_run_sequence_is_refused_rather_than_queued(sequencer):
    """
    Two sequences at once would interleave their progress events, so the second
    request is refused - and refused *loudly*, since the operator asked for it.
    """
    instance, outbox, inbox = sequencer
    release = start_a_blocking_sequence(instance, inbox)

    inbox.put(RunSequence(wait_recipe(), "power_off"))
    instance.poll_core()

    release.set()

    errors = [message for message in drain(outbox) if isinstance(message, ModuleError)]
    assert len(errors) == 1
    assert "already running" in errors[0].message
    assert errors[0].source == "pypts.sequencer.sequencer"


def test_forget_recipe_drops_the_recipe_and_the_loaded_test_modules(sequencer, monkeypatch):
    from pypts.messages.core_sequencer_communication import ForgetRecipe
    from pypts.step import python_module_step

    instance, _outbox, inbox = sequencer
    instance.recipe = wait_recipe()
    cache = {Path("tests.py"): object()}
    monkeypatch.setattr(python_module_step, "_loaded_modules", cache)

    inbox.put(ForgetRecipe())
    instance.poll_core()

    assert instance.recipe is None
    assert cache == {}


def test_forget_recipe_is_refused_while_a_sequence_runs(sequencer):
    from pypts.messages.core_sequencer_communication import ForgetRecipe

    instance, outbox, inbox = sequencer
    release = start_a_blocking_sequence(instance, inbox)
    running_recipe = instance.recipe

    inbox.put(ForgetRecipe())
    instance.poll_core()
    release.set()

    assert instance.recipe is running_recipe
    errors = [message for message in drain(outbox) if isinstance(message, ModuleError)]
    assert len(errors) == 1
    assert "Cannot unload the recipe" in errors[0].message


def test_stop_reports_stopped_only_after_the_sequence_thread_has_ended(sequencer):
    """
    CORE stops the Report and the HMI once the Sequencer says it has stopped,
    so SequencerStopped while a sequence was still touching hardware would be a
    lie CORE acts on. StopSequencer only sets the stop flag; the goodbye waits
    for the sequence thread, however long it takes.
    """
    instance, outbox, inbox = sequencer
    release = start_a_blocking_sequence(instance, inbox)

    inbox.put(StopSequencer())
    instance.poll_core()
    instance.do_periodic_tasks()

    assert instance.stop_requested
    assert instance.running, "the event loop must keep turning while the run finishes"
    assert not any(isinstance(message, SequencerStopped) for message in drain(outbox))

    release.set()
    instance.sequence_thread.join(timeout=REACHED_TIMEOUT_S)
    instance.do_periodic_tasks()

    assert not instance.running
    assert any(isinstance(message, SequencerStopped) for message in drain(outbox))


def test_stopping_with_no_sequence_running_is_immediate(sequencer):
    """The ordinary case: nothing to wait for."""
    instance, outbox, inbox = sequencer

    inbox.put(StopSequencer())
    instance.poll_core()

    assert not instance.running
    assert any(isinstance(message, SequencerStopped) for message in drain(outbox))


def test_the_heartbeat_goes_on_while_a_stopping_run_finishes(sequencer):
    """
    The run may take as long as its current step and its teardown steps need,
    and the event loop is not blocked meanwhile, so the module keeps saying it
    is alive.
    """
    instance, outbox, inbox = sequencer
    release = start_a_blocking_sequence(instance, inbox)
    inbox.put(StopSequencer())
    instance.poll_core()
    drain(outbox)

    instance.heartbeat_manager.last_sent = 0.0
    instance.do_periodic_tasks()

    assert any(isinstance(message, Heartbeat) for message in drain(outbox))
    release.set()


def test_a_stop_from_a_finished_sequence_does_not_abort_the_next_one(sequencer):
    """
    `stop_requested` is cleared when a sequence starts, not when one ends, so a
    late StopSequence cannot kill the run that follows it.
    """
    instance, _outbox, inbox = sequencer

    inbox.put(StopSequence())
    instance.poll_core()
    assert instance.stop_requested

    release = start_a_blocking_sequence(instance, inbox)
    assert not instance.stop_requested

    release.set()


def test_a_loop_that_dies_still_reports_the_module_stopped(sequencer, monkeypatch):
    """
    The last-ditch boundary. `start()` carries the decorator, not `main_loop()`,
    because the `while` is inside main_loop - catching there would end the loop
    it looks like it protects. A loop that dies must still send its goodbye, or
    CORE never learns the module has gone.
    """
    instance, outbox, _inbox = sequencer

    def the_loop_dies() -> None:
        raise RuntimeError("the loop fell over")

    monkeypatch.setattr(instance, "main_loop", the_loop_dies)

    # Returns rather than raising: start() is the thread's entry point, so an
    # escaping exception would only reach the interpreter's default handler.
    instance.start()

    messages = [m for m in drain(outbox) if not isinstance(m, Heartbeat)]
    assert [type(m) for m in messages] == [SequencerStopped, ModuleError]
    assert messages[1].operation == "Sequencer.start"
    assert "the loop fell over" in messages[1].message


def test_the_goodbye_is_sent_once_on_an_ordinary_shutdown(sequencer):
    """
    Both finish_stopping() and start()'s finally send it, so the guard in
    send_goodbye() is what keeps an ordinary run from putting two of them on
    the link.
    """
    instance, outbox, inbox = sequencer

    inbox.put(StopSequencer())
    instance.poll_core()
    instance.start()

    goodbyes = [m for m in drain(outbox) if isinstance(m, SequencerStopped)]
    assert len(goodbyes) == 1


#: A slow first step, then one Stop skips, then a teardown step.
SLOW_STEP_RECIPE = f"""\
name: Slow
version: {CURRENT_VERSION}
description: A step that takes a while, stopped by a shutdown.
main_sequence: Main
---
sequence_name: Main
steps:
  - steptype: PythonModule
    step_name: Slow
    module: slow_code.py
    method_name: take_a_while
  - steptype: Wait
    step_name: After
    wait_time: '0'
teardown_steps:
  - steptype: Wait
    step_name: Cleans up
    wait_time: '0'
"""


def test_a_shutdown_waits_for_the_running_step_and_runs_the_teardown(
    sequencer, monkeypatch, tmp_path
):
    """
    Use case 1 of the teardown plan: closing the application during a run lets
    the step in progress finish, runs the teardown steps, and only then says
    the Sequencer has stopped - RunFinished first, so the Report gets the run's
    tail. The step here outlasts the 2 s the old shutdown gave a run before
    abandoning it.
    """
    instance, outbox, inbox = sequencer
    (tmp_path / "slow_code.py").write_text(
        "import time\n\ndef take_a_while():\n    time.sleep(2.5)\n", encoding="utf-8"
    )
    recipe = Recipe.from_yaml_text(SLOW_STEP_RECIPE)
    recipe.base_dir = str(tmp_path)
    inbox.put(RunSequence(recipe, "Main"))
    instance.poll_core()
    deadline = time.monotonic() + REACHED_TIMEOUT_S
    while not any(isinstance(m, StepStarted) for m in list(outbox.queue)):
        assert time.monotonic() < deadline, "the step never started"
        time.sleep(0.01)

    inbox.put(StopSequencer())
    instance.poll_core()
    deadline = time.monotonic() + 3 * REACHED_TIMEOUT_S
    while instance.running:
        assert time.monotonic() < deadline, "the Sequencer never stopped"
        instance.do_periodic_tasks()
        time.sleep(0.01)

    messages = [m for m in drain(outbox) if not isinstance(m, Heartbeat)]
    kinds = [type(m) for m in messages]
    assert kinds.index(RunFinished) < kinds.index(SequencerStopped)
    finished = [m.outcome for m in messages if isinstance(m, StepFinished)]
    names = [o.step_name for o in finished]
    assert "Slow" in names
    assert "Cleans up" in names
    slow = finished[names.index("Slow")]
    assert slow.result is ResultType.DONE
    run_finished = messages[kinds.index(RunFinished)]
    assert run_finished.result is ResultType.STOP


# --------------------------------------------------------------------------
# The engine itself - Phase 1
# --------------------------------------------------------------------------


def load_wait_recipe(instance, inbox, recipe_text=None):
    """
    Give the Sequencer the recipe the run below uses.

    Set on the attribute rather than sent as RunSequence, because RunSequence
    starts a thread and every test below drives `execute_sequence()` itself.
    `recipe` is a public attribute of the class; the message path that writes
    it is pinned by test_run_sequence_takes_the_recipe_from_the_command().
    """
    if recipe_text is None:
        recipe = Recipe.from_file(str(WAIT_RECIPE))
    else:
        recipe = Recipe.from_yaml_text(recipe_text)
    instance.recipe = recipe
    return recipe


def test_run_sequence_executes_steps_in_order(sequencer):
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox)

    instance.execute_sequence("Main")

    started = [m.step_name for m in drain(outbox) if isinstance(m, StepStarted)]
    assert started == ["First wait", "Second wait"]


def test_each_step_result_is_reported_to_core(sequencer):
    """Per-step StepFinished events, so an HMI can update live."""
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox)

    instance.execute_sequence("Main")

    finished = [m.outcome for m in drain(outbox) if isinstance(m, StepFinished)]
    assert [o.step_name for o in finished] == ["First wait", "Second wait"]
    assert all(o.result is ResultType.DONE for o in finished)


def test_a_failing_step_produces_a_step_result_not_a_silent_continue(sequencer):
    """
    The failure is reported as its own StepResult, and the sequence carries on
    (the continue_on_error: True default, step.md 3.1) - so the run still ends
    ERROR through the aggregate, not by abandoning the remaining steps.
    """
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox, FAILING_RECIPE)

    instance.execute_sequence("Main")

    messages = drain(outbox)
    finished = [m.outcome for m in messages if isinstance(m, StepFinished)]
    assert [o.step_name for o in finished] == ["Bad wait", "Never runs"]
    assert finished[0].result is ResultType.ERROR
    assert "wait_time" in finished[0].error_info
    run_finished = [m for m in messages if isinstance(m, RunFinished)]
    assert [m.result for m in run_finished] == [ResultType.ERROR]


def test_a_step_that_halts_the_run_reports_error_not_stop(sequencer):
    """
    A run the recipe ended itself must stay distinguishable from one the
    operator stopped.

    The halt deliberately does not touch `stop_requested`, so
    execute_sequence()'s `if self.stop_requested: result = ResultType.STOP`
    does not fire and RunFinished carries the real aggregate. Borrowing that
    flag would leave the operator unable to tell "I pressed Stop" from "a step
    marked continue_on_error: false failed".
    """
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox, HALTING_RECIPE)

    instance.execute_sequence("Main")

    assert instance.stop_requested is False
    messages = drain(outbox)
    finished = [m.outcome for m in messages if isinstance(m, StepFinished)]
    assert [o.result for o in finished] == [ResultType.ERROR, ResultType.SKIP]
    assert "stopped at step 'Bad wait'" in finished[1].error_info
    run_finished = [m for m in messages if isinstance(m, RunFinished)]
    assert [m.result for m in run_finished] == [ResultType.ERROR]


#: A recipe whose test code ends the program, with a teardown behind it.
EXITING_RECIPE = f"""\
name: Exits
version: {CURRENT_VERSION}
description: Test code that calls sys.exit().
main_sequence: Main
---
sequence_name: Main
steps:
  - steptype: PythonModule
    step_name: Exits
    module: exiting_code.py
    method_name: leave
  - steptype: Wait
    step_name: Never runs
    wait_time: '0'
teardown_steps:
  - steptype: Wait
    step_name: Cleans up
    wait_time: '0'
"""


def load_exiting_recipe(instance, tmp_path, exit_code):
    (tmp_path / "exiting_code.py").write_text(
        f"import sys\n\ndef leave():\n    sys.exit({exit_code})\n", encoding="utf-8"
    )
    recipe = Recipe.from_yaml_text(EXITING_RECIPE)
    recipe.base_dir = str(tmp_path)
    instance.recipe = recipe


@pytest.mark.parametrize("exit_code", ["", "0", "3"])
def test_test_code_that_calls_sys_exit_is_a_step_error(sequencer, tmp_path, exit_code):
    """
    sys.exit() is not a way out of the run: the step is ERROR whatever the
    code - it never returned, so there is nothing to judge - the run halts the
    way it does on any ERROR, its teardown still runs, and RunFinished is sent.
    """
    instance, outbox, _inbox = sequencer
    load_exiting_recipe(instance, tmp_path, exit_code)

    instance.execute_sequence("Main")

    messages = drain(outbox)
    finished = {}
    for message in messages:
        if isinstance(message, StepFinished):
            finished[message.outcome.step_name] = message.outcome
    assert finished["Exits"].result is ResultType.ERROR
    assert "SystemExit" in finished["Exits"].error_info
    assert finished["Cleans up"].result is ResultType.DONE
    run_finished = [m for m in messages if isinstance(m, RunFinished)]
    assert [m.result for m in run_finished] == [ResultType.ERROR]


def test_a_failure_after_the_steps_still_finishes_the_run_as_error(sequencer, monkeypatch):
    """
    Every step passed, then the end of the run broke: RunFinished is still
    sent - or every frontend shows the run as going for ever - and the run is
    ERROR, with the steps' outcomes kept.
    """
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox)

    def broken_summary(*args):
        raise RuntimeError("the summary broke")

    monkeypatch.setattr(instance, "log_run_summary", broken_summary)

    instance.execute_sequence("Main")

    messages = drain(outbox)
    errors = [m for m in messages if isinstance(m, ModuleError)]
    assert any("the summary broke" in m.message for m in errors)
    run_finished = [m for m in messages if isinstance(m, RunFinished)]
    assert [m.result for m in run_finished] == [ResultType.ERROR]
    assert run_finished[0].outcomes
    assert all(o.result is ResultType.DONE for o in run_finished[0].outcomes)


@pytest.mark.parametrize("raised", [RuntimeError("devices broke"), SystemExit(0)])
def test_a_failure_outside_the_steps_still_sends_run_finished(sequencer, monkeypatch, raised):
    """
    Not only step failures: the run's scope raising on its exit, or a
    sys.exit() outside any step, must not leave the run without its end -
    and the steps all ran, so RunFinished still carries their outcomes.
    """
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox)

    @contextlib.contextmanager
    def breaking_run_scope():
        yield
        raise raised

    monkeypatch.setattr(sequencer_module.pyhal, "run_scope", breaking_run_scope)

    instance.execute_sequence("Main")

    messages = drain(outbox)
    assert any(isinstance(m, ModuleError) for m in messages)
    run_finished = [m for m in messages if isinstance(m, RunFinished)]
    assert [m.result for m in run_finished] == [ResultType.ERROR]
    assert run_finished[0].outcomes
    assert all(o.result is ResultType.DONE for o in run_finished[0].outcomes)


def test_stop_requested_is_checked_between_steps_not_inside_one(sequencer):
    """
    A step must be allowed to leave its hardware in a known state, so no step
    body runs once the flag is set before the run.

    Each step still *reports*, as SKIP: run_steps() records every step it did
    not run rather than dropping it, so the frontend's pre-filled rows all
    settle and the report has a row per step. The run itself is STOP.
    """
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox)
    instance.stop_requested = True

    instance.execute_sequence("Main")

    messages = drain(outbox)
    finished = [m.outcome for m in messages if isinstance(m, StepFinished)]
    assert [o.step_name for o in finished] == ["First wait", "Second wait"]
    assert [o.result for o in finished] == [ResultType.SKIP, ResultType.SKIP]
    assert "stopped by the operator" in finished[0].error_info
    run_finished = [m for m in messages if isinstance(m, RunFinished)]
    assert [m.result for m in run_finished] == [ResultType.STOP]


def test_an_abort_between_steps_reports_the_finished_steps(sequencer, monkeypatch):
    """
    A mid-run abort is not an empty run: the steps that did complete are facts
    about the bench and have to reach CORE, or the report of an aborted run
    would show nothing at all.

    The sibling test above sets the flag before the run, so no step body runs at
    all. Here it is set from *inside* step 1, which is where the between-steps
    check in Step.run_steps() is the only thing keeping step 2 from starting -
    step 2 still reports, as SKIP, but its body must never be entered.
    """
    from pypts.step.wait_step import WaitStep

    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox)

    real_step = WaitStep._step
    first_call = []

    def stops_after_the_first_step(self, runtime, step_input):
        """Completes normally - the abort must land at the boundary, not in here."""
        if not first_call:
            first_call.append(self.name)
            instance.stop_requested = True
        return real_step(self, runtime, step_input)

    monkeypatch.setattr(WaitStep, "_step", stops_after_the_first_step)

    instance.execute_sequence("Main")

    assert first_call == ["First wait"]

    messages = [m for m in drain(outbox) if not isinstance(m, Heartbeat)]
    started = [m for m in messages if isinstance(m, StepStarted)]
    finished = [m for m in messages if isinstance(m, StepFinished)]
    assert [m.step_name for m in started] == ["First wait", "Second wait"]
    assert [m.outcome.step_name for m in finished] == ["First wait", "Second wait"]
    assert [m.outcome.result for m in finished] == [ResultType.DONE, ResultType.SKIP]

    assert isinstance(messages[-1], RunFinished)
    assert messages[-1].result is ResultType.STOP
    assert [o.step_name for o in messages[-1].outcomes] == ["First wait", "Second wait"]


def test_sequence_result_is_sent_once_at_the_end(sequencer):
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox)

    instance.execute_sequence("Main")

    messages = drain(outbox)
    assert len([m for m in messages if isinstance(m, RunStarted)]) == 1
    assert len([m for m in messages if isinstance(m, SequenceFinished)]) == 1
    run_finished = [m for m in messages if isinstance(m, RunFinished)]
    assert len(run_finished) == 1
    assert run_finished[0].result is ResultType.DONE
    assert [o.step_name for o in run_finished[0].outcomes] == ["First wait", "Second wait"]
    # RunFinished is the last thing a run says.
    assert isinstance(messages[-1], RunFinished)


#: Main calls a group of two waits between two waits of its own.
GROUPED_RECIPE = f"""\
name: Grouped
version: {CURRENT_VERSION}
main_sequence: Main
---
sequence_name: Main
steps:
  - steptype: Wait
    step_name: Before
    wait_time: '0'
  - steptype: Sequence
    sequence_name: Group
  - steptype: Wait
    step_name: After
    wait_time: '0'
---
sequence_name: Group
steps:
  - steptype: Wait
    step_name: Inside one
    wait_time: '0'
  - steptype: Wait
    step_name: Inside two
    wait_time: '0'
"""


def test_run_finished_carries_every_real_step_and_no_group_rows(sequencer):
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox, GROUPED_RECIPE)

    instance.execute_sequence("Main")

    messages = drain(outbox)
    finished = [m for m in messages if isinstance(m, StepFinished)]
    run_finished = [m for m in messages if isinstance(m, RunFinished)]
    assert [m.outcome.step_name for m in finished] == [
        "Before",
        "Inside one",
        "Inside two",
        "Group",
        "After",
    ]
    assert run_finished[0].result is ResultType.DONE
    assert [o.step_name for o in run_finished[0].outcomes] == [
        "Before",
        "Inside one",
        "Inside two",
        "After",
    ]


def test_running_without_a_recipe_is_refused_with_an_error(sequencer):
    instance, outbox, _inbox = sequencer

    instance.execute_sequence("Main")

    messages = drain(outbox)
    errors = [m for m in messages if isinstance(m, ModuleError)]
    assert len(errors) == 1
    assert "no recipe is loaded" in errors[0].message
    assert not [m for m in messages if isinstance(m, RunStarted)], (
        "a refused run must not start reporting one"
    )


def test_an_unknown_sequence_name_is_refused_listing_the_real_ones(sequencer):
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox)

    instance.execute_sequence("Setup")

    errors = [m for m in drain(outbox) if isinstance(m, ModuleError)]
    assert len(errors) == 1
    assert "Setup" in errors[0].message
    assert "Main" in errors[0].message


# --------------------------------------------------------------------------
# Run metadata - the globals the Report stamps on every row
# --------------------------------------------------------------------------

#: A recipe whose first step writes the serial number into a global, the way
#: the best-practices guide proposes. UserWrite would ask the operator; a
#: PythonModule step keeps this test free of a fake frontend, and what is under
#: test is the watching, not the asking.
METADATA_RECIPE = f"""\
name: With a serial number
version: {CURRENT_VERSION}
""" + """\
description: Captures the serial number, then waits.
main_sequence: Main
globals:
  operator: A. Tester
report_metadata: [serial_number, operator]
---
sequence_name: Main
steps:
  - steptype: Wait
    step_name: Before
    wait_time: '0'
  - steptype: PythonModule
    step_name: get_serial_number
    module: metadata_module.py
    method_name: read_serial
    outputs:
      output: {type: global, global_name: serial_number}
  - steptype: Wait
    step_name: After
    wait_time: '0'
"""


def metadata_values(outbox):
    """Every RunMetadata the Sequencer sent, flattened in order."""
    return [m.values for m in drain(outbox) if isinstance(m, RunMetadata)]


def test_run_started_carries_the_recipe_and_pypts_versions(sequencer):
    """The Report opens its CSV on this message, so everything knowable goes on it."""
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox)

    instance.execute_sequence("Main")

    started = next(m for m in drain(outbox) if isinstance(m, RunStarted))
    assert started.recipe_version == CURRENT_VERSION
    assert started.pypts_version == __version__
    assert started.metadata_names == ("serial_number",)


def test_a_metadata_global_is_reported_when_a_step_sets_it(sequencer, tmp_path):
    instance, outbox, _inbox = sequencer
    (tmp_path / "metadata_module.py").write_text(
        "def read_serial():\n    return 'SN-0042'\n", encoding="utf-8"
    )
    recipe = Recipe.from_yaml_text(METADATA_RECIPE)
    recipe.base_dir = str(tmp_path)
    instance.recipe = recipe

    instance.execute_sequence("Main")

    sent = metadata_values(outbox)
    # `operator` is set in the recipe header, so it is reported before any step
    # runs; `serial_number` only once the step that reads it has.
    assert sent[0] == (("operator", "A. Tester"),)
    assert (("serial_number", "SN-0042"),) in sent


def test_a_metadata_global_is_reported_once_not_per_event(sequencer, tmp_path):
    """Every event looks, but only a change is sent - the Report must not be
    told the same serial number twenty times."""
    instance, outbox, _inbox = sequencer
    (tmp_path / "metadata_module.py").write_text(
        "def read_serial():\n    return 'SN-0042'\n", encoding="utf-8"
    )
    recipe = Recipe.from_yaml_text(METADATA_RECIPE)
    recipe.base_dir = str(tmp_path)
    instance.recipe = recipe

    instance.execute_sequence("Main")

    sent = metadata_values(outbox)
    serials = [values for values in sent if values[0][0] == "serial_number"]
    assert len(serials) == 1


def test_a_recipe_that_names_no_metadata_sends_none(sequencer):
    instance, outbox, inbox = sequencer
    no_metadata = WAIT_RECIPE.read_text(encoding="utf-8").replace(
        "main_sequence: Main", "main_sequence: Main\nreport_metadata: []"
    )
    load_wait_recipe(instance, inbox, recipe_text=no_metadata)

    instance.execute_sequence("Main")

    assert metadata_values(outbox) == []


# --------------------------------------------------------------------------
# Pause and resume - a hold at the boundary before a main step
# --------------------------------------------------------------------------

#: Three main steps and one teardown step: a step to press Pause during, a
#: step to hold before, a last step for the pause to lapse on, and a cleanup
#: that must never be held.
PAUSE_RECIPE = f"""\
name: Pausable
version: {CURRENT_VERSION}
description: Three waits and a cleanup.
main_sequence: Main
---
sequence_name: Main
steps:
  - steptype: Wait
    step_name: First
    wait_time: '0'
  - steptype: Wait
    step_name: Second
    wait_time: '0'
  - steptype: Wait
    step_name: Third
    wait_time: '0'
teardown_steps:
  - steptype: Wait
    step_name: Cleanup
    wait_time: '0'
"""

#: The operator's line when a pause finds no step left to hold before.
LAPSED_LINE = "The run was not paused: no steps were left."


def gate_a_step(monkeypatch, gated_name):
    """
    Make one Wait step stop inside its body until the test lets it go.

    Pause is only meaningful while a step is running, so every test below
    needs a step that is genuinely in flight when the command arrives.
    Returns (entered, release): the first is set once the step is inside, the
    second lets it finish.
    """
    from pypts.step.wait_step import WaitStep

    real_step = WaitStep._step
    entered = threading.Event()
    release = threading.Event()

    def gated(self, runtime, step_input):
        if self.name == gated_name:
            entered.set()
            release.wait(timeout=REACHED_TIMEOUT_S)
        return real_step(self, runtime, step_input)

    monkeypatch.setattr(WaitStep, "_step", gated)
    return entered, release


def send_command(instance, inbox, command):
    """Deliver one command the way the event loop would."""
    inbox.put(command)
    instance.poll_core()


def press_pause_during(instance, inbox, monkeypatch, step_name):
    """
    Start the pause recipe on its own thread and press Pause while `step_name`
    is running. Returns the handle that lets that step finish.
    """
    entered, release = gate_a_step(monkeypatch, step_name)
    send_command(instance, inbox, RunSequence(Recipe.from_yaml_text(PAUSE_RECIPE), "Main"))
    assert entered.wait(timeout=REACHED_TIMEOUT_S), f"step '{step_name}' was never reached"
    send_command(instance, inbox, PauseSequence())
    return release


def collect_until(outbox, message_type, collected):
    """
    Read the outbox into `collected` until a `message_type` arrives, and return it.

    A synchronisation point rather than a sleep: it returns the moment the
    sequence thread says the thing the test is waiting for.
    """
    deadline = time.monotonic() + REACHED_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            message = outbox.get(timeout=0.05)
        except queue.Empty:
            continue
        collected.append(message)
        if isinstance(message, message_type):
            return message
    pytest.fail(f"no {message_type.__name__} arrived within {REACHED_TIMEOUT_S} s")


def finish_the_run(instance, outbox, collected):
    """Wait for the sequence thread to end, then read everything it sent."""
    instance.sequence_thread.join(timeout=REACHED_TIMEOUT_S)
    assert not instance.sequence_is_running(), "the run did not finish"
    collected.extend(drain(outbox))


def started_names(messages):
    return [m.step_name for m in messages if isinstance(m, StepStarted)]


def types_sent(messages, *message_types):
    return [m for m in messages if isinstance(m, message_types)]


def hold_the_run_before_second(instance, outbox, inbox, monkeypatch):
    """Press Pause during 'First' and wait until the hold before 'Second' has begun."""
    release = press_pause_during(instance, inbox, monkeypatch, "First")
    release.set()
    collected = []
    paused = collect_until(outbox, RunPaused, collected)
    return paused, collected


def test_a_paused_run_holds_before_the_next_step_and_says_where(sequencer, monkeypatch):
    """
    The step that was running finishes; the next one does not start. RunPaused
    names the step the run is held before, with the operator's own numbers.
    """
    instance, outbox, inbox = sequencer

    paused, collected = hold_the_run_before_second(instance, outbox, inbox, monkeypatch)

    assert paused == RunPaused(step_name="Second", position=2, total=3)
    assert started_names(collected) == ["First"]
    assert instance.sequence_is_running()

    send_command(instance, inbox, ResumeSequence())
    finish_the_run(instance, outbox, collected)


def test_resume_releases_the_hold_and_run_resumed_comes_first(sequencer, monkeypatch):
    """RunResumed is sent when the hold ends, before the held step starts, and
    the run then finishes normally."""
    instance, outbox, inbox = sequencer
    _paused, collected = hold_the_run_before_second(instance, outbox, inbox, monkeypatch)

    send_command(instance, inbox, ResumeSequence())
    finish_the_run(instance, outbox, collected)

    assert len(types_sent(collected, RunPaused)) == 1
    assert len(types_sent(collected, RunResumed)) == 1
    order = types_sent(collected, RunResumed, StepStarted)
    assert isinstance(order[1], RunResumed)
    assert order[2].step_name == "Second"
    assert started_names(collected) == ["First", "Second", "Third", "Cleanup"]
    assert types_sent(collected, RunFinished)[0].result is ResultType.DONE
    assert instance.pause_requested is False


def test_a_stop_during_a_hold_ends_it_and_skips_the_rest(sequencer, monkeypatch):
    """
    Stop while held: the hold ends (RunResumed), the remaining main steps are
    recorded SKIP, teardown still runs, and the run is STOP.
    """
    instance, outbox, inbox = sequencer
    _paused, collected = hold_the_run_before_second(instance, outbox, inbox, monkeypatch)

    send_command(instance, inbox, StopSequence())
    finish_the_run(instance, outbox, collected)

    assert len(types_sent(collected, RunResumed)) == 1
    finished = [m.outcome for m in types_sent(collected, StepFinished)]
    assert [(o.step_name, o.result) for o in finished] == [
        ("First", ResultType.DONE),
        ("Second", ResultType.SKIP),
        ("Third", ResultType.SKIP),
        ("Cleanup", ResultType.DONE),
    ]
    assert types_sent(collected, RunFinished)[0].result is ResultType.STOP


def test_a_pause_during_the_last_step_lapses_and_says_so_once(sequencer, monkeypatch, caplog):
    """
    No main step is left to hold before, and teardown is never held: no
    RunPaused, one INFO line before teardown starts, and the flag is cleared.
    """
    instance, outbox, inbox = sequencer

    with caplog.at_level(logging.INFO):
        release = press_pause_during(instance, inbox, monkeypatch, "Third")
        release.set()
        collected = []
        finish_the_run(instance, outbox, collected)

    assert types_sent(collected, RunPaused, RunResumed) == []
    assert started_names(collected) == ["First", "Second", "Third", "Cleanup"]
    assert instance.pause_requested is False

    messages = [record.message for record in caplog.records]
    lapsed = [r for r in caplog.records if r.message == LAPSED_LINE]
    assert len(lapsed) == 1
    assert lapsed[0].levelno == logging.INFO
    assert messages.index(LAPSED_LINE) < messages.index("Teardown step 1/1 'Cleanup' started.")


def test_resume_before_the_hold_begins_cancels_the_pause_silently(sequencer, monkeypatch):
    """Pause then Resume while the same step is still running: nothing is held,
    and no event says otherwise."""
    instance, outbox, inbox = sequencer
    release = press_pause_during(instance, inbox, monkeypatch, "First")

    send_command(instance, inbox, ResumeSequence())
    release.set()
    collected = []
    finish_the_run(instance, outbox, collected)

    assert types_sent(collected, RunPaused, RunResumed) == []
    assert started_names(collected) == ["First", "Second", "Third", "Cleanup"]
    assert types_sent(collected, RunFinished)[0].result is ResultType.DONE


def test_teardown_is_never_held(sequencer, monkeypatch):
    """A Pause pressed during cleanup does not hold it: the bench must get back
    to a known state."""
    instance, outbox, inbox = sequencer
    release = press_pause_during(instance, inbox, monkeypatch, "Cleanup")

    release.set()
    collected = []
    finish_the_run(instance, outbox, collected)

    assert types_sent(collected, RunPaused, RunResumed) == []
    assert types_sent(collected, RunFinished)[0].result is ResultType.DONE


def test_a_pause_from_a_finished_run_does_not_hold_the_next_one(sequencer):
    """`pause_requested` is cleared when a run starts, like `stop_requested`."""
    instance, _outbox, inbox = sequencer
    instance.pause_requested = True

    release = start_a_blocking_sequence(instance, inbox)
    assert instance.pause_requested is False

    release.set()


def test_pause_and_resume_with_nothing_running_are_harmless(sequencer):
    """Nothing to hold: the flag stays down and nothing is sent."""
    instance, outbox, inbox = sequencer

    send_command(instance, inbox, PauseSequence())
    assert instance.pause_requested is False
    send_command(instance, inbox, ResumeSequence())

    assert [m for m in drain(outbox) if not isinstance(m, Heartbeat)] == []


# --- the hardware layer: one HAL scope per run ----------------------------------------
#
# A HalServer runs in threads of the test process, on a free port, with real driver
# processes (as in test_pyhal_client.py and test_hal_link.py); the test connects the
# process's client to it with connect_only(port, scope=False), as CORE's HAL link would.

LOOPBACK_BENCH = "[loop1]\ndriver = pyhal.drivers.loopback.LoopbackDriver\n"


class RawClient:
    """A spare connection to the HAL, for `status` and for stopping the server."""

    def __init__(self, port: int) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=20)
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

    def close(self) -> None:
        self.stream.close()
        self.sock.close()


def reset_the_hal_client() -> None:
    """Close and forget the process's HAL client, its scope and its connect state."""
    with client._state_lock:
        left = client._client
    if left is not None:
        left.close()
    with client._state_lock:
        client._client = None
        client._scope_active = False
        client._scope_devices = []
        client._connect_problem = None
    client._connect_settled.set()


@pytest.fixture
def loopback_hal(tmp_path):
    """A HalServer serving a bench with `loop1`; stopped, and the client reset, afterwards."""
    reset_the_hal_client()
    bench = tmp_path / "hal_bench.ini"
    bench.write_text(LOOPBACK_BENCH, encoding="utf-8")
    hal = HalServer(bench, 0, log_path="")
    hal.start()
    yield hal
    reset_the_hal_client()
    if not hal._exited.is_set():
        with contextlib.suppress(OSError):
            raw = RawClient(hal.port)
            if isinstance(raw.hello, messages.Hello):
                raw.request("shutdown")
            raw.close()
    waiter = threading.Thread(target=hal.serve_until_stopped)
    waiter.start()
    waiter.join(timeout=120)
    assert not waiter.is_alive(), "the HAL server did not exit"
    assert multiprocessing.active_children() == []


BENCH_CODE = '''
from pyhal import get_device


def echo_twice(text):
    device = get_device("loop1")
    return device.echo(text) + device.echo(text)


def use_a_missing_device():
    get_device("nothing_here")
'''

BENCH_RECIPE = f"""\
name: Bench run
version: {CURRENT_VERSION}
---
sequence_name: Main
steps:
  - steptype: PythonModule
    step_name: Missing device
    module: bench_code.py
    method_name: use_a_missing_device
  - steptype: PythonModule
    step_name: Echo through the device
    module: bench_code.py
    method_name: echo_twice
    inputs:
      text: hi
    outputs:
      output: {{type: equals, value: hihi}}
"""


def write_bench_recipe(tmp_path):
    (tmp_path / "bench_code.py").write_text(BENCH_CODE, encoding="utf-8")
    recipe_path = tmp_path / "bench.yml"
    recipe_path.write_text(BENCH_RECIPE, encoding="utf-8")
    return Recipe.from_file(str(recipe_path))


def device_step_results(outbox):
    finished = {}
    for message in drain(outbox):
        if isinstance(message, StepFinished):
            finished[message.outcome.step_name] = message.outcome.result
    return finished


def test_a_run_reaches_its_devices_and_closes_them_at_the_end(sequencer, tmp_path, loopback_hal):
    instance, outbox, _ = sequencer
    client.connect_only(loopback_hal.port, scope=False)
    instance.recipe = write_bench_recipe(tmp_path)

    instance.execute_sequence("Main")

    assert device_step_results(outbox) == {
        "Missing device": ResultType.ERROR,
        "Echo through the device": ResultType.PASS,
    }
    spare = RawClient(loopback_hal.port)
    try:
        report = spare.request("status")
    finally:
        spare.close()
    assert isinstance(report, messages.StatusReport)
    states = {row["name"]: row["state"] for row in report.devices}
    assert states["loop1"] == "configured"
    with pytest.raises(DriverError, match="No HAL scope is active"):
        client.get_device("loop1")


def test_a_run_waits_for_the_startup_connect(sequencer, tmp_path, loopback_hal):
    """CORE's connect may still be running when the first run starts: run_scope() waits."""
    instance, outbox, _ = sequencer
    instance.recipe = write_bench_recipe(tmp_path)
    client.connect_pending()

    def connect_later():
        time.sleep(0.5)
        client.connect_only(loopback_hal.port, scope=False)

    connecting = threading.Thread(target=connect_later)
    connecting.start()
    try:
        instance.execute_sequence("Main")
    finally:
        connecting.join(timeout=REACHED_TIMEOUT_S)

    assert device_step_results(outbox)["Echo through the device"] is ResultType.PASS



# --------------------------------------------------------------------------
# The run folder and the run log
# --------------------------------------------------------------------------


def test_run_started_names_the_run_folder_the_sequencer_made(sequencer, tmp_path):
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox)

    instance.execute_sequence("Main")

    started = next(m for m in drain(outbox) if isinstance(m, RunStarted))
    run_dir = Path(started.run_dir)
    assert run_dir.is_dir()
    assert run_dir.parent == tmp_path / "reports"
    # No Logger process in a unit test, so no run log was started.
    assert started.run_log_path == ""


def test_the_run_log_spans_exactly_the_run(sequencer, monkeypatch, caplog):
    """
    Started before RunStarted, ended before RunFinished and after the summary,
    so every line of the run - its summary included - is in the run's folder.
    """
    from pypts.sequencer import sequencer as sequencer_module

    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox)
    events = []

    def fake_start(path):
        events.append(("start", path))
        return True

    def fake_end():
        summary_logged = any("Run summary" in r.getMessage() for r in caplog.records)
        events.append(("end", summary_logged))
        return True

    monkeypatch.setattr(sequencer_module, "start_run_log", fake_start)
    monkeypatch.setattr(sequencer_module, "end_run_log", fake_end)
    real_send = instance.core.send

    def recording_send(message):
        events.append(("send", type(message).__name__))
        real_send(message)

    monkeypatch.setattr(instance.core, "send", recording_send)

    with caplog.at_level(logging.INFO):
        instance.execute_sequence("Main")

    kinds = [event[0] if event[0] != "send" else event[1] for event in events]
    assert kinds.index("start") < kinds.index("RunStarted")
    assert kinds.index("RunStarted") < kinds.index("end") < kinds.index("RunFinished")
    assert ("end", True) in events

    started = next(m for m in drain(outbox) if isinstance(m, RunStarted))
    run_log = Path(events[0][1])
    assert started.run_log_path == str(run_log)
    assert run_log.parent == Path(started.run_dir)
    assert run_log.name.startswith("pypts_")


def test_a_run_folder_that_cannot_be_made_does_not_stop_the_run(sequencer, tmp_path):
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox)
    not_a_folder = tmp_path / "a_file"
    not_a_folder.write_text("", encoding="utf-8")
    instance.reports_dir = lambda: str(not_a_folder)

    instance.execute_sequence("Main")

    messages = drain(outbox)
    started = next(m for m in messages if isinstance(m, RunStarted))
    assert started.run_dir == ""
    assert started.run_log_path == ""
    assert [m for m in messages if isinstance(m, RunFinished)]
    problems = [m for m in messages if isinstance(m, ModuleError)]
    assert problems and "results folder" in problems[0].message


# --------------------------------------------------------------------------
# Engineering mode
# --------------------------------------------------------------------------


#: Two main steps and a teardown step: an engineering run's passes, then its end.
ENGINEERING_RECIPE = f"""\
name: Engineering
version: {CURRENT_VERSION}
description: Passes, then the end.
main_sequence: Main
---
sequence_name: Main
steps:
  - steptype: Wait
    step_name: One
    wait_time: '0'
  - steptype: Wait
    step_name: Two
    wait_time: '0'
teardown_steps:
  - steptype: Wait
    step_name: Cleanup
    wait_time: '0'
"""


def close_by_the_event_loop(instance):
    """What the event loop does with a run that is to end: the close on the sequence thread."""
    instance.do_periodic_tasks()
    assert instance.sequence_thread is not None
    instance.sequence_thread.join(REACHED_TIMEOUT_S)
    assert instance.open_run is None


def last_run_finished(messages):
    return [m for m in messages if isinstance(m, RunFinished)][-1]


def test_an_ordinary_run_is_not_kept_open_and_has_no_passes(sequencer):
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox)

    instance.execute_sequence("Main")

    messages = drain(outbox)
    started = next(m for m in messages if isinstance(m, RunStarted))
    assert started.keep_open is False
    assert started.run_dir != ""
    assert not [m for m in messages if isinstance(m, PassStarted | PassFinished | RunEnding)]
    assert instance.open_run is None


def test_an_engineering_pass_leaves_the_run_open(sequencer):
    """Ticked teardown rows run in the pass; RunFinished waits for the end."""
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox, ENGINEERING_RECIPE)

    instance.execute_sequence("Main", (), True)

    messages = drain(outbox)
    started = next(m for m in messages if isinstance(m, RunStarted))
    assert started.keep_open is True
    assert [m for m in messages if isinstance(m, PassStarted)] == [PassStarted(pass_number=1)]
    finished_pass = next(m for m in messages if isinstance(m, PassFinished))
    assert finished_pass.pass_number == 1
    assert finished_pass.result is ResultType.DONE
    assert [o.step_name for o in finished_pass.outcomes] == ["One", "Two", "Cleanup"]
    assert not [m for m in messages if isinstance(m, RunFinished)]
    assert instance.open_run is not None


def test_a_later_pass_is_the_same_run_and_the_end_runs_the_whole_teardown(sequencer):
    instance, outbox, inbox = sequencer
    recipe = load_wait_recipe(instance, inbox, ENGINEERING_RECIPE)
    one, two = recipe.sequences["Main"].steps
    cleanup = recipe.sequences["Main"].teardown_steps[0]

    instance.execute_sequence("Main", (two.id, cleanup.id), True)
    run_globals = instance.open_run.run_globals
    instance.execute_sequence("Main", (one.id, cleanup.id), True)
    assert instance.open_run.run_globals is run_globals
    instance.end_run()
    close_by_the_event_loop(instance)

    messages = drain(outbox)
    assert len([m for m in messages if isinstance(m, RunStarted)]) == 1
    assert [m.pass_number for m in messages if isinstance(m, PassStarted)] == [1, 2]
    ending = messages.index(RunEnding())
    ran_at_the_end = [m.step_name for m in messages[ending:] if isinstance(m, StepStarted)]
    assert ran_at_the_end == ["Cleanup"]
    finished = last_run_finished(messages)
    assert [o.step_name for o in finished.outcomes] == ["One", "Two", "Cleanup"]
    assert finished.result is ResultType.DONE


def test_a_stopped_pass_leaves_the_earlier_results_standing(sequencer):
    """A SKIP - not run, the pass was stopped - never replaces a step's result."""
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox, ENGINEERING_RECIPE)

    instance.execute_sequence("Main", (), True)
    instance.stop_requested = True
    instance.execute_sequence("Main", (), True)
    instance.end_run()
    close_by_the_event_loop(instance)

    messages = drain(outbox)
    second_pass = [m for m in messages if isinstance(m, PassFinished)][1]
    assert second_pass.result is ResultType.STOP
    finished = last_run_finished(messages)
    assert [(o.step_name, o.result) for o in finished.outcomes] == [
        ("One", ResultType.DONE),
        ("Two", ResultType.DONE),
        ("Cleanup", ResultType.DONE),
    ]


def a_result(step_id, result):
    """What OpenRun.record() reads off a StepResult: the step's id and the verdict."""
    return SimpleNamespace(step=SimpleNamespace(id=step_id), result=result)


def test_the_latest_result_counts_but_a_skip_never_replaces_one():
    run = OpenRun(
        recipe=None,
        sequence=None,
        sequence_name="Main",
        keep_open=True,
        run_dir="",
        run_log_path="",
        run_globals={},
        reported_metadata={},
        session=None,
        emit=print,
        began=0.0,
    )
    first, second = uuid4(), uuid4()
    first_fails = a_result(first, ResultType.FAIL)
    second_passes = a_result(second, ResultType.PASS)
    run.pass_number = 1
    run.record([first_fails, second_passes], ResultType.FAIL)
    first_passes = a_result(first, ResultType.PASS)
    run.pass_number = 2
    run.record([first_passes, a_result(second, ResultType.SKIP)], ResultType.STOP)

    assert run.final_results() == [first_passes, second_passes]
    assert run.verdict() is ResultType.PASS


def test_left_out_steps_record_nothing_and_are_counted_for_the_technician(sequencer, caplog):
    instance, outbox, inbox = sequencer
    recipe = load_wait_recipe(instance, inbox)
    second = recipe.sequences["Main"].steps[1]

    with caplog.at_level(logging.INFO):
        instance.execute_sequence("Main", (second.id,), False)

    finished = [m.outcome for m in drain(outbox) if isinstance(m, StepFinished)]
    assert [o.step_name for o in finished] == ["First wait"]
    assert "Engineering run: 1 of 2 steps left out." in caplog.text


def test_another_command_is_refused_while_an_engineering_run_is_open(sequencer):
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox, ENGINEERING_RECIPE)
    instance.execute_sequence("Main", (), True)
    drain(outbox)

    instance.run_sequence("Main", (), False)

    problems = [m for m in drain(outbox) if isinstance(m, ModuleError)]
    assert problems
    assert "engineering run is open" in problems[0].message
    assert instance.sequence_thread is None


def test_a_halt_in_an_engineering_pass_ends_the_run(sequencer):
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox, HALTING_RECIPE)

    instance.execute_sequence("Main", (), True)

    assert instance.end_run_requested is True
    close_by_the_event_loop(instance)
    messages = drain(outbox)
    assert RunEnding() in messages
    assert last_run_finished(messages).result is ResultType.ERROR


def test_forgetting_the_recipe_ends_the_open_run_first(sequencer):
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox, ENGINEERING_RECIPE)
    instance.execute_sequence("Main", (), True)

    instance.forget_recipe()
    assert instance.recipe is not None
    close_by_the_event_loop(instance)
    instance.do_periodic_tasks()

    assert instance.recipe is None
    assert [m for m in drain(outbox) if isinstance(m, RunFinished)]


def test_closing_the_application_ends_the_open_run_before_the_goodbye(sequencer):
    instance, outbox, inbox = sequencer
    load_wait_recipe(instance, inbox, ENGINEERING_RECIPE)
    instance.execute_sequence("Main", (), True)
    drain(outbox)

    instance.stop()
    assert instance.running is True
    close_by_the_event_loop(instance)
    instance.do_periodic_tasks()

    ends = [
        type(m)
        for m in drain(outbox)
        if isinstance(m, RunEnding | RunFinished | SequencerStopped)
    ]
    assert ends == [RunEnding, RunFinished, SequencerStopped]
    assert instance.running is False


def test_run_sequence_hands_the_run_options_to_the_sequence_thread(sequencer):
    instance, _outbox, _inbox = sequencer
    seen = []
    done = threading.Event()

    def records(sequence_name, excluded_step_ids, keep_open):
        seen.append((sequence_name, excluded_step_ids, keep_open))
        done.set()

    instance.execute_sequence = records
    step_id = uuid4()
    instance.handle_core_message(
        RunSequence(
            recipe=wait_recipe(),
            sequence_name="Main",
            excluded_step_ids=(step_id,),
            keep_open=True,
        )
    )

    assert done.wait(REACHED_TIMEOUT_S)
    assert seen == [("Main", (step_id,), True)]


# --- the stream session: one per run ---------------------------------------------------

STREAM_CODE = '''
import threading

from pypts.stream_handler import register_stream

import stream_state


def push_three():
    stream = register_stream("sine", "V")
    stream_state.HANDLES["sine"] = stream
    for i in range(3):
        stream.push(float(i), float(i) * 2)


def push_nothing_named_sine():
    stream = register_stream("other")
    stream.push(0.0, 0.0)


def push_and_keep_pushing():
    stream = register_stream("late")
    stream_state.HANDLES["late"] = stream
    stream.push(0.0, 0.0)

    def later():
        stream_state.GATES["go"].wait(timeout=10)
        try:
            for i in range(3):
                stream.push(float(i), 1.0)
        finally:
            stream_state.GATES["done"].set()

    threading.Thread(target=later, daemon=True).start()
'''


def write_stream_recipe(tmp_path, steps_yaml):
    """A recipe whose PythonModule steps are the stream code above."""
    (tmp_path / "stream_code.py").write_text(STREAM_CODE, encoding="utf-8")
    recipe_path = tmp_path / "stream.yml"
    header = f"name: Streams\nversion: {CURRENT_VERSION}\n---\nsequence_name: Main\nsteps:\n"
    recipe_path.write_text(header + steps_yaml, encoding="utf-8")
    return Recipe.from_file(str(recipe_path))


PUSH_THREE_STEP = """\
  - steptype: PythonModule
    step_name: Sine
    module: stream_code.py
    method_name: push_three
    graph: sine
"""


@pytest.fixture
def stream_state(tmp_path, monkeypatch):
    """The module the stream test code shares with the test, importable and fresh."""
    import importlib
    import sys

    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop("stream_state", None)
    (tmp_path / "stream_state.py").write_text("HANDLES = {}\nGATES = {}\n", encoding="utf-8")
    state = importlib.import_module("stream_state")
    yield state
    sys.modules.pop("stream_state", None)


def run_stream_recipe(sequencer, tmp_path, steps_yaml, no_folder=False):
    """An ordinary run of the stream recipe; `no_folder` makes its run folder fail."""
    instance, outbox, _ = sequencer
    instance.recipe = write_stream_recipe(tmp_path, steps_yaml)
    if no_folder:
        not_a_folder = tmp_path / "not_a_folder"
        not_a_folder.write_text("", encoding="utf-8")
        instance.reports_dir = lambda: str(not_a_folder)
    instance.execute_sequence("Main")
    return drain(outbox)


def test_run_writes_stream_into_run_folder(sequencer, tmp_path, stream_state):
    messages = run_stream_recipe(sequencer, tmp_path, PUSH_THREE_STEP)

    started = next(m for m in messages if isinstance(m, RunStarted))
    csv_path = Path(started.run_dir) / "streams" / "sine.csv"
    lines = csv_path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "x,y [V]"
    assert len(lines) == 4


def test_streams_closed_before_run_finished(sequencer, tmp_path, stream_state, monkeypatch):
    instance, _, _ = sequencer
    closed_at_run_finished = []
    real_send = instance.core.send

    def recording_send(message):
        if isinstance(message, RunFinished):
            closed_at_run_finished.append(stream_state.HANDLES["sine"].closed)
        real_send(message)

    monkeypatch.setattr(instance.core, "send", recording_send)

    run_stream_recipe(sequencer, tmp_path, PUSH_THREE_STEP)

    assert closed_at_run_finished == [True]


def test_typo_graph_logs_warning(sequencer, tmp_path, stream_state, caplog):
    steps = """\
  - steptype: PythonModule
    step_name: Typo
    module: stream_code.py
    method_name: push_nothing_named_sine
    graph: bg_sien
""" + PUSH_THREE_STEP
    with caplog.at_level(logging.WARNING):
        run_stream_recipe(sequencer, tmp_path, steps)

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [
        "Step 'Typo' shows graph 'bg_sien', but no stream of that name was registered."
    ]


def test_no_folder_run_registers_without_error(sequencer, tmp_path, stream_state, caplog):
    with caplog.at_level(logging.WARNING):
        messages = run_stream_recipe(sequencer, tmp_path, PUSH_THREE_STEP, no_folder=True)

    finished = [m for m in messages if isinstance(m, StepFinished)]
    assert [m.outcome.result for m in finished] == [ResultType.DONE]
    assert not (tmp_path / "reports").exists()
    assert not (tmp_path / "streams").exists()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    stream_warnings = [w for w in warnings if "Stream" in w]
    assert len(stream_warnings) == 1
    assert "no run folder" in stream_warnings[0]


SKIPPED_TYPO_STEP = """  - steptype: PythonModule
    step_name: Skipped typo
    module: stream_code.py
    method_name: push_nothing_named_sine
    graph: nosuch
    skip: true
"""

UNREGISTERED_GRAPH_STEP = """  - steptype: PythonModule
    step_name: Unfed graph
    module: stream_code.py
    method_name: push_nothing_named_sine
    graph: nosuch
"""


def test_skipped_graph_step_logs_no_typo_warning(sequencer, tmp_path, stream_state, caplog):
    with caplog.at_level(logging.WARNING):
        messages = run_stream_recipe(sequencer, tmp_path, SKIPPED_TYPO_STEP)

    finished = [m for m in messages if isinstance(m, StepFinished)]
    assert [m.outcome.result for m in finished] == [ResultType.SKIP]
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []


def test_no_folder_run_does_not_judge_graph_names(sequencer, tmp_path, stream_state, caplog):
    with caplog.at_level(logging.WARNING):
        run_stream_recipe(sequencer, tmp_path, UNREGISTERED_GRAPH_STEP, no_folder=True)

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert not [w for w in warnings if "shows graph" in w]


def test_background_pusher_outliving_run_writes_nothing_into_next_run(
    sequencer, tmp_path, stream_state, monkeypatch
):
    stream_state.GATES["go"] = threading.Event()
    stream_state.GATES["done"] = threading.Event()
    hook_calls = []
    monkeypatch.setattr(threading, "excepthook", lambda args: hook_calls.append(args))
    late_step = """\
  - steptype: PythonModule
    step_name: Late
    module: stream_code.py
    method_name: push_and_keep_pushing
"""
    messages = run_stream_recipe(sequencer, tmp_path, late_step)
    first_dir = Path(next(m for m in messages if isinstance(m, RunStarted)).run_dir)
    first_file = first_dir / "streams" / "late.csv"
    rows_after_run_1 = first_file.read_text(encoding="utf-8").splitlines()

    messages = run_stream_recipe(sequencer, tmp_path, PUSH_THREE_STEP)
    second_dir = Path(next(m for m in messages if isinstance(m, RunStarted)).run_dir)
    assert second_dir != first_dir

    stream_state.GATES["go"].set()
    assert stream_state.GATES["done"].wait(REACHED_TIMEOUT_S)

    assert first_file.read_text(encoding="utf-8").splitlines() == rows_after_run_1
    assert sorted(p.name for p in (second_dir / "streams").iterdir()) == ["sine.csv"]
    assert hook_calls == []
