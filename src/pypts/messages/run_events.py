# SPDX-FileCopyrightText: 2025 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
What the engine reports while a recipe runs, and the three questions it asks back.

Emitted by the Sequencer, forwarded unchanged by CORE to the HMI, so each one
belongs to two unions and is defined once here. A message says what happened,
never how to draw it.

`NOT SENT YET` means one thing throughout `messages/`: **declared, routed and
matched; nothing constructs the message.** Grep for it to find the
whole set. The receivers were built first on purpose - the Sequencer, CORE, the
CLI and the GUI all had to agree on the contract before the engine existed, and
`mypy` plus `test_messages.py` keep every branch honest in the meantime. The
seven progress events below carried the marker until the first slice of the
engine port landed, `UserPromptRequest` until the UserInteraction step type
landed and `UserTextRequest` until the UserWrite one did. `UserPathRequest`
arrived together with its sender, the UserLoading step type. Nothing in this
module carries the marker any more.
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pypts.messages.common_messages import ResultType, StepOutcome

# --- Payloads: carried inside a message, never sent alone ---------------------
#
# Neither reaches a union or a handler; both exist only to give RecipeLoaded
# its shape. See common_messages.py for the distinction, and
# `test_messages.py: test_no_payload_is_on_a_union` for what enforces it.


@dataclass
class StepSummary:
    """
    Payload of SequenceSummary.steps. Never sent alone.

    One step, as a frontend needs to draw its table row before the run.

    `step_id` is the same UUID the step's StepStarted/StepFinished will carry,
    which is what lets a frontend find the row again. A summary, not the Step:
    the live object must never cross the HMI boundary.

    Rows are in run order, depth-first: a called sequence's row is followed by
    its own rows.
    """

    step_id: UUID
    step_name: str
    description: str
    #: How deep the row sits in the call tree: 0 for a step of the sequence
    #: itself, 1 for a step of a sequence it calls, and so on.
    depth: int = 0
    #: True for a row that stands for a called sequence (a Sequence step); its
    #: steps follow it, one level deeper.
    is_group: bool = False
    #: The picture to show while the step runs: absolute, and None when the
    #: recipe names none. It may not exist - the parser has already warned, and
    #: a frontend shows its "no image" placeholder.
    image_path: str | None = None
    #: The name of the live data stream to draw while the step runs, as the
    #: recipe wrote it, or None.
    graph: str | None = None


@dataclass
class SequenceSummary:
    """
    Payload of RecipeLoaded.sequences. Never sent alone.

    One sequence's rows, in the order they will run.

    Includes the teardown steps at the end: they run through the same
    lifecycle and emit the same events, so they need rows too.
    """

    sequence_name: str
    steps: tuple[StepSummary, ...]
    #: The picture to show while the sequence runs, for every step that has
    #: none of its own. Absolute or None, like StepSummary.image_path.
    image_path: str | None = None


# --- Progress: messages, on a link union and sent on their own ----------------
#
# All are live. CORE relays them unchanged
# (`core.py: handle_sequencer_message()`) and both frontends render them
# through the presentation hooks in `hmi/hmi_client.py`. The senders:
# the Sequencer for the run- and pass-level events, the step layer
# (through `Runtime.emit`) for the sequence and step events, and
# `Core.load_recipe()` for `RecipeLoaded`.


# Sender: Core.load_recipe(). Receiver: hmi_client.py show_recipe_loaded()
@dataclass
class RecipeLoaded:
    """
    A recipe file was parsed and validated. Emitted by CORE, not the Sequencer.

    Carries the whole pickle-safe summary of the recipe - every sequence and
    every step row - because the HMI is another process and this message is
    all it will ever know about the file: it is what fills the sequence
    chooser and pre-fills the step table before a run. `main_sequence` is the
    default a frontend offers; any sequence may be requested.
    """

    recipe_name: str
    recipe_version: str
    main_sequence: str
    sequences: tuple[SequenceSummary, ...]


# Sender: Sequencer.open_run(). Receiver: hmi_client.py show_run_started()
@dataclass
class RunStarted:
    """
    Execution of a recipe has begun.

    Carries everything about the run that is knowable before the first step,
    because the Report opens report.csv on this message and every one of
    these becomes a column. `metadata_names` is the recipe's
    `report_metadata` header - the *names* are known now even though the
    values arrive later, as RunMetadata, which is what lets the header row
    be written once and stay correct.

    `run_dir` is the run's folder, made by the Sequencer; the Report writes
    into it. `run_log_path` is the run log inside it, which the GUI's log
    panel follows. Either is "" when it could not be made - no folder, or no
    Logger process to write a run log.

    `keep_open` True is an engineering run (the GUI's engineering mode): it
    stays open after each pass - PassStarted / PassFinished - until EndRun,
    and RunFinished comes only then, after the run's teardown. False is an
    ordinary run: one pass, no pass events, RunFinished as soon as it is over.
    """

    recipe_name: str
    recipe_description: str
    recipe_version: str = ""
    pypts_version: str = ""
    metadata_names: tuple[str, ...] = ()
    run_dir: str = ""
    run_log_path: str = ""
    keep_open: bool = False


