# SPDX-FileCopyrightText: 2025 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
The Sequencer - executes the sequences of a loaded recipe.

Runs as a thread of the Core process. RunSequence brings both the validated
recipe and the name of the sequence to run, and execute_sequence() drives the
step layer (pypts.step) through a Runtime whose emit/should_stop seams point
back here. CORE owns the recipe between runs; this module keeps only the one
it was last asked to run. 

A sequence runs on a thread of its own, not on the event loop. 
"""

import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import pyhal
from pypts._version import __version__
from pypts.config_handler import ConfigHandler
from pypts.logger.log import end_run_log, log, start_run_log
from pypts.messages import QueueWrapper, unhandled
from pypts.messages.blocking_messages import PendingRequests
from pypts.messages.common_messages import ErrorSeverity, ResultType
from pypts.messages.core_sequencer_communication import (
    CoreToSequencer,
    EndRun,
    ForgetRecipe,
    PauseSequence,
    ResumeSequence,
    RunSequence,
    SequencerStopped,
    SequencerToCore,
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
    StepFinished,
    UserPathResponse,
    UserPromptResponse,
    UserTextResponse,
)
from pypts.recipe.recipe import Recipe, Sequence
from pypts.step.python_module_step import forget_loaded_modules
from pypts.step.runtime import Runtime

# Aliased: run_sequence() here is the loop-thread method that *starts* a run;
# the step layer's run_sequence() is the sequence body itself.
from pypts.step.step import (
    StepResult,
    count_verdicts,
    describe_counts,
    real_step_results,
    run_teardown,
)
from pypts.step.step import run_sequence as run_sequence_body
from pypts.stream_handler import StreamSession
from pypts.utilities.error_handling import catch_and_report_errors, report_error, report_problem
from pypts.utilities.heartbeat_manager import SEQUENCER, HeartbeatManager
from pypts.utilities.local_storage import get_log_file_path, make_run_folder


def reports_dir_from_config() -> str:
    """Where run folders go - `paths.reports_dir` of this process's config.ini."""
    return str(ConfigHandler().get_parameter("paths.reports_dir"))


#: How often a held run looks at the pause and stop flags. Short enough that
#: Resume and Stop feel immediate; the hold is on the sequence thread, so this
#: costs the event loop nothing.
HOLD_POLL_S = 0.05


@dataclass
class OpenRun:
    """
    Everything one run holds from RunStarted to RunFinished.

    An ordinary run lives for its one pass. An engineering run (`keep_open`)
    lives across its passes - its folder, run log, globals, streams and
    devices all stay open - until close_run().
    """

    recipe: Recipe
    sequence: Sequence
    sequence_name: str
    keep_open: bool
    run_dir: str
    run_log_path: str
    #: One dict for the whole run, every pass of it.
    run_globals: dict[str, Any]
    #: The metadata values already sent, so only changes are sent again.
    reported_metadata: dict[str, str]
    session: StreamSession
    #: The Runtime's emit seam: the outbox, plus the metadata and graph watch.
    emit: Callable[[Any], None]
    #: perf_counter() at the run's start, for the summary's wall clock.
    began: float
    #: The stream session and the devices' run scope, closed newest first at the end.
    resources: ExitStack = field(default_factory=ExitStack)
    pass_number: int = 0
    #: The verdict of the last pass; ERROR until one has ended.
    pass_result: ResultType = ResultType.ERROR
    #: The real steps of the last pass, in execution order.
    pass_results: list[StepResult] = field(default_factory=list)
    #: Each step's result as it stands, by step id: its latest that was not
    #: SKIP - a SKIP only while the step has nothing better. A step keeps the
    #: place it first finished in.
    latest: dict[UUID, StepResult] = field(default_factory=dict)

    def record(self, step_results: list[StepResult], pass_result: ResultType | None) -> None:
        """
        Take real step results into the run; `pass_result` is a pass's
        verdict, None for the run's final teardown.

        A SKIP (not run: stopped, halted, never reached) never replaces a
        result the step already has; anything else replaces it.
        """
        if pass_result is not None:
            self.pass_result = pass_result
            self.pass_results = list(step_results)
        for step_result in step_results:
            step_id = step_result.step.id
            if step_result.result is ResultType.SKIP and step_id in self.latest:
                continue
            self.latest[step_id] = step_result

    def final_results(self) -> list[StepResult]:
        """What RunFinished reports: the one pass's steps, or each step's latest result."""
        if self.keep_open:
            return list(self.latest.values())
        return self.pass_results

    def verdict(self) -> ResultType:
        """
        The run's result: an ordinary run's is its pass's; an engineering
        run's aggregates each step's latest result. A run in which no pass
        ended is ERROR.
        """
        if not self.keep_open or self.pass_number == 0:
            return self.pass_result
        return StepResult.evaluate_multiple_step_results(list(self.latest.values()))


