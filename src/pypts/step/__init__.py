# SPDX-FileCopyrightText: 2025 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
The step types: the unit of work a sequence is made of.

A step is a class. `steptype:` in the YAML names it - `PythonModule`, `Wait`;
the class names keep a Step suffix but the YAML names drop it - the rest of
the step's YAML keys become its constructor arguments, and its `_step()`
does the work. What each type requires and what is optional is declared in
pypts.recipe.recipe_schema, the one importable source for the recipe format.
The base class owns everything that is the same for all of them:

    resolve inputs  ->  _step()  ->  judge outputs  ->  StepResult

Who owns what in this package:

    step.py                the base Step and its lifecycle, StepResult,
                           run_steps() (the sequence-body policy) and
                           run_sequence() (one sequence, steps then
                           teardown-in-finally)
    wait_step.py           WaitStep
    python_module_step.py  a minimal PythonModuleStep (method calls only;
                           module beside the recipe or a dotted import) and
                           load_python_module()
    user_interaction_step.py  UserInteractionStep: the operator picks a button
    user_write_step.py     UserWriteStep: the operator types a line of text
    user_loading_step.py   UserLoadingStep: the operator picks a file or a
                           folder; the checked, absolute path is the output
    operator_prompt.py     what the three prompting types share:
                           resolve_image_path() and ask_or_raise()
    registry.py            steptype name -> class, and build_step(); the
                           replacement for the old eval() factory
    sequence_step.py       SequenceStep: call another sequence of the recipe
                           as a group - its own row, verdict and teardown
    indexed_step.py        indexed values ({indexed: [...]} in inputs and
                           outputs): one authored step expanded, at load
                           time, into one ordinary step per position
    runtime.py             the execution context: the run's globals, the
                           five seams the Sequencer fills in (emit,
                           should_stop, ask, hold_if_paused,
                           drop_pending_pause) and where the step lists
                           run (group_path, depth, in_teardown, halt_reason)

Each concrete step type gets a module of its own, named after the class
(snake_case, keeping the class's Step suffix). A newly ported type follows
the same schema: its own file here, plus its registry entry.

The emission model: a step emits its own StepStarted/StepFinished through
`Runtime.emit`, and run_sequence() emits SequenceStarted/SequenceFinished the
same way - so a called sequence (SequenceStep) reports through the channel it
already holds. The Sequencer provides `emit` (its outbox's send)
and owns the run-level pair, RunStarted/RunFinished. Nothing in this package
imports a queue, a QueueWrapper or the Sequencer: a bare `Runtime()` is a
complete fake context, which is what keeps every step testable stand-alone.

`inputs` says where each argument comes from - a bare value is the
literal itself, and a mapping reads a `global`. `outputs` says what to
do with each key of the dict the step returned: judge it (`passfail`,
`equals`, `range`), mark it not-a-measurement (`pass`) or store it in a
`global`. A step
that returns a non-dict has it wrapped as {"output": value}; None becomes
{}. There is no type coercion anywhere - '45' is a string and 45 is an int.
The verdict is PASS when every judging entry passed, FAIL when any did not,
and DONE when the step has no judging entry; `pass` and `global` never touch it.

Errors: a step failure must become a StepResult with ResultType.ERROR and
the traceback, never a silent continue - `run()` is the one place that
catches broadly, because turning the exception into data is its job. By
default neither an ERROR nor a FAIL stops a sequence: it is recorded and the
next step runs. A step marked `continue_on_error: false` ends the run when it
comes back ERROR or FAIL (Step.run_steps()).

Which of the old engine's ten types are being ported, which are dropped, and
what each port still needs is the catalogue in step.md beside this file - read
it before starting one. In short: PythonModule, Wait, the three
interactive types (UserInteraction, UserWrite, UserLoading) and Sequence are
ported; PythonModuleStep's read_attribute/write_attribute and
UserRunMethodStep are dropped; IndexedStep came back as indexed values on any
step (`{indexed: [...]}`), expanded at load time rather than looped at run time;
and the SSH pair leaves the step layer to
become part of the framework. continue_on_error (F8: three disagreeing
sources of truth in the old engine) is a field of each step and nowhere else,
default True. Every old type's YAML is documented in
section 10 of docs/Usage_manuals/recipe_guide.html.
"""