# Sender: Sequencer.close_run(). Receiver: hmi_client.py show_run_finished()
@dataclass
class RunFinished:
    """
    The run is over, for any reason. `outcomes` is flat, one per step.

    For an ordinary run, in execution order. For an engineering run, one per
    step that produced a result in any pass: its latest result that was not
    SKIP (a SKIP only where the step has nothing else), in the order the steps
    first finished - and `result` is the verdict of exactly those.
    """

    result: ResultType
    outcomes: tuple[StepOutcome, ...] = ()


# Sender: Sequencer.run_pass(), engineering runs only.
# Receivers: report.py (stamps the rows) and hmi_client.py show_pass_started()
@dataclass
class PassStarted:
    """
    One pass of an engineering run has begun: a Start or a Space, numbered from 1.

    The first follows RunStarted at once. An ordinary run sends none.
    """

    pass_number: int


# Sender: Sequencer.run_pass(), engineering runs only.
# Receiver: hmi_client.py show_pass_finished(); CORE asks the Report for a preview.
@dataclass
class PassFinished:
    """
    One pass of an engineering run has ended; the run stays open.

    `result` and `outcomes` are this pass's own: the steps it ran, flat, in
    execution order. The run's verdict comes with RunFinished.
    """

    pass_number: int
    result: ResultType
    outcomes: tuple[StepOutcome, ...] = ()


# Sender: Sequencer.close_run(), engineering runs only.
# Receivers: report.py (stamps the rows) and hmi_client.py show_run_ending()
@dataclass
class RunEnding:
    """
    An engineering run is closing: its teardown runs now, then RunFinished.

    Sent once, after the last PassFinished - whatever ended the run: EndRun,
    an unload, the application closing, or a step that halted the run.
    """


# Sender: Sequencer, at the hold point. Receiver: hmi_client.py show_run_paused()
@dataclass
class RunPaused:
    """
    The run is now held, before the step it names.

    Sent when the hold actually begins - after the step that was running when
    the operator pressed Pause has finished - not when PauseSequence arrives.
    That gap can be long, which is why a frontend waits for this before it
    says "paused". `position` and `total` count the main steps, 1-based.
    Never sent for teardown: teardown always runs straight through.
    """

    step_name: str
    position: int
    total: int


# Sender: Sequencer, when a hold ends. Receiver: hmi_client.py show_run_resumed()
@dataclass
class RunResumed:
    """
    A hold has ended and the run carries on.

    Sent only after a RunPaused, and whether the hold was ended by
    ResumeSequence or by StopSequence - either way the run is moving again,
    and a stopped run then finishes with RunFinished(STOP) as usual.
    """


# Sender: Sequencer, from the emit seam it wraps. Receivers: report.py
# record_metadata() and hmi_client.py show_run_metadata()
@dataclass
class RunMetadata:
    """
    The current value of one or more of the run's metadata globals.

    The Report cannot see the Runtime - it is a thread of the Core process
    fed by events, while the globals live on the sequence thread - so the
    Sequencer sends them. Emitted whenever a global the recipe named in
    `report_metadata` appears or changes, so a run that sets its serial
    number in step 1 has it from step 1 on.

    Pairs rather than a dict, so the message stays a plain value that
    compares and pickles like every other one.
    """

    values: tuple[tuple[str, str], ...] = ()


# Sender: step.run_sequence(). Receiver: hmi_client.py show_sequence_started()
@dataclass
class SequenceStarted:
    """One named sequence within the recipe has begun."""

    sequence_name: str


# Sender: step.run_sequence(). Receiver: hmi_client.py show_sequence_finished()
@dataclass
class SequenceFinished:
    """One named sequence finished, with its aggregated result."""

    sequence_name: str
    result: ResultType


# Sender: Step.run(). Receiver: hmi_client.py show_step_started()
@dataclass
class StepStarted:
    """One step is about to run. `step_id` is how a frontend finds the row."""

    step_id: UUID
    step_name: str


# Sender: Step.run(). Receiver: hmi_client.py show_step_finished()
@dataclass
class StepFinished:
    """One step finished. Carries the whole outcome so a frontend needs no lookup."""

    outcome: StepOutcome