def sequencer_main(
    to_core: QueueWrapper[SequencerToCore],
    from_core: QueueWrapper[CoreToSequencer],
) -> None:
    """
    Entry point called by CORE. Runs on the Sequencer thread
    """
    Sequencer(to_core, from_core).start()


class Sequencer:
    """
    Attributes:
        core: outbox to CORE. Named `core` because @catch_and_report_errors()
              reports failures through it.
        inbox: commands from CORE.
        pending: questions this module has asked the operator and is waiting on.
        stop_requested: set by StopSequence, read by the sequence thread between
              steps. One writer, one reader, one bool - no lock needed.
        pause_requested: set by PauseSequence and cleared by ResumeSequence,
              both on the event loop; read by the sequence thread before each
              main step, which also clears it once the main steps are over.
              A plain bool for the same reason as stop_requested: every write
              is a whole assignment, and a read that is one poll late only
              moves the hold by one step boundary or one HOLD_POLL_S.
        sequence_thread: the thread a sequence is running on, or None if none
              has been started yet.
        stopping: set by StopSequencer while a sequence is still running or
              an engineering run is open. The event loop keeps turning until
              that sequence has finished and the run is closed, then ends and
              says goodbye - see stop().
        open_run: the run in progress, or None. An engineering run stays
              here between its passes; everything that ends it goes through
              do_periodic_tasks(), which starts its close once no pass runs.
        end_run_requested: set by EndRun and by a halted engineering pass;
              the open run is closed once no pass is running.
        forget_requested: set by ForgetRecipe while an engineering run is
              open; the recipe is forgotten once the run is closed.
        recipe: the validated Recipe that came with the last RunSequence, or
              None until one has, and again after ForgetRecipe. A live object,
              not a copy - the two threads share one process. CORE holds the
              loaded recipe; this is only what the current run was given.
        reports_dir: returns the folder each run's folder is made in.
    """

    def __init__(
        self,
        to_core: QueueWrapper[SequencerToCore],
        from_core: QueueWrapper[CoreToSequencer],
    ) -> None:
        self.core = to_core
        self.inbox = from_core
        self.running = True
        self.stop_requested = False
        self.pause_requested = False
        self.stopping = False
        self.open_run: OpenRun | None = None
        self.end_run_requested = False
        self.forget_requested = False
        self.pending = PendingRequests()
        self.heartbeat_manager = HeartbeatManager(self.core, SEQUENCER)
        self.sequence_thread: threading.Thread | None = None
        self.recipe: Recipe | None = None
        self.goodbye_sent = False
        #: Where each run's folder is made - `paths.reports_dir`. Read once per
        #: run. Tests replace it, so a test run does not write into the reports
        #: folder of whoever runs the tests.
        self.reports_dir: Callable[[], str] = reports_dir_from_config

    @catch_and_report_errors()
    def start(self) -> None:
        """
        The thread's entry point, and the module's last-ditch error boundary.

        The decorator sits here rather than on main_loop() because the `while`
        is *inside* main_loop: catching there would end the loop it looks like
        it protects, and then report a clean stop. Almost nothing can get this
        far - poll_core() and do_periodic_tasks() are the loop body and both
        carry their own net - so this is the net for the loop itself dying.
        """
        log.debug("SEQUENCER module starting.")
        log.debug("SEQUENCER module started.")
        try:
            self.main_loop()
        finally:
            # A loop that died instead of ending still owes CORE the goodbye:
            # without it CORE's orderly close waits until the watchdog finds this
            # module silent and closes at once, naming it as the one that died. The ModuleError the
            # decorator sends right behind this says it went badly.
            self.send_goodbye()
        log.debug("SEQUENCER module stopped.")

    def send_goodbye(self) -> None:
        """
        Tell CORE this module has stopped - at most once.

        Two callers: stop(), which is how this normally happens, and start()'s
        finally, for the loop that died rather than ended. CORE needs to hear it
        once; a second copy would only show up in every ordinary run's trace.
        """
        if self.goodbye_sent:
            return
        self.goodbye_sent = True
        self.core.send(SequencerStopped())

    def main_loop(self) -> None:
        log.debug("SEQUENCER entered its main event loop.")
        while self.running:
            self.poll_core()
            self.do_periodic_tasks()
            time.sleep(0.01)
        log.debug("SEQUENCER left its main event loop.")

    @catch_and_report_errors()
    def poll_core(self) -> None:
        for message in self.inbox.receive():
            self.handle_core_message(message)

    @catch_and_report_errors()
    def handle_core_message(self, message: CoreToSequencer) -> None:
        match message:
            case RunSequence(
                recipe=recipe,
                sequence_name=sequence_name,
                excluded_step_ids=excluded_step_ids,
                keep_open=keep_open,
            ):
                # The only place `recipe` is written: a run always uses the
                # recipe its own command carried.
                self.recipe = recipe
                self.run_sequence(sequence_name, excluded_step_ids, keep_open)
            case EndRun():
                self.end_run()
            case ForgetRecipe():
                self.forget_recipe()
            case StopSequence():
                self.stop_sequence()
            case PauseSequence():
                self.pause_sequence()
            case ResumeSequence():
                self.resume_sequence()
            case StopSequencer():
                self.stop()
            case UserPromptResponse() | UserTextResponse() | UserPathResponse():
                self.deliver_response(message)
            case _:
                unhandled(message)

    # --- Execution ------------------------------------------------------------

    def run_sequence(
        self,
        sequence_name: str,
        excluded_step_ids: tuple[UUID, ...] = (),
        keep_open: bool = False,
    ) -> None:
        """
        Start one pass on a thread of its own, so the event loop keeps turning.

        With no run open the pass opens one; with an engineering run open, a
        `keep_open` command for the same recipe and sequence is that run's
        next pass, and anything else is refused. `excluded_step_ids` and
        `keep_open` are the GUI's engineering mode; see execute_sequence().
        """
        if self.sequence_is_running():
            report_problem(
                self,
                f"Cannot start '{sequence_name}': a test is already running. "
                f"Stop the running test first.",
                operation="Sequencer.run_sequence",
            )
            return
        run = self.open_run
        if run is not None:
            if self.end_run_requested or self.forget_requested or self.stopping:
                report_problem(
                    self,
                    f"Cannot start '{sequence_name}': the open engineering run is ending.",
                    operation="Sequencer.run_sequence",
                )
                return
            same_run = (
                keep_open and run.recipe is self.recipe and run.sequence_name == sequence_name
            )
            if not same_run:
                report_problem(
                    self,
                    f"Cannot start '{sequence_name}': an engineering run is open. "
                    f"End the run first.",
                    operation="Sequencer.run_sequence",
                )
                return

        # Cleared here rather than at the end of a pass
        self.stop_requested = False
        self.pause_requested = False

        log.debug("Starting the sequence thread for '%s'.", sequence_name)
        self.sequence_thread = threading.Thread(
            target=self.execute_sequence,
            name="Sequence",
            args=(sequence_name, excluded_step_ids, keep_open),
            daemon=True,
        )
        self.sequence_thread.start()

    def end_run(self) -> None:
        """
        EndRun: close the open engineering run once no pass is running.

        Sets a flag and returns, like stop_sequence(); do_periodic_tasks()
        starts the close - the teardown steps, the devices, RunFinished - on
        the sequence thread as soon as no pass is running.
        """
        run = self.open_run
        if run is None or not run.keep_open:
            log.debug("EndRun with no engineering run open; nothing to do.")
            return
        log.info("The operator asked to end the run.")
        self.end_run_requested = True

    def forget_recipe(self) -> None:
        """
        Drop the last run's recipe and the test modules its steps loaded.

        Refused while a sequence runs: the sequence thread is using both, and
        the module cache has no lock because only that thread touches it.
        The frontend does not offer an unload during a run, so this is a guard,
        not a path anyone is expected to take. With an engineering run open
        and idle, the run is ended first - its teardown runs - and the recipe
        is forgotten once it has (do_periodic_tasks()).
        """
        if self.sequence_is_running():
            report_problem(
                self,
                "Cannot unload the recipe: a test is running. Stop the running test first.",
                operation="Sequencer.forget_recipe",
            )
            return
        if self.open_run is not None:
            log.info("The open engineering run ends before the recipe is unloaded.")
            self.forget_requested = True
            return
        self.forget_now()

    def forget_now(self) -> None:
        """forget_recipe()'s work, once no run is open."""
        self.recipe = None
        dropped = forget_loaded_modules()
        log.debug("Sequencer forgot its recipe and %d loaded test module(s).", dropped)

    def sequence_is_running(self) -> bool:
        """Whether a sequence thread - a pass, or a run's close - exists and has not finished."""
        return self.sequence_thread is not None and self.sequence_thread.is_alive()

    @catch_and_report_errors()
    def execute_sequence(
        self,
        sequence_name: str,
        excluded_step_ids: tuple[UUID, ...] = (),
        keep_open: bool = False,
    ) -> None:
        """
        Run one pass of a named sequence - opening the run first if none is open.

        An ordinary run (`keep_open` False) is one pass, closed straight after:
        RunStarted, the steps and teardown, RunFinished. An engineering run
        stays open after the pass; its next RunSequence is its next pass, and
        it is closed by close_run() on a thread of its own later (EndRun, an
        unload, the application closing, a halt). Everything between the
        run-level events (SequenceStarted, the step events, SequenceFinished)
        comes out of the step layer through the Runtime's messages.

        `excluded_step_ids` are the steps the GUI's engineering mode left out
        of this pass: the step layer passes them over without a trace.
        """
        run = self.open_run
        if run is None:
            run = self.open_new_run(sequence_name, keep_open)
            if run is None:
                return
        try:
            self.run_pass(run, excluded_step_ids)
        finally:
            if not run.keep_open:
                self.close_run(run, teardown=False)

    def open_new_run(self, sequence_name: str, keep_open: bool) -> "OpenRun | None":
        """
        Everything a run holds until its end: its folder and log, its globals,
        its streams and its devices. Sends RunStarted.

        Returns None, with nothing sent, when the run is refused - no recipe,
        no such sequence. Also None when the streams or the devices could not
        be opened; the run has then been closed again already (RunStarted,
        then RunFinished(ERROR)).
        """
        # Unreachable through the protocol - RunSequence carries the recipe, and
        # CORE refuses the command when it has none. Kept as the guard for a
        # direct call, and because `recipe` is Recipe | None until the first run.
        recipe = self.recipe
        if recipe is None:
            report_problem(
                self,
                f"Cannot run '{sequence_name}': no recipe is loaded. Open a recipe first.",
                operation="Sequencer.execute_sequence",
            )
            return None
        sequence = recipe.sequences.get(sequence_name)
        if sequence is None:
            report_problem(
                self,
                f"Recipe '{recipe.name}' has no sequence called '{sequence_name}'. "
                f"It has: {', '.join(recipe.sequences)}.",
                operation="Sequencer.execute_sequence",
            )
            return None

        log.debug(
            "Running sequence '%s' of recipe '%s' on the sequence thread (engineering run: %s).",
            sequence_name,
            recipe.name,
            keep_open,
        )
        began = time.perf_counter()
        # Before RunStarted, so every line of the run - from its first - is in
        # the run log, and the Report can write into the same folder.
        run_dir, run_log_path = self.start_run_folder(recipe.name, sequence_name)
        # The streams of this run. No folder (one that could not be made)
        # means streams are off: registered, but nothing recorded.
        if run_dir:
            session = StreamSession(run_dir)
        else:
            session = StreamSession(None)
        graph_by_step: dict[UUID, str] = {}
        for row in sequence.to_summary().steps:
            if row.graph:
                graph_by_step[row.step_id] = row.graph
        # One dict for the whole run - every pass of it: the Runtimes write
        # into it and the metadata watcher reads it, so they see the same values.
        run_globals = dict(recipe.globals)
        reported_metadata: dict[str, str] = {}
        run = OpenRun(
            recipe=recipe,
            sequence=sequence,
            sequence_name=sequence_name,
            keep_open=keep_open,
            run_dir=run_dir,
            run_log_path=run_log_path,
            run_globals=run_globals,
            reported_metadata=reported_metadata,
            session=session,
            # The Report cannot read globals - it is a thread fed by events -
            # so the emit seam is wrapped to notice when one the recipe named
            # in report_metadata changes, and to send it on. The step layer
            # knows nothing about this: it emits what it always emitted.
            emit=self.make_metadata_watcher(
                run_globals, recipe.report_metadata, reported_metadata, session, graph_by_step
            ),
            began=began,
        )
        self.open_run = run
        self.core.send(
            RunStarted(
                recipe_name=recipe.name,
                recipe_description=recipe.description,
                recipe_version=recipe.version,
                pypts_version=__version__,
                metadata_names=recipe.report_metadata,
                run_dir=run_dir,
                run_log_path=run_log_path,
                keep_open=keep_open,
            )
        )
        # Once RunStarted is out, RunFinished must follow whatever happens -
        # without it every frontend shows the run as going for ever and the
        # Report never finishes the CSV.
        try:
            # Closed newest first at the run's end: the devices, then the streams.
            run.resources.enter_context(session)
            # The run's devices, on the HAL server: opened by test code on
            # first use, all closed when the run ends - after the teardown
            # steps, which may use them too, and before RunFinished, so a run
            # that has ended holds no device open. It waits first for CORE's
            # startup connect.
            run.resources.enter_context(pyhal.run_scope())
        except (Exception, SystemExit) as error:  # noqa: BLE001 - the run must be finished
            report_error(self, error, operation="Sequencer.open_new_run")
            self.close_run(run, teardown=False)
            return None
        return run

    def run_pass(self, run: "OpenRun", excluded_step_ids: tuple[UUID, ...]) -> None:
        """
        One pass of the run's sequence: its steps and its teardown, less what is left out.

        An ordinary run's only pass runs everything. An engineering pass sends
        PassStarted / PassFinished around the steps, and runs only what the
        GUI did not leave out - its ticked teardown rows included; the full
        teardown waits for the run's end. A step that halts an engineering
        run (`continue_on_error: false`) ends the run after the pass.

        The results go into `run` as soon as the steps are over, whatever
        happens after, so RunFinished always carries what ran.
        """
        run.pass_number += 1
        if run.keep_open:
            run.session.begin_pass()
            log.info("Pass %d of the engineering run started.", run.pass_number)
            self.core.send(PassStarted(pass_number=run.pass_number))
        self.log_engineering_run(run.sequence, excluded_step_ids)
        pass_began = time.perf_counter()
        runtime = Runtime(
            globals=run.run_globals,
            emit=run.emit,
            should_stop=lambda: self.stop_requested,
            ask=self.ask_operator,
            base_dir=run.recipe.base_dir,
            hold_if_paused=self.hold_if_paused,
            drop_pending_pause=self.drop_pending_pause,
            excluded_step_ids=frozenset(excluded_step_ids),
        )
        result = ResultType.ERROR
        pass_results: list[StepResult] = []
        try:
            # A metadata global may be set in the recipe's own header rather
            # than by a step, so the first look happens before anything runs.
            self.send_changed_metadata(
                run.run_globals, run.recipe.report_metadata, run.reported_metadata
            )
            step_results: list[StepResult] = []
            try:
                result, step_results = run_sequence_body(runtime, run.sequence)
            except Exception as error:  # noqa: BLE001 - step failures must not crash the sequencer
                report_error(self, error, operation="Sequencer.execute_sequence")
                result = ResultType.ERROR
            # Totals count real steps: a called sequence's row only stands for
            # the steps inside it, which are listed themselves.
            pass_results = real_step_results(step_results)
            if self.stop_requested:
                result = ResultType.STOP
        except (Exception, SystemExit) as error:  # noqa: BLE001 - the run must be finished
            report_error(self, error, operation="Sequencer.execute_sequence")
            result = ResultType.ERROR
        finally:
            run.record(pass_results, result)
            if run.keep_open:
                self.finish_pass(run, runtime, result, pass_results, pass_began)

    def finish_pass(
        self,
        run: "OpenRun",
        runtime: Runtime,
        result: ResultType,
        pass_results: list[StepResult],
        pass_began: float,
    ) -> None:
        """An engineering pass is over: say so, and end the run if a step halted it."""
        log.info(
            "Pass %d finished: %s - %s, %.1f s.",
            run.pass_number,
            result.name,
            describe_counts(count_verdicts(pass_results)),
            time.perf_counter() - pass_began,
        )
        self.core.send(
            PassFinished(
                pass_number=run.pass_number,
                result=result,
                outcomes=tuple(r.to_outcome() for r in pass_results),
            )
        )
        if runtime.halt_reason:
            log.info("The run ends here: a step that must not fail did.")
            self.end_run_requested = True

    @catch_and_report_errors()
    def end_open_run(self) -> None:
        """The thread entry point of an engineering run's close - see close_run()."""
        run = self.open_run
        if run is None:
            return
        self.close_run(run, teardown=True)

    def close_run(self, run: "OpenRun", teardown: bool) -> None:
        """
        End the run: [its teardown,] its devices and streams, its summary, its log, RunFinished.

        `teardown` is an engineering run's: RunEnding, then every teardown step
        of the run's sequence, whatever the passes left out. An ordinary run
        ran its teardown in its pass.

        Once RunStarted is out, RunFinished always follows: the end - run log
        closed, then RunFinished - is in a `finally`, and the run is ERROR
        until the summary has returned.
        """
        result = ResultType.ERROR
        try:
            try:
                if teardown:
                    self.run_final_teardown(run)
            finally:
                # Newest first: the devices, then the streams - before the
                # summary, so the summary is the run's last line.
                run.resources.close()
            verdict = run.verdict()
            self.log_run_summary(
                run.recipe.name,
                run.sequence_name,
                verdict,
                run.final_results(),
                time.perf_counter() - run.began,
            )
            result = verdict
        except (Exception, SystemExit) as error:  # noqa: BLE001 - the run must still be finished
            report_error(self, error, operation="Sequencer.close_run")
        finally:
            self.open_run = None
            # Before RunFinished: the summary above is the run log's last line,
            # and whatever follows the run is the session's again.
            if run.run_log_path:
                end_run_log()
                log.info("The run's log is %s", run.run_log_path)
            self.core.send(
                RunFinished(
                    result=result, outcomes=tuple(r.to_outcome() for r in run.final_results())
                )
            )

    def run_final_teardown(self, run: "OpenRun") -> None:
        """An engineering run's end: RunEnding, then every teardown step, into the run's results."""
        self.core.send(RunEnding())
        log.info("The engineering run is ending: its teardown steps run now.")
        runtime = Runtime(
            globals=run.run_globals,
            emit=run.emit,
            should_stop=lambda: self.stop_requested,
            ask=self.ask_operator,
            base_dir=run.recipe.base_dir,
        )
        try:
            _result, step_results = run_teardown(runtime, run.sequence)
        except Exception as error:  # noqa: BLE001 - step failures must not crash the sequencer
            report_error(self, error, operation="Sequencer.close_run")
            return
        run.record(real_step_results(step_results), None)

    def log_engineering_run(self, sequence: Sequence, excluded_step_ids: tuple[UUID, ...]) -> None:
        """
        Tell the technician how much of the sequence this pass leaves out.

        Nothing when nothing is left out. The count is of the sequence's own
        rows - every step the table shows, called sequences' steps and
        teardown included - so it reads against the table.
        """
        if not excluded_step_ids:
            return
        excluded = set(excluded_step_ids)
        rows = sequence.to_summary().steps
        left_out = 0
        for row in rows:
            if row.step_id in excluded:
                left_out += 1
        log.info("Engineering run: %d of %d steps left out.", left_out, len(rows))

    def start_run_folder(self, recipe_name: str, sequence_name: str) -> tuple[str, str]:
        """
        Make this run's folder and start the run log in it.

        A folder that cannot be made is a WARNING, not the end of the run: the
        run goes on, logged in the session log, and the Report makes a folder
        of its own if it can.

        Returns:
            (run folder, run log path), each "" when it was not made. No run
            log without a Logger process - a unit test, a standalone tool.
        """
        try:
            run_dir = make_run_folder(self.reports_dir(), recipe_name)
        except OSError as error:
            report_problem(
                self,
                f"The results folder could not be created: {error}",
                severity=ErrorSeverity.WARNING,
                operation="Sequencer.start_run_folder",
            )
            return "", ""
        run_log_path = get_log_file_path(run_dir)
        if not start_run_log(run_log_path):
            log.debug("No Logger process, so this run has no log file of its own.")
            return str(run_dir), ""
        # The run log's first line.
        log.info("Run log of recipe '%s', sequence '%s'.", recipe_name, sequence_name)
        return str(run_dir), run_log_path

    def log_run_summary(
        self,
        recipe_name: str,
        sequence_name: str,
        result: ResultType,
        step_results: list[StepResult],
        elapsed_s: float,
    ) -> None:
        """
        The three lines that close the operator's account of the run.

        Three records rather than one multi-line record: each then carries its
        own timestamp, and the GUI's log panel does not have to treat the
        second and third as continuations of a traceback.
        See logging_rules.md section 6.

        Args:
            recipe_name: the recipe the run came from.
            sequence_name: the sequence that was run.
            result: the verdict the whole run aggregated to.
            step_results: every real step that produced one, at every depth, in order.
            elapsed_s: wall clock across the whole run.
        """
        log.info("Run summary: %s.", result.name)
        log.info(
            "Run summary: %s of %d steps in %.1f s.",
            describe_counts(count_verdicts(step_results)),
            len(step_results),
            elapsed_s,
        )
        log.info(
            "Run summary: recipe '%s', sequence '%s'.", recipe_name, sequence_name
        )

    def make_metadata_watcher(
        self,
        run_globals: dict[str, Any],
        metadata_names: tuple[str, ...],
        reported: dict[str, str],
        session: StreamSession,
        graph_by_step: dict[UUID, str],
    ) -> Callable[[Any], None]:
        """
        The Runtime's emit seam, plus a look at the metadata globals and at
        the graphs the steps show.

        Every event is forwarded first and unchanged, so nothing about the
        run's reporting depends on this; the look happens afterwards, which
        is why a run with no metadata names costs one `if` per event. A step
        that shows a graph (`graph_by_step`), ran (not SKIP) and finished without having
        registered a stream of that name is a typo in the recipe: warned once
        per step, when it finishes. A run that records no streams cannot tell.
        """

        def emit(event: Any) -> None:
            self.core.send(event)
            if (
                isinstance(event, StepFinished)
                and event.outcome.result is not ResultType.SKIP
                and event.outcome.step_id in graph_by_step
            ):
                name = graph_by_step[event.outcome.step_id]
                if session.records_streams and not session.has_stream(name):
                    log.warning(
                        "Step '%s' shows graph '%s', but no stream of that name was registered.",
                        event.outcome.step_name,
                        name,
                    )
            if metadata_names:
                self.send_changed_metadata(run_globals, metadata_names, reported)

        return emit

    def send_changed_metadata(
        self,
        run_globals: dict[str, Any],
        metadata_names: tuple[str, ...],
        reported: dict[str, str],
    ) -> None:
        """
        Send RunMetadata for every named global that appeared or changed.

        A name the recipe never sets is simply absent - it is a convention,
        not a requirement, and a run that ignores it is not an error. Values
        are stringified because the Report writes them into a CSV cell.
        """
        changed = []
        for name in metadata_names:
            if name not in run_globals:
                continue
            value = str(run_globals[name])
            if reported.get(name) != value:
                reported[name] = value
                changed.append((name, value))
        if changed:
            log.info(
                "Unit under test: %s.", ", ".join(f"{name} = {value}" for name, value in changed)
            )
            self.core.send(RunMetadata(values=tuple(changed)))

    def stop_sequence(self) -> None:
        """
        Abort the running sequence, keeping the module alive.

        Sets the flag and returns; it does not wait. The sequence thread checks
        `stop_requested` between steps, so the abort takes effect at the next
        step boundary rather than in the middle of one 
        """
        log.info("The operator asked to stop the run.")
        log.debug("The stop flag is set; the run ends at the next step boundary.")
        self.stop_requested = True

    def pause_sequence(self) -> None:
        """
        Ask the running sequence to hold before its next main step.

        Sets the flag and returns, like stop_sequence(). The step that is
        running finishes first; the hold itself, and the RunPaused that
        confirms it, happen on the sequence thread in hold_if_paused().
        """
        if not self.sequence_is_running():
            log.debug("Pause requested with no sequence running; nothing to do.")
            return
        log.info("The operator asked to pause the run.")
        log.debug("The pause flag is set; the run holds before its next main step.")
        self.pause_requested = True

    def resume_sequence(self) -> None:
        """
        End a hold, or cancel a pause whose hold has not begun yet.

        Only clears the flag. If the run is held, hold_if_paused() sees it on
        its next poll and sends RunResumed; if it is not held yet, nothing is
        sent at all.
        """
        if not self.sequence_is_running():
            log.debug("Resume requested with no sequence running; nothing to do.")
            return
        log.info("The operator asked to resume the run.")
        log.debug("The pause flag is cleared (it was %s).", self.pause_requested)
        self.pause_requested = False

    def hold_if_paused(self, step_name: str, position: int, total: int) -> None:
        """
        Handed to every Runtime as its `hold_if_paused` seam.

        Returns at once unless a pause is pending. Otherwise it holds the run
        here, before main step `position` of `total`, until ResumeSequence or
        StopSequence ends the hold. The hold is a poll on the sequence thread:
        the event loop keeps turning meanwhile, which is what keeps the
        heartbeats going and lets the Resume or the Stop be read at all.

        MUST be called from the sequence thread, for the same reason as
        ask_operator().
        """
        if not self.pause_is_in_force():
            return

        self.core.send(RunPaused(step_name=step_name, position=position, total=total))
        log.info("The run is paused before step %d/%d '%s'.", position, total, step_name)
        while self.pause_is_in_force():
            time.sleep(HOLD_POLL_S)

        self.core.send(RunResumed())
        if self.stop_requested:
            # The operator's stop has already been logged at INFO.
            log.debug("The hold before step '%s' ended because the run was stopped.", step_name)
        else:
            log.info("The run was resumed.")

    def drop_pending_pause(self) -> None:
        """
        Handed to every Runtime as its `drop_pending_pause` seam.

        Called once the main steps are over, before teardown. A pause that
        was asked for but never got a step to hold before lapses here, and
        the operator is told so - teardown is never held.
        """
        if self.pause_is_in_force():
            log.info("The run was not paused: no steps were left.")
        self.pause_requested = False

    def pause_is_in_force(self) -> bool:
        """
        Whether a pause is pending and no stop has overridden it.

        A method rather than the expression written out: the other thread
        changes both flags, and reading them through a call keeps mypy from
        narrowing an attribute across the hold's poll loop.
        """
        return self.pause_requested and not self.stop_requested

    def ask_operator(self, request: Any) -> Any:
        """
        Put one question to the operator and block until it is answered.

        Handed to every Runtime as its `ask` seam, so this is the only place
        that knows the ordering - register before sending, or an answer that
        beats the registration is dropped. A step just calls runtime.ask().

        MUST be called from the sequence thread. The answer is delivered by
        deliver_response() on the *event loop* thread; a caller on the event
        loop would block the very loop that has to wake it.

        Returns None when nobody answered - the timeout ran out, the operator
        declined, or the run was stopped. The three are deliberately not told
        apart here: what to do about it belongs to the step that asked.
        """
        request_id = request.request_id
        self.pending.start(request_id)
        self.core.send(request)
        return self.pending.wait(request_id, should_abort=lambda: self.stop_requested)

    def deliver_response(
        self, message: UserPromptResponse | UserTextResponse | UserPathResponse
    ) -> None:
        """
        Hand an operator's answer to the step waiting for it.
        """
        match message:
            case UserPromptResponse():
                value = message.choice
            case UserTextResponse():
                value = message.text
            case UserPathResponse():
                value = message.path
            case _:
                unhandled(message)  # unreachable; keeps mypy's exhaustiveness check live

        if not self.pending.return_caller(message.request_id, value):
            # Late, or answered twice. Nothing is broken and nothing is lost -
            # the step that asked has already moved on - so this is the
            # developer's business, not the operator's.
            log.debug("No step was waiting for the answer to request %s.", message.request_id)

    # --- Housekeeping ---------------------------------------------------------

    @catch_and_report_errors()
    def do_periodic_tasks(self) -> None:
        """
        The heartbeat, and whatever waits for the sequence thread to be free.

        Once no pass is running: an open engineering run that is to end (EndRun,
        a halt, an unload, the application closing) has its close started on
        the sequence thread; with no run open, a pending unload and a pending
        stop are carried out.
        """
        self.heartbeat_manager.tick()
        if self.sequence_is_running():
            return
        if self.open_run is not None:
            if self.end_run_requested or self.forget_requested or self.stopping:
                self.start_closing_run()
            return
        self.end_run_requested = False
        if self.forget_requested:
            self.forget_requested = False
            self.forget_now()
        if self.stopping:
            log.debug("The running test has finished; the Sequencer can stop.")
            self.finish_stopping()

    def start_closing_run(self) -> None:
        """Close the open engineering run on the sequence thread - see close_run()."""
        self.end_run_requested = False
        self.pause_requested = False
        # A Stop pressed in the last pass is over; the teardown's questions to
        # the operator are waited for again. Not when the application is
        # closing: then nobody is there to answer them.
        if not self.stopping:
            self.stop_requested = False
        log.debug("Starting the sequence thread to close the engineering run.")
        self.sequence_thread = threading.Thread(
            target=self.end_open_run, name="Sequence", daemon=True
        )
        self.sequence_thread.start()

    def stop(self) -> None:
        """
        Shut the module down - once a running sequence has finished.

        With no sequence running and no run open the module stops at once.
        Otherwise the stop flag is set, exactly as the Stop button sets it: the
        step in progress finishes, the teardown steps run, the devices close
        and RunFinished goes out, however long that takes - there is no
        deadline. An open engineering run is ended the same way, its teardown
        included, once its pass (if any) has. A question to the operator is
        not waited for once the stop flag is set (ask_operator()). Meanwhile
        the event loop keeps turning, so the heartbeat goes on, and
        do_periodic_tasks() notices when the sequence thread has ended and the
        run is closed, and says goodbye.
        """
        log.debug("SEQUENCER module stopping.")
        if not self.sequence_is_running() and self.open_run is None:
            self.finish_stopping()
            return
        log.info("Waiting for the running test to stop.")
        log.debug("The stop flag is set; the Sequencer stops once the run is closed.")
        self.stop_requested = True
        self.stopping = True

    def finish_stopping(self) -> None:
        """End the event loop and tell CORE this module has stopped."""
        self.stopping = False
        self.running = False
        self.send_goodbye()
