# SPDX-FileCopyrightText: 2025 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
The CORE <-> Sequencer link. The Sequencer is a thread of the Core process.

Most of the traffic is the run-progress events in run_events.py: the Sequencer
emits them and CORE forwards them to the HMI, reacting on the way past.
"""

from dataclasses import dataclass
from uuid import UUID

from pypts.messages.common_messages import Heartbeat, ModuleError
from pypts.messages.run_events import (
    # PauseSequence, ResumeSequence, StopSequence and EndRun are defined in
    # run_events because they ride two links: a frontend sends them and CORE
    # relays the very same object here (see the class docstrings).
    EndRun,
    PassFinished,
    PassStarted,
    PauseSequence,
    ResumeSequence,
    RunEnding,
    RunFinished,
    RunMetadata,
    RunPaused,
    RunResumed,
    RunStarted,
    SequenceFinished,
    SequenceStarted,
    StepExecuted,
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
from pypts.recipe.recipe import Recipe

# --- CORE -> Sequencer: commands ----------------------------------------------


@dataclass
class RunSequence:
    """
    Run one named sequence of the recipe carried with the command.

    CORE owns the loaded recipe: it is loaded and validated once, kept there,
    and handed over here per run. The Sequencer keeps only the recipe its last
    run was given (until ForgetRecipe), and cannot be asked to run one it was
    never given - loading a recipe reaches the engine only when the operator
    starts something.

    The one message in the system that carries a rich object rather than
    plain values - allowed because this link never leaves the Core process,
    so nothing is ever pickled (see core.py). CORE only sends a recipe that
    passed validation: an invalid file never reaches the Sequencer.

    `excluded_step_ids` and `keep_open` are copied from the StartSequence
    that asked for the run (the GUI's engineering mode). With an engineering
    run open, a RunSequence with `keep_open` is its next pass.
    """

    recipe: Recipe
    sequence_name: str
    excluded_step_ids: tuple[UUID, ...] = ()
    keep_open: bool = False


@dataclass
class ForgetRecipe:
    """
    The operator unloaded the recipe: drop what the last run left behind.

    That is the recipe the last RunSequence carried, and the test modules its
    steps loaded from files beside it - so an edited test file is read afresh
    the next time a recipe uses it. Refused while a sequence is running. An
    open engineering run is ended first (its teardown runs), then forgotten.
    No answer: CORE has already forgotten its own copy and told the HMI.
    """


@dataclass
class StopSequencer:
    """Shut the module down. The Sequencer answers with SequencerStopped."""


# --- Sequencer -> CORE: events ------------------------------------------------


@dataclass
class SequencerStopped:
    """
    The Sequencer's event loop has ended.

    On a shutdown it comes only once a running sequence has finished: its
    current step, its teardown steps, its devices closed, RunFinished sent -
    and an open engineering run has been ended the same way.
    """


# --- The link ------------------------------------------------------------------

CoreToSequencer = (
    RunSequence
    | ForgetRecipe
    | StopSequence
    | PauseSequence
    | ResumeSequence
    | EndRun
    | StopSequencer
    # Answers to questions the Sequencer asked, relayed back by CORE.
    | UserPromptResponse
    | UserTextResponse
    | UserPathResponse
)

SequencerToCore = (
    SequencerStopped
    | RunStarted
    | RunFinished
    | PassStarted
    | PassFinished
    | RunEnding
    | RunPaused
    | RunResumed
    | RunMetadata
    | SequenceStarted
    | SequenceFinished
    | StepStarted
    | StepFinished
    | StepExecuted
    | UserPromptRequest
    | UserTextRequest
    | UserPathRequest
    | Heartbeat
    | ModuleError
)
