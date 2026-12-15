# SPDX-FileCopyrightText: 2025 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
The base Step, its StepResult, and the two loops that run steps.

The lifecycle every step shares, owned by the base class and ported from
the old engine's recipe.py:

    resolve inputs  ->  _step()  ->  judge outputs  ->  StepResult

A subclass overrides `_step()` and nothing else - except a type that contains
other steps (`contains_steps`, a SequenceStep), which also replaces
`_verdict()` and `_skip_contents()`. `run()` turns whatever happens in there -
a return value, an exception - into a StepResult, and emits
StepStarted/StepFinished through the Runtime as it goes, so a called sequence
reports through the same channel it already holds.

This layer is `@report_and_reraise()` territory in spirit: a step failure
must become data (`StepResult` with ResultType.ERROR and the traceback),
never a silent continue. `run()` is the one place that catches broadly,
because turning the exception into a result *is* its job - and it nets the
output judging too, not only `_step()`: a recipe that declares an output the
step never returns is a failure of that step, not a reason to abandon the
rest of the sequence.

`continue_on_error` is a common field of every step, default True: an ERROR
or a FAIL is recorded and the sequence carries on. A step that says False
ends the run when it errors or fails, and every step after it is recorded
SKIP - see run_steps(). Per step and nowhere else: the old engine had three
disagreeing sources of truth for it (F8), and its per-step `critical`
override is dropped with them (step.md 3.2).

