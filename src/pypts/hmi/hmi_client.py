# SPDX-FileCopyrightText: 2025 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
The half of a frontend that is protocol rather than presentation.

The GUI and the CLI implement one and the same contract with CORE, so the
handler for that contract lives here once and the drawing lives in the
subclasses. When each frontend had its own copy they drifted: the GUI answered
StopHmi with a proper handshake while the CLI just set a flag and never replied,
so in CLI mode CORE could never establish that every module had stopped and only
ever exited because the launcher killed it.

Subclasses override the show_* hooks they can actually render. Every hook has a
default that logs, so adding a message to the CoreToHmi union cannot break a
frontend that has not caught up with it yet.
"""

import time
from uuid import UUID

from pypts.logger.log import log
from pypts.messages import QueueWrapper, unhandled
from pypts.messages.common_messages import Heartbeat, ModuleError, ResultType, StepOutcome
from pypts.messages.core_hmi_communication import (
    ConfigParameterResult,
    CoreToHmi,
    DefaultConfigRestored,
    HmiStopped,
    HmiToCore,
    LoadRecipe,
    ModuleErrorReported,
    RecipeUnloaded,
    ReportReady,
    RestoreDefaultConfig,
    SetConfigParameter,
    ShutdownRequested,
    StartSequence,
    StatusChanged,
    StopHmi,
    UnloadRecipe,
)
from pypts.messages.run_events import (
    EndRun,
    PassFinished,
    PassStarted,
    PauseSequence,
    RecipeLoaded,
    ResumeSequence,
    RunEnding,
    RunFinished,
    RunMetadata,
    RunPaused,
    RunResumed,
    RunStarted,
    SequenceFinished,
    SequenceStarted,
    StepFinished,
    StepStarted,
    StopSequence,
    UserPathRequest,
    UserPathResponse,
    UserPromptRequest,
    UserPromptResponse,
    UserTextRequest,
    UserTextResponse,
)
from pypts.utilities.error_handling import catch_and_report_errors
from pypts.utilities.heartbeat_manager import HMI, HeartbeatManager, HeartbeatWatch


class HmiClient:
    """
    Attributes:
        core: outbox to CORE. Named `core` because @catch_and_report_errors()
              reports failures through it.
        inbox: events and commands from CORE.
        running: False once CORE has told this frontend to stop.
    """

    def __init__(
        self, to_core: QueueWrapper[HmiToCore], from_core: QueueWrapper[CoreToHmi]
    ) -> None:
        self.core = to_core
        self.inbox = from_core
        self.running = True
        self.heartbeat_manager = HeartbeatManager(self.core, HMI)

        #: The other half of the same protocol: CORE beats back at this frontend
        #: and this watches for it. Only the HMI does - the Sequencer and the
        #: Report are threads of CORE's process and cannot outlive it, so this
        #: is the one link where the far end can go away while this end runs on.
        self.core_watch = HeartbeatWatch()

    # --- Event loop -----------------------------------------------------------

    @catch_and_report_errors()
    def poll_core(self) -> None:
        for message in self.inbox.receive():
            self.handle_core_message(message)

    @catch_and_report_errors()
    def do_periodic_tasks(self) -> None:
        self.heartbeat_manager.tick()
        self.check_core_is_alive()

    def check_core_is_alive(self) -> None:
        """
        Close this frontend if CORE has stopped answering.

        The orphan case, and the only reason the reverse heartbeat exists. If
        CORE is killed outright - SIGKILL, a closed terminal, a launcher that
        went with it - or if its event loop wedges while the process stays up,
        nothing else would ever tell this frontend to leave. It would sit there
        showing a run that has already stopped, with a window the operator can
        still click.

        Two thresholds, doing two different jobs. The first is a warning and
        costs nothing if it is wrong; the second ends the session, so it waits
        three times as long - see HEARTBEAT_FATAL_S.

        Silent while stopping. A normal shutdown ends with CORE leaving its
        event loop, so its heartbeats stop by design - and the GUI's QTimer goes
        on firing after `running` is False, which without this guard would
        report the engine as lost every time the application closed cleanly.
        """
        if not self.running:
            return

        if self.core_watch.is_lost():
            # Neutral about which frontend this is: the CLI has no window, and
            # this line is written for the technician - logging_rules.md 4.
            log.error("The engine has stopped responding, so pypts is closing.")
            log.debug(
                "No CORE heartbeat for %.1f s; the limit is %.1f s.",
                self.core_watch.silent_for(),
                self.core_watch.fatal_s,
            )
            self.stop()
            return

        if self.core_watch.is_silent() and not self.core_watch.reported:
            self.core_watch.reported = True
            log.warning("The engine has stopped responding.")
            log.debug(
                "No CORE heartbeat for %.1f s; the timeout is %.1f s.",
                self.core_watch.silent_for(),
                self.core_watch.timeout_s,
            )

    @catch_and_report_errors()
    def handle_core_message(self, message: CoreToHmi) -> None:
        """The routing table both frontends share. Ends in unhandled() on purpose."""
        match message:
            case StopHmi():
                self.stop()
            case StatusChanged(text=text):
                self.show_status(text)
            case ModuleErrorReported(error=error):
                self.show_error(error)
            case ReportReady():
                self.show_report_ready(message)
            case ConfigParameterResult():
                self.show_config_parameter_result(message)
            case DefaultConfigRestored():
                self.show_default_config_restored(message)
            # The progress events below are live: CORE and the engine send all
            # of them on every run, and so are all three questions -
            # UserInteraction asks the first, UserWrite the second, UserLoading
            # the third.
            case RecipeLoaded():
                self.show_recipe_loaded(message)
            case RecipeUnloaded():
                self.show_recipe_unloaded()
            case RunStarted():
                self.show_run_started(message)
                if message.run_log_path:
                    self.follow_run_log(message.run_log_path)
            case RunFinished(result=result, outcomes=outcomes):
                self.show_run_finished(result, outcomes)
                self.run_log_finished()
            # An engineering run's passes, and its end. Only the GUI asks for
            # one, but every frontend is on the link, so every frontend has a hook.
            case PassStarted():
                self.show_pass_started(message)
            case PassFinished():
                self.show_pass_finished(message)
            case RunEnding():
                self.show_run_ending()
            case RunMetadata(values=values):
                self.show_run_metadata(values)
            # The operator's hold, confirmed. Only the GUI asks for one, but
            # every frontend is on the link, so every frontend has a hook.
            case RunPaused():
                self.show_run_paused(message)
            case RunResumed():
                self.show_run_resumed()
            case SequenceStarted(sequence_name=name):
                self.show_sequence_started(name)
            case SequenceFinished(sequence_name=name, result=result):
                self.show_sequence_finished(name, result)
            case StepStarted():
                self.show_step_started(message)
            case StepFinished(outcome=outcome):
                self.show_step_finished(outcome)
            case UserPromptRequest():
                self.ask_user(message)
            case UserTextRequest():
                self.ask_user_text(message)
            case UserPathRequest():
                self.ask_user_path(message)
            case Heartbeat():
                self.core_watch.note()
            case _:
                unhandled(message)

    # --- Commands this frontend can send --------------------------------------

    def load_recipe(self, recipe_path: str) -> None:
        self.core.send(LoadRecipe(recipe_path))

    def unload_recipe(self) -> None:
        """
        Ask CORE to forget the loaded recipe. The confirmation is RecipeUnloaded,
        at show_recipe_unloaded(). Not during a run - the frontend must not offer
        it then. GUI only.
        """
        self.core.send(UnloadRecipe())

    def start_sequence(
        self,
        sequence_name: str,
        excluded_step_ids: tuple[UUID, ...] = (),
        keep_open: bool = False,
    ) -> None:
        """
        Ask CORE to run one sequence of the loaded recipe.

        The two optional arguments are the GUI's engineering mode: steps not
        to run (they record nothing), and True for an engineering run - the
        first such call opens it, every later one is another pass of it, and
        it stays open until end_run(). Every other caller leaves the defaults.
        """
        self.core.send(StartSequence(sequence_name, excluded_step_ids, keep_open))

    def end_run(self) -> None:
        """
        Ask CORE to close the open engineering run: its teardown, its devices,
        its final report. The confirmation is RunEnding, at show_run_ending(),
        then RunFinished. GUI only.
        """
        self.core.send(EndRun())

    def stop_sequence(self) -> None:
        """
        Ask CORE to abort the running sequence; the application stays up.

        The abort lands at the next step boundary, and the confirmation a
        frontend gets is the run's own RunFinished with result STOP - there is
        no separate acknowledgement to wait for.
        """
        self.core.send(StopSequence())

    def pause_sequence(self) -> None:
        """
        Ask CORE to hold the running sequence before its next main step.

        The step that is running finishes first, so the confirmation - RunPaused,
        at show_run_paused() - can be a long time coming. If no main step is left
        the request lapses: teardown always runs straight through, no RunPaused
        arrives, and the run simply ends with RunFinished. GUI only - the CLI and
        the API do not offer it.
        """
        self.core.send(PauseSequence())

    def resume_sequence(self) -> None:
        """
        Ask CORE to end a hold, or to cancel a pause whose hold has not begun.

        The confirmation is RunResumed, at show_run_resumed() - sent only if a
        hold had actually begun, so cancelling a pending pause is answered by
        nothing at all. StopSequence also ends a hold, with the same RunResumed
        before the run's RunFinished. GUI only, like pause_sequence().
        """
        self.core.send(ResumeSequence())

    def set_config_parameter(self, key: str, value: str) -> None:
        """
        Ask CORE to change one value in config.ini.

        CORE is the single runtime writer, so a frontend asks rather than writes.
        The answer arrives as ConfigParameterResult, at
        show_config_parameter_result(). The next read of the file sees it; a value
        read once at startup applies from the next start.
        """
        self.core.send(SetConfigParameter(key=key, value=value))

    def restore_default_config(self) -> None:
        """
        Ask CORE to rewrite config.ini with the template defaults.

        CORE is the single runtime writer, so a frontend asks rather than deletes
        or writes the file. The answer arrives as DefaultConfigRestored, at
        show_default_config_restored(). The defaults apply from the next start.
        """
        self.core.send(RestoreDefaultConfig())

    def request_shutdown(self, immediate: bool = False) -> None:
        """
        Ask CORE to shut the whole application down.

        This is the only way a frontend leaves. In the orderly close (the
        default) CORE stops the Sequencer and the Report, sends StopHmi last,
        and this frontend answers HmiStopped from stop() - so CORE learns that
        all three modules are down and can exit on its own. `immediate` asks
        for the crash close instead: every module stopped at once, nothing
        waited for (the CLI's Ctrl+C).
        """
        log.debug(
            "The frontend is asking CORE to shut the application down (at once: %s).", immediate
        )
        self.core.send(ShutdownRequested(immediate=immediate))

    def answer_user_prompt(self, request: UserPromptRequest, choice: str | None) -> None:
        """Answer a UserPromptRequest. `choice` is None if the operator cancelled."""
        self.core.send(UserPromptResponse(request_id=request.request_id, choice=choice))

    def answer_user_text(self, request: UserTextRequest, text: str | None) -> None:
        """Answer a UserTextRequest. `text` is None if the operator declined."""
        self.core.send(UserTextResponse(request_id=request.request_id, text=text))

    def answer_user_path(self, request: UserPathRequest, path: str | None) -> None:
        """Answer a UserPathRequest. `path` is None if the operator declined."""
        self.core.send(UserPathResponse(request_id=request.request_id, path=path))

    # --- Shutdown -------------------------------------------------------------

    @catch_and_report_errors()
    def stop(self) -> None:
        """
        Stop this frontend and tell CORE it has stopped.

        Two callers, and neither is a subclass: `StopHmi`, which is the normal
        way this happens, and `check_core_is_alive()` when CORE has gone quiet
        for good. A frontend that wants to leave of its own accord still calls
        request_shutdown() and lets CORE bring everything down in order.

        `HmiStopped` is sent in both cases even though the orphan case has
        nobody to receive it. Putting a message on a queue whose far end is dead
        costs nothing, and the alternative - this method knowing which of its
        two callers it has - buys nothing back.
        """
        log.debug("The frontend is stopping.")
        self.running = False
        try:
            self.on_stop()
        finally:
            # From a `finally` for the same reason as `Report.stop()`: this
            # method swallows, `on_stop()` is the frontend's own teardown (the
            # GUI closes a window in it), and a CORE that never hears the
            # goodbye never leaves its loop.
            self.core.send(HmiStopped())

    def wait_until_stopped(self) -> None:
        """
        Block until CORE's StopHmi has been handled.

        Only useful to a frontend whose main thread would otherwise return
        straight after request_shutdown(). There is no deadline: an orderly
        close lets a running test finish, however long it takes. A CORE that
        has died stops beating, and check_core_is_alive(), on the frontend's
        polling thread, then stops this frontend - that is the one fallback.
        """
        while self.running:
            time.sleep(0.05)

    # --- Presentation hooks ---------------------------------------------------
    #
    # Defaults log and nothing else. Override the ones a frontend can draw.
    #
    # Every one of these is the *receiving* end of an event CORE, the Sequencer
    # or the Report has already written to the run log in the operator's words.
    # Logging them again at INFO would say the same thing three times in three
    # registers, so they trace at DEBUG instead - logging_rules.md section 5. The
    # operator loses nothing: the GUI panel is fed from the log file, not from
    # this process's own records.

    def show_status(self, text: str) -> None:
        log.debug("Status line: %s", text)

    def show_error(self, error: ModuleError) -> None:
        log.debug("Error received from %s: %s", error.source, error.message)

    def show_recipe_loaded(self, event: RecipeLoaded) -> None:
        """Passed whole: the summary is what fills a table or a sequence chooser."""
        log.debug(
            "RecipeLoaded received: '%s' v%s with %d sequences.",
            event.recipe_name,
            event.recipe_version,
            len(event.sequences),
        )

    def show_recipe_unloaded(self) -> None:
        """CORE holds no recipe any more."""
        log.debug("RecipeUnloaded received.")

    def show_run_started(self, event: RunStarted) -> None:
        """The run has begun. Passed whole: a frontend that sums the run up needs
        its version, its folder and whether it is an engineering run."""
        log.debug("RunStarted received for recipe '%s'.", event.recipe_name)

    def show_pass_started(self, event: PassStarted) -> None:
        """A pass of the open engineering run has begun."""
        log.debug("PassStarted received: pass %d.", event.pass_number)

    def show_pass_finished(self, event: PassFinished) -> None:
        """A pass of the open engineering run has ended; the run stays open."""
        log.debug(
            "PassFinished received: pass %d, %s over %d steps.",
            event.pass_number,
            event.result.name,
            len(event.outcomes),
        )

    def show_run_ending(self) -> None:
        """The open engineering run is closing: its teardown runs, then RunFinished."""
        log.debug("RunEnding received.")

    def show_run_finished(self, result: ResultType, outcomes: tuple[StepOutcome, ...]) -> None:
        log.debug("RunFinished received: %s over %d steps.", result.name, len(outcomes))

    def follow_run_log(self, run_log_path: str) -> None:
        """
        The run is logged in its own file, in its run folder, until it ends.

        The Logger has already been told; a frontend that shows the log follows
        this file now and the session log again after run_log_finished().
        """
        log.debug("The run is logged in %s.", run_log_path)

    def run_log_finished(self) -> None:
        """The run is over; what is logged from now on is in the session log again."""

    def show_run_paused(self, event: RunPaused) -> None:
        """The hold has begun. Passed whole: a frontend that says where the run
        is held needs the step name and both counts."""
        log.debug(
            "RunPaused received: held before step %d/%d '%s'.",
            event.position,
            event.total,
            event.step_name,
        )

    def show_run_resumed(self) -> None:
        """The hold has ended, by Resume or by Stop; the run is moving again."""
        log.debug("RunResumed received.")

    def show_sequence_started(self, sequence_name: str) -> None:
        log.debug("SequenceStarted received for '%s'.", sequence_name)

    def show_sequence_finished(self, sequence_name: str, result: ResultType) -> None:
        log.debug("SequenceFinished received for '%s': %s.", sequence_name, result.name)

    def show_step_started(self, event: StepStarted) -> None:
        log.debug("StepStarted received for '%s'.", event.step_name)

    def show_step_finished(self, outcome: StepOutcome) -> None:
        log.debug("StepFinished received for '%s': %s.", outcome.step_name, outcome.result.name)

    def show_report_ready(self, event: ReportReady) -> None:
        """The run's report is on disk. Passed whole: a frontend that offers
        "open the folder" needs `report_dir`, one that names the file needs
        `report_path`."""
        log.debug("ReportReady received: %s", event.report_path)

    def show_config_parameter_result(self, result: ConfigParameterResult) -> None:
        """CORE's answer to set_config_parameter(). Passed whole: a frontend
        waiting on several answers needs the key to tell them apart. CORE has
        already logged a refusal in the operator's words."""
        log.debug(
            "ConfigParameterResult received for '%s': accepted=%s.", result.key, result.accepted
        )

    def show_default_config_restored(self, result: DefaultConfigRestored) -> None:
        """CORE's answer to restore_default_config(). CORE has already logged
        the outcome in the operator's words."""
        log.debug("DefaultConfigRestored received: accepted=%s.", result.accepted)

    def show_run_metadata(self, values: tuple[tuple[str, str], ...]) -> None:
        """What the run has learned about the unit on the bench - the globals
        the recipe named in `report_metadata`, as they are set."""
        log.debug(
            "RunMetadata received: %s.",
            ", ".join(f"{name} = {value}" for name, value in values),
        )

    def ask_user(self, request: UserPromptRequest) -> None:
        """
        Put the question to the operator and answer with answer_user_prompt().

        The default declines, because a frontend that cannot ask must still
        answer: the step on the other side is blocked until it hears something.
        """
        log.warning(
            "This interface cannot ask the operator anything, so the question "
            "'%s' was declined.",
            request.message,
        )
        self.answer_user_prompt(request, None)

    def ask_user_text(self, request: UserTextRequest) -> None:
        """As ask_user(), and declines for the same reason."""
        log.warning(
            "This interface cannot ask the operator to type anything, so the "
            "request '%s' was declined.",
            request.message,
        )
        self.answer_user_text(request, None)

    def ask_user_path(self, request: UserPathRequest) -> None:
        """As ask_user(), and declines for the same reason. `request.select`
        says whether a file or a folder is wanted; answer with
        answer_user_path()."""
        log.warning(
            "This interface cannot ask the operator to choose a %s, so the "
            "request '%s' was declined.",
            request.select,
            request.message,
        )
        self.answer_user_path(request, None)

    def on_stop(self) -> None:
        """Frontend teardown - close the window, print a farewell. Optional."""