# Sender: Step.run(). Receiver: report.py record_step()
@dataclass
class StepExecuted:
    """
    One step finished, with everything the Report writes about it.

    The rich sibling of StepFinished, and **engine-internal**: it rides
    Sequencer->CORE and CORE->Report only, two links that never leave the Core
    process, so `inputs` and `outputs` may hold whatever the step touched. It
    must never join the HMI unions - the flat StepOutcome is the projection
    that crosses the process boundary.

    `started_at` is epoch seconds (time.time()); `duration_s` is measured with
    a monotonic clock around the whole lifecycle - resolve inputs, _step(),
    judge outputs. `group_path` names the sequence the step ran in, and every
    sequence around it.
    """

    outcome: StepOutcome
    step_type: str
    inputs: dict[str, Any]
    outputs: dict[str, Any]
    started_at: float
    duration_s: float
    #: Where the step ran: the sequence names from the run's first sequence down,
    #: joined with "/" - `Main/PowerCycle`.
    group_path: str = ""


# --- Commands the operator gives about a run ----------------------------------


@dataclass
class StopSequence:
    """
    Abort the running sequence but keep the module alive.

    Rides two links, and CORE relays the same object: a frontend sends it
    (HmiToCore) and CORE forwards it to the Sequencer (CoreToSequencer), which
    checks the flag between steps - so the abort lands at the next step
    boundary, never in the middle of one. The confirmation a frontend gets is
    the run's own RunFinished with result STOP.
    """


@dataclass
class PauseSequence:
    """
    Hold the running sequence before its next main step.

    Rides two links like StopSequence, relayed unchanged by CORE. The step
    that is running finishes first; the confirmation is RunPaused, sent when
    the hold begins. If no main step is left, the request lapses: teardown
    always runs straight through, and no RunPaused is sent. GUI only - the
    CLI and the API do not send it.
    """


@dataclass
class ResumeSequence:
    """
    End a hold, or cancel a PauseSequence whose hold has not begun yet.

    Rides two links like StopSequence. The confirmation is RunResumed - sent
    only if a hold had actually begun.
    """


@dataclass
class EndRun:
    """
    Close the open engineering run: its teardown, its devices, its report.

    Rides two links like StopSequence, relayed unchanged by CORE. Asked during
    a pass, the run ends once that pass has. With no run open it does nothing.
    The confirmation is RunEnding, then RunFinished. GUI only.
    """


# --- Questions the engine asks the operator -----------------------------------
#
# Joined by a `request_id` the asker generates, which is what lets these cross a
# process boundary. The waiting side is in blocking_messages.py.
#
# All three pairs are live end to end: UserInteractionStep, UserWriteStep and
# UserLoadingStep ask through Runtime.ask, and the frontends answer. One request,
# one response, always - a follow-up question is a request of its own.
#
# There is deliberately no message for a *particular* question. An earlier
# SerialNumberRequest hard-coded one - the engine went and fetched the serial
# number of the unit under test whether or not the recipe wanted one. Asking is
# the recipe's job: a UserWrite step named `get_serial_number` puts the answer in
# a global, and the framework supplies the prompt, not the policy. See
# docs/Usage_manuals/recipe_guide.html.


# Sent by: step/user_interaction_step.py, via Runtime.ask -> Sequencer.ask_operator()
# Receiver: hmi_client.py ask_user()
@dataclass
class UserPromptRequest:
    """
    Show the operator a message and wait for one of `options` to be chosen.

    `image_path` is absolute: the HMI is a different process.
    """

    request_id: UUID
    message: str
    options: tuple[str, ...] = ()
    image_path: str | None = None


@dataclass
class UserPromptResponse:
    """The operator's answer. `choice` is None if they cancelled or it timed out."""

    request_id: UUID
    choice: str | None


# Sent by: step/user_write_step.py, via Runtime.ask -> Sequencer.ask_operator()
# Receiver: hmi_client.py ask_user_text()
@dataclass
class UserTextRequest:
    """
    Show the operator a message and wait for a line of text to be typed.

    The free-text counterpart of UserPromptRequest, and deliberately as
    unopinionated: the recipe decides what is being asked for. `image_path`
    is absolute, for the same reason - the HMI is a different process.
    """

    request_id: UUID
    message: str
    image_path: str | None = None


@dataclass
class UserTextResponse:
    """What the operator typed. `text` is None if they cancelled or it timed out."""

    request_id: UUID
    text: str | None


# Sent by: step/user_loading_step.py, via Runtime.ask -> Sequencer.ask_operator()
# Receiver: hmi_client.py ask_user_path()
@dataclass
class UserPathRequest:
    """
    Show the operator a message and wait for a file or a folder to be chosen.

    The third question, and the port of the old UserLoadingStep's dialog. The
    old one pushed a second value onto the response queue after the button;
    this is one request answered by one UserPathResponse, like the other two.

    `select` is "file" or "folder" - always lowercase, the step normalises it.
    A frontend should only let the operator confirm an existing path of that
    kind; the step checks the answer again either way. `image_path` is
    absolute, for the same reason as UserPromptRequest's.
    """

    request_id: UUID
    message: str
    select: str = "file"
    image_path: str | None = None


@dataclass
class UserPathResponse:
    """The path the operator chose. `path` is None if they cancelled or it timed out."""

    request_id: UUID
    path: str | None