Deliberately absent: the `method` input type, dropped with UserRunMethodStep
(step.md 2.6).
"""

import time
import traceback
import uuid
from typing import TYPE_CHECKING, Any

import numpy

from pypts.logger.log import log
from pypts.messages.common_messages import ResultType, StepOutcome
from pypts.messages.run_events import (
    SequenceFinished,
    SequenceStarted,
    StepExecuted,
    StepFinished,
    StepStarted,
)
from pypts.step.runtime import Runtime

if TYPE_CHECKING:
    from pypts.recipe.recipe import Sequence


#: Longest one value may be where it is rendered into a failure reason. A step
#: is free to return a 40 kB string, and the reason travels into the log, the
#: step table's tooltip and a CSV cell - none of which is improved by it.
MAX_VALUE_CHARS = 80

#: How many failing checks, inputs or outputs one reason lists before it stops
#: and counts the rest. MAX_VALUE_CHARS bounds a single value; this bounds the
#: count, so a step with two hundred outputs cannot turn one INFO line into a
#: ten-kilobyte paragraph in the log, the tooltip, the results panel and a CSV
#: cell all at once.
MAX_LISTED_ITEMS = 8

#: The output types that read a value out of what the step returned. `pass`
#: does not, so a step may declare one without producing anything for it.
READS_A_VALUE = ("passfail", "equals", "range", "global")

def shorten(text: str, limit: int) -> str:
    """`text` cut to `limit` characters, the last three of them `...` when it was."""
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def cap_list(items: list[str]) -> list[str]:
    """
    `items`, cut to MAX_LISTED_ITEMS with a final phrase counting what was left.

    Cutting whole items rather than characters: a reason that ends mid-value is
    worse than one that says how much it is not showing.
    """
    if len(items) <= MAX_LISTED_ITEMS:
        return items
    remaining = len(items) - MAX_LISTED_ITEMS
    capped = items[:MAX_LISTED_ITEMS]
    capped.append(f"and {remaining} more")
    return capped


def render_value(value: Any) -> str:
    """
    One value as the operator reads it in a failure reason.

    Strings are quoted, so trailing whitespace and an empty answer are visible
    rather than being mistaken for a missing value; everything else is written
    plainly, because `4.2` is what the technician measured and `4.2` is what
    they should see.

    A string is shortened *before* it is quoted, and its two quotes count
    against the budget, so a value that was cut still ends in a quote and the
    result is never longer than MAX_VALUE_CHARS. Quoting first would end a long
    string at `...`, which reads as a cut number rather than as a cut string.
    """
    if isinstance(value, str):
        return "'" + shorten(value, MAX_VALUE_CHARS - 2) + "'"
    return shorten(str(value), MAX_VALUE_CHARS)


def describe_failed_check(output_name: str, output_config: dict[str, Any], value: Any) -> str:
    """
    Why one output check did not pass: what was measured, and what was wanted.

    Args:
        output_name: the key in the step's `outputs` mapping.
        output_config: that key's configuration, which carries the expectation.
        value: what the step actually returned for it.

    Returns:
        A phrase like `voltage = 4.2, expected between 4.9 and 5.1`. No closing
        full stop: the caller joins several of these.
    """
    measured = f"{output_name} = {render_value(value)}"
    match output_config["type"]:
        case "passfail":
            return f"{measured}, expected a pass"
        case "equals":
            return f"{measured}, expected {render_value(output_config['value'])}"
        case "range":
            return f"{measured}, expected between {output_config['min']} and {output_config['max']}"
        case _:
            # Only the three judging types can fail, so nothing should reach
            # here - but a reason that names the value is still better than
            # one that raises while explaining a failure.
            return measured


def describe_expectation(output_config: Any) -> str:
    """
    What one declared output is checked against, as the operator reads it.

    `range 11 .. 13`, `equals 5`, `must pass`, `stored as global serial_number`,
    `not judged`. Built for every step, whatever its verdict, so it must never
    raise: a configuration it does not recognise is simply not described.
    """
    if not isinstance(output_config, dict):
        return ""
    match output_config.get("type"):
        case "passfail":
            return "must pass"
        case "equals":
            return f"equals {render_value(output_config.get('value'))}"
        case "range":
            return f"range {output_config.get('min')} .. {output_config.get('max')}"
        case "global":
            return f"stored as global {output_config.get('global_name')}"
        case "pass":
            return "not judged"
        case _:
            return ""


def render_values(values: dict[str, Any]) -> dict[str, str]:
    """Every value as text (render_value()), so it can cross the HMI boundary."""
    return {name: render_value(value) for name, value in values.items()}


def exception_headline(exc: BaseException) -> str:
    """
    The exception and its message on one line: `ValueError: no answer`.

    This is the most useful thing that can be said about an unexpected failure
    without showing the operator a stack. It is taken from the exception rather
    than off the end of a formatted traceback, because the last *line* of a
    traceback is only the last line of the message: an exception whose text
    spans lines would lose its type and everything above the last one.

    A message that does span lines is joined with `; ` rather than left to
    break the operator's log line in two.
    """
    lines = "".join(traceback.format_exception_only(exc)).strip().splitlines()
    return "; ".join(line.strip() for line in lines if line.strip())


def describe_values(label: str, values: dict[str, Any]) -> str:
    """`label: name = value, name = value`, or "" when there is nothing to show."""
    if not values:
        return ""
    rendered = [f"{name} = {render_value(value)}" for name, value in values.items()]
    return f"{label}: " + ", ".join(cap_list(rendered))


def build_fail_reason(
    failures: list[str], step_input: dict[str, Any], step_output: dict[str, Any]
) -> str:
    """
    The whole sentence after `FAIL (1.1 s) - `.

    The failing checks first, because that is the question being answered, then
    the inputs the step was given and the outputs it produced - the two things
    a technician needs to tell a bad unit from a bad test setup, and the two
    things they would otherwise have to open the report to find.

    Returns:
        `voltage = 4.2, expected between 4.9 and 5.1; inputs: channel = 1;
        outputs: voltage = 4.2, temperature = 31.5.` Empty when there is
        genuinely nothing to say, so the caller can leave the line at the
        duration rather than printing a bare dash.

        Each of the three groups is capped at MAX_LISTED_ITEMS, so the whole
        sentence stays a sentence however many outputs the step declared.
    """
    parts = cap_list([failure for failure in failures if failure])
    for label, values in (("inputs", step_input), ("outputs", step_output)):
        described = describe_values(label, values)
        if described:
            parts.append(described)
    if not parts:
        return ""
    return "; ".join(parts) + "."


class StepResult:
    """
    What one step execution produced: verdict, data, and the error if any.

    This is the rich, engine-internal object - it holds the live Step and
    must never cross the HMI process boundary. `to_outcome()` is the
    pickle-safe projection that does.

    `subresults` holds the results of the steps a Sequence step ran; empty
    for every other step.
    """

    def __init__(self, step: "Step") -> None:
        self.step = step
        self.result: ResultType | None = None
        self.inputs: dict[str, Any] = {}
        self.outputs: dict[str, Any] = {}
        self.error_info: str = ""
        #: The exception and its message on one line, for the operator's ERROR
        #: log line. `error_info` keeps the whole traceback, which belongs at
        #: DEBUG; only set_error() writes this one.
        self.error_summary: str = ""
        self.uuid: uuid.UUID = uuid.uuid4()
        self.subresults: list[StepResult] = []

    def set_result(
        self,
        result_type: ResultType,
        inputs: dict[str, Any],
        outputs: dict[str, Any],
        reason: str = "",
    ) -> None:
        """
        Normal completion: the judged verdict plus what went in and came out.

        `reason` is the operator's answer to "why does this say FAIL" - which
        check failed, what was measured, what was expected, and the inputs and
        outputs around it. It is written to `error_info` for the same reason
        set_skip() writes its reason there: that is the field the step table's
        tooltip, the CLI's step line and the report's CSV already read, so one
        sentence reaches all four places and the log.
        """
        self.result = result_type
        self.inputs = inputs
        self.outputs = outputs
        if reason:
            self.error_info = reason

    def set_error(
        self,
        exc: BaseException,
        inputs: dict[str, Any],
        outputs: dict[str, Any] | None = None,
    ) -> None:
        """
        The step raised: verdict ERROR, the traceback, and the line above it.

        `error_info` keeps the whole traceback, because that is the field the
        step table's tooltip, the CLI's step line and the report's CSV already
        read. `error_summary` is the one sentence the operator gets in the log,
        and it is built from the live exception - see exception_headline().

        `outputs` is what the step had already returned when the failure
        happened, which is empty when `_step()` itself raised and is not when
        the judging did. Judging can fail after a measurement was taken, and
        that measurement is exactly what explains the failure, so it is kept
        rather than dropped.
        """
        self.result = ResultType.ERROR
        self.error_info = "".join(traceback.format_exception(exc))
        self.error_summary = exception_headline(exc)
        self.inputs = inputs
        if outputs:
            self.outputs = dict(outputs)

    def set_skip(self, reason: str = "") -> None:
        """
        Verdict SKIP, with an optional reason.

        Two things end up here: a step the author marked `skip: true`, which
        gives no reason, and a step that never ran because the sequence ended
        before it (run_steps), which says so. The reason travels on the
        StepOutcome, so the operator reads it in the step table's tooltip and
        in the report's CSV rather than wondering why a row says SKIP.
        """
        self.result = ResultType.SKIP
        self.error_info = reason

    def set_stop(self, reason: str = "Stopped by user") -> None:
        self.result = ResultType.STOP
        self.error_info = reason

    def to_outcome(self) -> StepOutcome:
        """
        The pickle-safe projection a frontend receives.

        The inputs and outputs travel as text, not as the values themselves: a
        step may return anything, a device handle included, and only text is
        sure to cross the HMI boundary. The Report keeps the real values - it
        gets them from StepExecuted.
        """
        result = self.result if self.result is not None else ResultType.ERROR
        expectations: dict[str, str] = {}
        for output_name, output_config in self.step.outputs.items():
            expectation = describe_expectation(output_config)
            if expectation:
                expectations[output_name] = expectation
        return StepOutcome(
            step_id=self.step.id,
            step_name=self.step.name,
            result=result,
            error_info=self.error_info,
            inputs=tuple(render_values(self.inputs).items()),
            outputs=tuple(render_values(self.outputs).items()),
            expectations=tuple(expectations.items()),
        )

    @staticmethod
    def evaluate_multiple_step_results(step_results: list["StepResult"]) -> ResultType:
        """A group aggregates to its highest member; nothing ran means SKIP."""
        aggregate = ResultType.SKIP
        for step_result in step_results:
            if step_result.result is not None and step_result.result > aggregate:
                aggregate = step_result.result
        return aggregate


class Step:
    """
    One unit of work in a sequence.

    The constructor arguments are exactly the step's common YAML keys - a
    recipe's step mapping is splatted into it by the registry. An unknown key
    is refused by the step's Pydantic model (recipe_schema.py) before any
    constructor sees it.
    """

    #: True for a step type that runs other steps - a Sequence step. The step
    #: loops read it: a group is never held before (the hold lands before its
    #: first step), and `skip: true` enters it so its teardown still runs.
    contains_steps: bool = False

    def __init__(
        self,
        step_name: str,
        id: str = "",
        description: str = "",
        inputs: dict[str, Any] | None = None,
        outputs: dict[str, Any] | None = None,
        skip: bool = False,
        continue_on_error: bool = True,
        image_path: str | None = None,
        graph: str | None = None,
    ) -> None:
        self.name = step_name
        self.description = description
        #: The picture the GUI shows while this step runs, or None. As the
        #: recipe wrote it until recipe_parser.load_recipe() makes it absolute.
        self.image_path = image_path
        #: The name of the live data stream the GUI draws while this step runs,
        #: or None. A name, kept as the recipe wrote it.
        self.graph = graph
        # A fresh dict per instance. The old base used mutable defaults, so
        # every step that omitted a mapping shared one dict (F12).
        self.inputs: dict[str, Any] = dict(inputs) if inputs else {}
        self.outputs: dict[str, Any] = dict(outputs) if outputs else {}
        self.skip = skip
        #: False means an ERROR or a FAIL on *this* step ends the run. The
        #: default carries on to the next step, so one bad step does not
        #: decide for the other nineteen. The old `critical` field said the
        #: same thing and is dropped - step.md 3.2.
        self.continue_on_error = continue_on_error
        # The typed events (StepStarted.step_id: UUID) force a real UUID here.
        # The old code accepted any string; a stable-string-id policy is a
        # recorded roadmap TODO for when the Report and the Creator need one.
        self.id: uuid.UUID = uuid.UUID(id) if id else uuid.uuid4()
        #: The results of the steps this step ran, for a type that contains
        #: steps; always empty for any other. run() copies it to subresults.
        self.child_results: list[StepResult] = []

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.name!r})"

    # --- the extension point ---------------------------------------------------

    def _step(self, runtime: Runtime, step_input: dict[str, Any]) -> Any:
        """
        Do the work. Overridden by every step type; the base has no work.

        Returns the step's raw output: a dict judged key by key against the
        `outputs` mapping, or any other value (wrapped as {"output": value};
        None becomes {}). Raise to fail the step - run() turns the exception
        into a StepResult with ResultType.ERROR.
        """
        raise NotImplementedError(f"{type(self).__name__} does not implement _step()")

    def _verdict(
        self, runtime: Runtime, step_output: dict[str, Any], failures: list[str] | None
    ) -> ResultType:
        """
        The verdict for what _step() returned.

        Every ordinary type judges its `outputs` mapping. A type that contains
        steps replaces this: its verdict is its steps' verdict.
        """
        return self.process_outputs(runtime, step_output, failures)

    def _skip_contents(self, runtime: Runtime, reason: str) -> None:
        """
        Settle the rows of whatever this step contains, when the run never reaches it.

        Nothing to do for an ordinary step. A type that contains steps records
        every one of them SKIP here, so their pre-filled rows do not stay pending.
        """

    # --- input resolution ------------------------------------------------------

    def process_inputs(self, runtime: Runtime) -> dict[str, Any]:
        """
        Resolve `inputs` into the dict of values _step() receives.

        An entry that is not a mapping **is** the value: `a: 2`. That is the
        spelling for a literal, which is what most arguments are. The other
        places a value can come from are `global`, the run's one variable
        scope, and `local`, which reads a parameter of the sequence the step
        is in - what the Sequence step calling it supplied
        (Runtime.get_parameter()). A mapping is how an entry says so.

        There is no type coercion anywhere: '45' stays a string, 45 an int.
        """
        resolved: dict[str, Any] = {}
        for input_name, input_config in self.inputs.items():
            if not isinstance(input_config, dict):
                resolved[input_name] = input_config
                continue
            input_type = input_config.get("type")
            match input_type:
                case "global":
                    resolved[input_name] = runtime.get_global(input_config["global_name"])
                case "local":
                    resolved[input_name] = runtime.get_parameter(input_config["local_name"])
                case _:
                    # The old code left the raw config dict in place. A typo'd
                    # type must be an ERROR on this step, not a weird argument.
                    # A literal is written as itself, so a mapping here is
                    # always a configuration and always names its type.
                    raise ValueError(
                        f"Step '{self.name}': unknown input type {input_type!r} "
                        f"for input '{input_name}'. A literal value is written "
                        f"as itself: `{input_name}: <the value>`."
                    )
        return resolved

    # --- output judging and storing --------------------------------------------

    def process_outputs(
        self,
        runtime: Runtime,
        step_output: dict[str, Any],
        failures: list[str] | None = None,
    ) -> ResultType:
        """
        Judge and store the step's outputs; return the verdict.

        Judging entries (`passfail`, `equals`, `range`) decide the verdict:
        PASS when every one of them passed, FAIL when any one did not. `pass`
        (a value recorded, not a measurement) and `global` (a value stored in
        the run's one variable scope) leave the verdict alone. A step with no
        judging entry is DONE. A `passfail` value that is not a bool (Python's
        or numpy's) raises ValueError, which run() turns into ERROR.

        Args:
            failures: if given, one sentence is appended for every check that
                did not pass - `read_voltage = 4.2, expected between 4.9 and
                5.1`. An out-parameter rather than a second return value
                because the verdict is this method's contract and the callers
                that only want the verdict, tests included, should not have to
                unpack a tuple to get it. `run()` is the one caller that
                passes a list.
        """
        judged = False
        all_passed = True
        for output_name, output_config in self.outputs.items():
            output_type = output_config["type"]
            if output_type in READS_A_VALUE and output_name not in step_output:
                # A bare KeyError here would reach the operator as
                # `KeyError: 'voltage'`, which does not say whose fault it is.
                returned = ", ".join(step_output)
                if not returned:
                    returned = "nothing"
                raise ValueError(
                    f"Step '{self.name}': the recipe declares output "
                    f"'{output_name}' but the step did not return it. "
                    f"It returned: {returned}."
                )
            passed = True
            match output_type:
                case "pass":
                    pass
                case "passfail":
                    judged = True
                    value = step_output[output_name]
                    # Only a real bool is a verdict: bool("FAIL") is True. A
                    # numpy comparison gives numpy.bool_, which is not a bool.
                    if not isinstance(value, (bool, numpy.bool_)):
                        raise ValueError(
                            f"Step '{self.name}': passfail on output '{output_name}' "
                            f"needs True or False, got {render_value(value)} "
                            f"({type(value).__name__})."
                        )
                    passed = bool(value)
                case "equals":
                    judged = True
                    passed = step_output[output_name] == output_config["value"]
                case "range":
                    judged = True
                    low = float(output_config["min"])
                    high = float(output_config["max"])
                    passed = low <= float(step_output[output_name]) <= high
                case "global":
                    runtime.set_global(output_config["global_name"], step_output[output_name])
                case _:
                    raise ValueError(
                        f"Step '{self.name}': unknown output type {output_type!r} "
                        f"for output '{output_name}'"
                    )
            if not passed:
                all_passed = False
                if failures is not None:
                    failures.append(
                        describe_failed_check(
                            output_name, output_config, step_output[output_name]
                        )
                    )
        if not judged:
            return ResultType.DONE
        if all_passed:
            return ResultType.PASS
        return ResultType.FAIL

    # --- the lifecycle ---------------------------------------------------------

    def run(self, runtime: Runtime, skip_reason: str = "") -> StepResult:
        """
        Run this step start to finish; always return a StepResult.

        Emits StepStarted before the work and StepFinished after it, through
        the Runtime - so the same events flow whether the step runs at the
        top of a sequence or (later) nested inside one. A StepExecuted with
        the rich record for the Report follows last, so the frontend's flat
        event is never held up by the record keeping.

        A non-empty `skip_reason` forces the SKIP branch: the step's body is
        not entered, but it still emits the full trio, so a step the sequence
        never reached settles its row in the step table and gets its row in
        the CSV instead of staying pending forever. run_steps() is the only
        caller that passes it. A step that contains steps settles their rows
        too, through _skip_contents(). `skip: true` on such a step enters it
        instead, so its teardown still runs.
        """
        step_result = StepResult(self)
        runtime.emit(StepStarted(step_id=self.id, step_name=self.name))
        started_at = time.time()
        work_began = time.perf_counter()

        if skip_reason:
            step_result.set_skip(skip_reason)
            self._skip_contents(runtime, skip_reason)
        elif self.skip and not self.contains_steps:
            step_result.set_skip()
        else:
            step_input: dict[str, Any] = {}
            try:
                step_input = self.process_inputs(runtime)
                raw_output = self._step(runtime, step_input)
            # An assert in test code is the author's own pass/fail check, so a
            # failing one is the DUT failing that check - FAIL with the
            # assert's message as the reason, not a software fault. Must come
            # before the Exception net, which would make it an ERROR.
            except AssertionError as exc:
                failure = str(exc) or "an assert in the test function failed"
                reason = build_fail_reason([failure], step_input, {})
                step_result.set_result(ResultType.FAIL, step_input, {}, reason)
            # SystemExit too: sys.exit() in test code is a step that never
            # returned - ERROR whatever the exit code - not the end of the run.
            # Let through, it would skip every later step and leave the
            # Sequencer's thread without a word.
            except (Exception, SystemExit) as exc:  # noqa: BLE001 - a failure must become a StepResult
                step_result.set_error(exc, step_input)
            else:
                step_output: dict[str, Any] = {}
                # Judging gets a net of its own. A recipe can declare an output
                # the step never returns, or a `range` over something that is
                # not a number, and neither may leave run(): an exception out
                # of here unwinds run_steps() and run_sequence() all the way to
                # the Sequencer, so SequenceFinished never fires and every
                # later step is abandoned without even the SKIP row that
                # run_steps() exists to give it.
                try:
                    if raw_output is None:
                        step_output = {}
                    elif isinstance(raw_output, dict):
                        step_output = raw_output
                    else:
                        step_output = {"output": raw_output}
                    failures: list[str] = []
                    verdict = self._verdict(runtime, step_output, failures)
                    # Only on FAIL: on any other verdict there is nothing to
                    # explain.
                    if verdict is ResultType.FAIL:
                        reason = build_fail_reason(failures, step_input, step_output)
                    else:
                        reason = ""
                except (KeyError, ValueError, TypeError) as exc:
                    step_result.set_error(exc, step_input, step_output)
                else:
                    step_result.set_result(verdict, step_input, step_output, reason)

        step_result.subresults = list(self.child_results)
        duration_s = time.perf_counter() - work_began
        runtime.emit(StepFinished(outcome=step_result.to_outcome()))
        runtime.emit(
            StepExecuted(
                outcome=step_result.to_outcome(),
                step_type=type(self).__name__,
                # Copies: the message is a fact, and the result's dicts live on.
                inputs=dict(step_result.inputs),
                outputs=dict(step_result.outputs),
                started_at=started_at,
                duration_s=duration_s,
                group_path=runtime.group_path,
            )
        )
        return step_result

    @staticmethod
    def run_steps(
        runtime: Runtime,
        steps: list["Step"],
        run_to_end: bool = False,
        phase: str = "Step",
        skip_reason: str = "",
    ) -> list[StepResult]:
        """
        Run a list of steps in order; return one result per step, always.

        The policy:
        - an ERROR or a FAIL is recorded and the sequence carries on. This is
          the `continue_on_error: True` default: one bad step does not decide
          for the other nineteen,
        - a step that says `continue_on_error: false` ends the run when it
          errors *or* fails. Per step and nowhere else - there is no recipe-
          level and no `globals` form of the flag, which is what F1 and F8
          were,
        - the stop flag is checked *between* steps, never inside one, so a
          step can leave its hardware in a known state. It stays a separate
          branch from the verdict, so Stop still ends a run at once even
          though an ERROR on its own does not,
        - the operator's Pause is honoured at the same boundary:
          `runtime.hold_if_paused()` is called before each step that is
          about to run for real, and blocks while the run is held. It comes
          *before* the stop check, so a Stop that ends a hold is seen at
          once and the remaining steps are skipped. The step layer knows
          nothing about how the hold is kept - that is the Sequencer's,
        - **whichever of the two ends the list early, every remaining step is
          run with a skip_reason** rather than dropped. It emits its events
          and comes back SKIP, so the step table settles every row and the
          report has a row per step no matter how the run ended. SKIP is the
          lowest ResultType, so this cannot change what the sequence
          aggregates to,
        - `run_to_end=True` disables both early exits, and the pause hold
          with them. Teardown callers pass it: cleanup runs after an abort
          and after a halt, straight through without ever being held, and
          one failing cleanup step does not skip the rest of the cleanup -
          which is the opposite of what teardown is for,
        - a halt is `runtime.halt_reason`, shared by every list of the run, so
          a halt inside a called sequence skips the rest of every list around
          it too. Teardown lists (`run_to_end`) never see it,
        - a step that contains steps is never held before: the hold lands
          before the first step inside it,
        - a `skip_reason` given up front records every step SKIP with it -
          a group marked `skip: true`, or one the run never reached,
        - a step whose id is in `runtime.excluded_step_ids` (the GUI's
          engineering mode) is passed over: no events, no result, no log
          line, never held before - its row keeps whatever an earlier pass
          of the run gave it. It does **not** end the list: the next step
          runs. Teardown lists honour it too - the engineer may leave out any
          row - and so do the lists a stop or a halt is skipping.

        `phase` is only the word the operator's log lines start with, so that a
        teardown step reads as "Teardown step 1/2 'power_off'" rather than as a
        second step 1. It changes nothing about how a step is run.
        """
        step_results: list[StepResult] = []
        indent = "  " * runtime.depth
        total = len(steps)
        for position, step in enumerate(steps, start=1):
            if step.id in runtime.excluded_step_ids:
                log.debug("Step '%s' is left out of this pass.", step.name)
                continue
            if not skip_reason and not run_to_end and runtime.halt_reason:
                skip_reason = runtime.halt_reason
            if not skip_reason and not run_to_end and not step.contains_steps:
                # Before the stop check, not after it: a Stop pressed while
                # the run is held ends the hold, and must then be seen here.
                runtime.hold_if_paused(step.name, position, total)
            if not skip_reason and not run_to_end and runtime.should_stop():
                skip_reason = "Not run: the run was stopped by the operator."
                log.debug("The stop flag is set; the remaining steps will be skipped.")

            # This step's own reason. `skip_reason` is the list's and sticks to
            # every step after it.
            step_skip = skip_reason

            where = f"{indent}{phase} {position}/{total} '{step.name}'"
            # No "started" line for a step that is not going to run: it would
            # promise the operator work that never happens, and the SKIP line
            # right behind it says everything there is to say.
            if not step_skip and not step.skip:
                log.info("%s started.", where)
            log.debug(
                "Running step '%s' (%s): skip=%s, continue_on_error=%s, skip_reason=%r.",
                step.name,
                type(step).__name__,
                step.skip,
                step.continue_on_error,
                step_skip,
            )

            began = time.perf_counter()
            step_result = step.run(runtime, skip_reason=step_skip)
            log_step_outcome(where, step, step_result, time.perf_counter() - began)
            step_results.append(step_result)
            if step_skip:
                continue

            halting_verdict = step_result.result in (ResultType.ERROR, ResultType.FAIL)
            if not run_to_end and not step.continue_on_error and halting_verdict:
                log.warning(
                    "%sThe sequence stops here: step '%s' came back %s and the recipe "
                    "says not to carry on past it.",
                    indent,
                    step.name,
                    step_result.result.name if step_result.result else "ERROR",
                )
                log.debug("Step '%s' has continue_on_error: false.", step.name)
                runtime.halt_reason = f"Not run: the sequence stopped at step '{step.name}'."
                skip_reason = runtime.halt_reason
        return step_results


#: Verdict -> the word the summary counts it under. Ordered as the operator
#: reads it: what passed first, what went wrong next, what never ran last.
VERDICT_WORDS = (
    (ResultType.PASS, "passed"),
    (ResultType.DONE, "completed"),
    (ResultType.FAIL, "failed"),
    (ResultType.ERROR, "errored"),
    (ResultType.STOP, "stopped"),
    (ResultType.SKIP, "skipped"),
)


def count_verdicts(step_results: list[StepResult]) -> dict[ResultType, int]:
    """
    How many steps ended with each verdict.

    A result that was never set counts as ERROR, the same way to_outcome()
    reads it: a step that finished without a verdict did not work.
    """
    counts = {verdict: 0 for verdict, _word in VERDICT_WORDS}
    for step_result in step_results:
        if step_result.result is None:
            counts[ResultType.ERROR] += 1
        else:
            counts[step_result.result] += 1
    return counts


def real_step_results(step_results: list[StepResult]) -> list[StepResult]:
    """
    Every step that did work of its own, at every depth, in execution order.

    A group is replaced by the steps it ran, so a total counts real steps and
    never the rows that only stand for a group.
    """
    real: list[StepResult] = []
    for step_result in step_results:
        if step_result.step.contains_steps:
            real.extend(real_step_results(step_result.subresults))
        else:
            real.append(step_result)
    return real


def describe_counts(counts: dict[ResultType, int]) -> str:
    """
    The counts as the operator reads them: "10 passed, 1 failed, 1 skipped".

    Verdicts nothing ended with are left out - a run with no errors should not
    have to say "0 errored" for the reader to work out that there were none.
    """
    parts = []
    for verdict, word in VERDICT_WORDS:
        if counts[verdict]:
            parts.append(f"{counts[verdict]} {word}")
    if not parts:
        return "no steps"
    return ", ".join(parts)


def log_step_outcome(
    where: str, step: "Step", step_result: StepResult, duration_s: float
) -> None:
    """
    Write the operator's line for one finished step, and the developer's under it.

    Kept out of run_steps() so the policy loop there stays about policy. The
    rules are logging_rules.md sections 2.1 and 7: a FAIL is an ordinary test result
    and logs at INFO, only a step that could not run at all is an ERROR, and
    its traceback stays at DEBUG.

    Args:
        where: the operator's name for the step, e.g. "Step 4/12 'read_voltage'".
        step: the step that ran, for the DEBUG line.
        step_result: what it produced.
        duration_s: how long it took, measured around the whole step.
    """
    if step_result.result is None:
        verdict = ResultType.ERROR
    else:
        verdict = step_result.result

    if verdict is ResultType.SKIP:
        # set_skip() puts the reason in error_info; a step the author marked
        # `skip: true` gives none, and that case has its own sentence.
        reason = step_result.error_info or "marked to skip in the recipe."
        log.info("%s SKIP - %s", where, reason)
    elif verdict is ResultType.ERROR and (not step.contains_steps or step_result.error_summary):
        # A group that ERRORs did run: the step inside it that could not run has
        # already written its own ERROR line. Only a group whose own machinery
        # raised carries an error_summary of its own.
        # error_summary is the exception and its message - the 'raw text' half
        # of the operator's sentence. error_info is the whole traceback, and
        # that belongs at DEBUG and nowhere else. A step that finished with no
        # verdict at all is counted ERROR here and has neither.
        log.error(
            "%s could not run (%.1f s): %s",
            where,
            duration_s,
            step_result.error_summary or "no reason was recorded",
        )
        if step_result.error_info:
            log.debug(
                "Traceback for the failure in step '%s':\n%s", step.name, step_result.error_info
            )
    elif verdict is ResultType.FAIL and step_result.error_info:
        log.info("%s FAIL (%.1f s) - %s", where, duration_s, step_result.error_info)
    else:
        log.info("%s %s (%.1f s).", where, verdict.name, duration_s)

    log.debug(
        "Step '%s' (%s) finished as %s in %.3f s; inputs %r, outputs %r.",
        step.name,
        type(step).__name__,
        verdict.name,
        duration_s,
        step_result.inputs,
        step_result.outputs,
    )


def run_sequence(
    runtime: Runtime, sequence: "Sequence", skip_reason: str = ""
) -> tuple[ResultType, list[StepResult]]:
    """
    Run one sequence: its steps, then - always - its teardown steps.

    This is the sequence *body*, free of any queue or thread: the Sequencer
    calls it for the run's first sequence and SequenceStep calls it for every
    sequence a recipe calls. Emits SequenceStarted/SequenceFinished; the
    run-level pair (RunStarted/RunFinished) belongs to the Sequencer.

    It is also where the operator's sequence lines are written, because this is
    the only place that knows the step count, the aggregate verdict and the
    wall clock across both lists. Lines inside a called sequence are indented.

    Args:
        skip_reason: records every main step SKIP with this reason and still
            runs the teardown - a Sequence step marked `skip: true`.
    """
    with runtime.entering(sequence.name):
        indent = "  " * runtime.depth
        log.info("%sSequence '%s' started: %d steps.", indent, sequence.name, len(sequence.steps))
        log.debug(
            "Sequence '%s' (%s) has %d steps and %d teardown steps.",
            sequence.name,
            runtime.group_path,
            len(sequence.steps),
            len(sequence.teardown_steps),
        )
        began = time.perf_counter()
        runtime.emit(SequenceStarted(sequence_name=sequence.name))
        step_results: list[StepResult] = []
        try:
            # Inside a teardown list everything runs to the end, however deep.
            step_results.extend(
                Step.run_steps(
                    runtime,
                    sequence.steps,
                    run_to_end=runtime.in_teardown,
                    skip_reason=skip_reason,
                )
            )
        finally:
            # The run's main steps are over only when its first sequence's are:
            # a Pause pressed during a called sequence's last step still holds
            # before the next step of the sequence that called it.
            if runtime.depth == 0:
                runtime.drop_pending_pause()
            outer_in_teardown = runtime.in_teardown
            runtime.in_teardown = True
            try:
                step_results.extend(
                    Step.run_steps(
                        runtime, sequence.teardown_steps, run_to_end=True, phase="Teardown step"
                    )
                )
            finally:
                runtime.in_teardown = outer_in_teardown

        result = StepResult.evaluate_multiple_step_results(step_results)
        log.info(
            "%sSequence '%s' finished: %s - %s, %.1f s.",
            indent,
            sequence.name,
            result.name,
            describe_counts(count_verdicts(real_step_results(step_results))),
            time.perf_counter() - began,
        )
        runtime.emit(SequenceFinished(sequence_name=sequence.name, result=result))
    return result, step_results


def run_teardown(runtime: Runtime, sequence: "Sequence") -> tuple[ResultType, list[StepResult]]:
    """
    Run only the teardown steps of a run's first sequence - the end of an engineering run.

    An engineering run runs its main steps pass by pass and its teardown once,
    when the run is closed; this is that once. Every teardown step runs,
    whatever the passes left out, straight through like any teardown list:
    no hold, no stop, no halt. Emits SequenceStarted/SequenceFinished, so the
    rows carry the sequence's name.
    """
    with runtime.entering(sequence.name):
        log.info(
            "Sequence '%s' teardown started: %d steps.", sequence.name, len(sequence.teardown_steps)
        )
        began = time.perf_counter()
        runtime.emit(SequenceStarted(sequence_name=sequence.name))
        outer_in_teardown = runtime.in_teardown
        runtime.in_teardown = True
        try:
            step_results = Step.run_steps(
                runtime, sequence.teardown_steps, run_to_end=True, phase="Teardown step"
            )
        finally:
            runtime.in_teardown = outer_in_teardown
        result = StepResult.evaluate_multiple_step_results(step_results)
        log.info(
            "Sequence '%s' teardown finished: %s - %s, %.1f s.",
            sequence.name,
            result.name,
            describe_counts(count_verdicts(real_step_results(step_results))),
            time.perf_counter() - began,
        )
        runtime.emit(SequenceFinished(sequence_name=sequence.name, result=result))
    return result, step_results
