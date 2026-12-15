# SPDX-FileCopyrightText: 2025 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
Unit tests for the Step module (src/pypts/step/).

The layer under test is the execution unit: the base Step lifecycle
(resolve inputs -> _step() -> judge outputs -> StepResult), the Runtime it
runs against, the registry that replaced the old eval() factory, and the
ported step types. Everything here drives the code with a bare Runtime() -
no queues, no Sequencer, no threads - because "steps are testable
stand-alone" is a spec requirement, not a convenience. That extends to the
step type that blocks on a person: UserInteractionStep asks through
Runtime.ask, so a test hands it a callable that answers.
"""

import logging
import uuid
from pathlib import Path

import numpy
import pytest

from pypts.messages.common_messages import ResultType, StepOutcome
from pypts.messages.run_events import (
    SequenceFinished,
    SequenceStarted,
    StepExecuted,
    StepFinished,
    StepStarted,
    UserPathRequest,
)
from pypts.recipe.recipe import Sequence
from pypts.step.python_module_step import (
    PythonModuleStep,
    find_module_file,
    module_method_problem,
)
from pypts.step.registry import STEP_TYPES, build_step
from pypts.step.runtime import Runtime
from pypts.step.sequence_step import SequenceStep
from pypts.step.step import (
    MAX_LISTED_ITEMS,
    MAX_VALUE_CHARS,
    Step,
    StepResult,
    build_fail_reason,
    count_verdicts,
    describe_expectation,
    describe_failed_check,
    real_step_results,
    render_value,
    run_sequence,
    run_teardown,
)
from pypts.step.user_interaction_step import UserInteractionStep
from pypts.step.user_loading_step import UserLoadingStep
from pypts.step.user_write_step import UserWriteStep
from pypts.step.wait_step import WaitStep


class ReturnsDict(Step):
    """A minimal concrete step: returns whatever it was told to."""

    def __init__(self, payload=None, **kwargs):
        super().__init__(**kwargs)
        self.payload = payload

    def _step(self, runtime, step_input):
        return self.payload


class Raises(Step):
    """A step whose work fails - the ERROR path."""

    def _step(self, runtime, step_input):
        raise RuntimeError("the hardware is on fire")


class RaisesMultiline(Step):
    """A step whose exception message spans lines, as a driver's often does."""

    def _step(self, runtime, step_input):
        raise ValueError("the instrument did not answer\nGPIB timeout after 5 s")


class Notes(Step):
    """A step that records its own name, so a test can assert on ordering."""

    def __init__(self, ran, **kwargs):
        super().__init__(**kwargs)
        self.ran = ran

    def _step(self, runtime, step_input):
        self.ran.append(self.name)
        return {}


class FakeSequence:
    """The attributes run_sequence() and SequenceStep read off a Sequence, and nothing else."""

    def __init__(self, name="Main", steps=(), teardown_steps=(), description=""):
        self.name = name
        self.description = description
        self.steps = list(steps)
        self.teardown_steps = list(teardown_steps)


# --------------------------------------------------------------------------
# The registry - the eval() replacement
# --------------------------------------------------------------------------


def test_step_type_is_resolved_without_eval():
    """old_code builds steps with eval() over the steptype string.

    That is arbitrary code execution driven by a recipe file. The registry
    is a plain dict lookup: nothing a recipe writes is ever executed.
    """
    step = build_step({"steptype": "Wait", "step_name": "pause", "wait_time": "0"})
    assert isinstance(step, WaitStep)
    assert step.name == "pause"


def test_steptype_matching_is_case_insensitive():
    """The old factory lower-cased eight of ten types and forgot the SSH two."""
    step = build_step({"steptype": "wait", "step_name": "pause", "wait_time": "0"})
    assert isinstance(step, WaitStep)


def test_build_step_does_not_mutate_the_callers_dict():
    """The old factory removed "steptype" from the YAML-loaded dict in place."""
    step_data = {"steptype": "Wait", "step_name": "pause", "wait_time": "0"}
    build_step(step_data)
    assert step_data == {"steptype": "Wait", "step_name": "pause", "wait_time": "0"}


def test_unknown_steptype_raises_a_clear_error_listing_available_types():
    with pytest.raises(ValueError, match="PythonModulStep") as excinfo:
        build_step({"steptype": "PythonModulStep", "step_name": "typo"})
    assert "pythonmodule" in str(excinfo.value)


def test_the_rules_and_the_registry_agree_on_the_steptypes():
    """recipe_schema.py is the one source for what each type requires; the registry is
    the one source for what *runs*. They must name the same types."""
    from pypts.recipe.recipe_schema import STEP_TYPE_REQUIRED

    assert set(STEP_TYPE_REQUIRED) == set(STEP_TYPES)


# --------------------------------------------------------------------------
# Step identity
# --------------------------------------------------------------------------


def test_step_ids_are_stable_and_unique():
    """An explicit id survives; absent ids never collide."""
    fixed = "12345678-1234-5678-1234-567812345678"
    with_id = ReturnsDict(step_name="a", id=fixed)
    assert with_id.id == uuid.UUID(fixed)

    one = ReturnsDict(step_name="b")
    two = ReturnsDict(step_name="c")
    assert one.id != two.id


def test_mappings_are_not_shared_between_steps():
    """The old base had mutable-default mappings - one dict for every step (F12)."""
    one = ReturnsDict(step_name="a")
    two = ReturnsDict(step_name="b")
    one.outputs["__result"] = {"type": "pass"}
    assert two.outputs == {}


# --------------------------------------------------------------------------
# process_inputs
# --------------------------------------------------------------------------


def test_inputs_resolve_literals_and_globals():
    runtime = Runtime(globals={"limit": 9, "target": 45})
    step = ReturnsDict(
        step_name="resolve",
        inputs={
            "value": "3",
            "target": {"type": "global", "global_name": "target"},
            "limit": {"type": "global", "global_name": "limit"},
        },
    )
    assert step.process_inputs(runtime) == {"value": "3", "target": 45, "limit": 9}


def test_a_mapping_input_without_a_type_is_refused():
    """There is no default and no `direct` type any more: a mapping is a
    configuration and says so, and a literal is written as itself. The old
    `{value: 3}` spelling is one of the two ways to get here."""
    step = ReturnsDict(step_name="untyped", inputs={"wait_time": {"value": "3"}})
    with pytest.raises(ValueError, match="written as itself"):
        step.process_inputs(Runtime())


def test_an_unknown_input_type_is_refused():
    """The old code silently left the raw config dict in place."""
    step = ReturnsDict(step_name="bad", inputs={"x": {"type": "telepathy"}})
    with pytest.raises(ValueError, match="telepathy"):
        step.process_inputs(Runtime())


# --------------------------------------------------------------------------
# process_outputs
# --------------------------------------------------------------------------


def judge(outputs, step_output, runtime=None):
    """Run one process_outputs() call with the least ceremony possible."""
    step = ReturnsDict(step_name="judge", outputs=outputs)
    return step.process_outputs(runtime if runtime is not None else Runtime(), step_output)


def test_an_empty_outputs_judges_done():
    assert judge({}, {}) is ResultType.DONE


def test_passfail_equals_and_range_verdicts():
    assert judge({"ok": {"type": "passfail"}}, {"ok": True}) is ResultType.PASS
    assert judge({"ok": {"type": "passfail"}}, {"ok": False}) is ResultType.FAIL
    assert judge({"v": {"type": "equals", "value": "yes"}}, {"v": "yes"}) is ResultType.PASS
    assert judge({"v": {"type": "equals", "value": "yes"}}, {"v": "no"}) is ResultType.FAIL
    assert judge({"v": {"type": "range", "min": "10", "max": "20"}}, {"v": "15"}) is ResultType.PASS
    assert judge({"v": {"type": "range", "min": "10", "max": "20"}}, {"v": "25"}) is ResultType.FAIL


@pytest.mark.parametrize(
    ("value", "verdict"),
    [
        (True, ResultType.PASS),
        (False, ResultType.FAIL),
        (numpy.True_, ResultType.PASS),
        (numpy.False_, ResultType.FAIL),
    ],
)
def test_passfail_judges_a_python_or_numpy_bool(value, verdict):
    """`numpy.array(...).mean() > 4.9` is a numpy bool, not a Python one."""
    assert judge({"ok": {"type": "passfail"}}, {"ok": value}) is verdict


@pytest.mark.parametrize("value", ["FAIL", "False", "0", "", 0, 1, None, [False]])
def test_passfail_refuses_what_is_not_a_bool(value):
    """bool("FAIL") is True: a returned "FAIL" used to judge PASS."""
    with pytest.raises(ValueError, match="needs True or False"):
        judge({"ok": {"type": "passfail"}}, {"ok": value})


def test_pass_is_done_whatever_came_back():
    """`pass` says this output is not a measurement. It replaced
    `passthrough`, which propagated a ResultType the step returned - a shape
    only the dropped structural step types ever produced."""
    assert judge({"r": {"type": "pass"}}, {"r": ResultType.FAIL}) is ResultType.DONE
    assert judge({"r": {"type": "pass"}}, {"r": "anything at all"}) is ResultType.DONE


def test_a_global_entry_stores_without_judging():
    runtime = Runtime(globals={})
    mapping = {"b": {"type": "global", "global_name": "kept_global"}}
    assert judge(mapping, {"b": 2}, runtime) is ResultType.DONE
    assert runtime.get_global("kept_global") == 2


def test_one_failing_check_fails_the_step():
    """F6: every judging entry must pass - order does not matter."""
    mapping = {
        "first": {"type": "passfail"},
        "second": {"type": "passfail"},
    }
    assert judge(mapping, {"first": False, "second": True}) is ResultType.FAIL
    assert judge(mapping, {"first": True, "second": False}) is ResultType.FAIL
    assert judge(mapping, {"first": True, "second": True}) is ResultType.PASS


def test_a_recorded_value_does_not_reset_a_judged_verdict():
    """A `pass` entry after a check used to turn its PASS or FAIL into DONE."""
    mapping = {
        "speed": {"type": "range", "min": "0", "max": "200"},
        "direction": {"type": "pass"},
    }
    assert judge(mapping, {"speed": 10, "direction": 90}) is ResultType.PASS
    assert judge(mapping, {"speed": 999, "direction": 90}) is ResultType.FAIL


def test_an_unknown_output_type_is_refused():
    with pytest.raises(ValueError, match="telepathy"):
        judge({"x": {"type": "telepathy"}}, {"x": 1})


# --------------------------------------------------------------------------
# Why a step says FAIL
# --------------------------------------------------------------------------


def test_a_failed_check_says_what_was_measured_and_what_was_expected():
    """The three judging types each explain themselves in the operator's words."""
    assert describe_failed_check(
        "voltage", {"type": "range", "min": "4.9", "max": "5.1"}, 4.2
    ) == "voltage = 4.2, expected between 4.9 and 5.1"
    assert describe_failed_check("led_on", {"type": "passfail"}, False) == (
        "led_on = False, expected a pass"
    )
    assert describe_failed_check(
        "serial", {"type": "equals", "value": "XYZ"}, "ABC"
    ) == "serial = 'ABC', expected 'XYZ'"


def test_a_string_value_is_quoted_so_whitespace_is_visible():
    """'ABC ' and 'ABC' are a support call apart; unquoted they look identical."""
    assert render_value("ABC ") == "'ABC '"
    assert render_value("") == "''"
    assert render_value(4.2) == "4.2"


def test_a_huge_value_is_truncated():
    """A step may return 40 kB. The log, a tooltip and a CSV cell are not
    improved by carrying it."""
    rendered = render_value("x" * 500)
    assert len(rendered) == MAX_VALUE_CHARS
    # Quoted at both ends. The closing quote is what tells the reader the value
    # was a string that was cut rather than a number that was; quoting before
    # truncating used to eat it.
    assert rendered.startswith("'")
    assert rendered.endswith("...'")

    plain = render_value(10**500)
    assert len(plain) == MAX_VALUE_CHARS
    assert plain.endswith("...")


def test_the_reason_carries_the_failing_check_then_the_inputs_and_outputs():
    reason = build_fail_reason(
        ["voltage = 4.2, expected between 4.9 and 5.1"],
        {"channel": 1},
        {"voltage": 4.2, "temperature": 31.5},
    )
    assert reason == (
        "voltage = 4.2, expected between 4.9 and 5.1; "
        "inputs: channel = 1; "
        "outputs: voltage = 4.2, temperature = 31.5."
    )


def test_a_reason_stops_listing_values_and_counts_the_rest():
    """MAX_VALUE_CHARS bounds one value; nothing bounded the count, so a step
    with two hundred outputs produced a ten-kilobyte INFO line, tooltip and CSV
    cell."""
    outputs = {f"o{number}": number for number in range(200)}

    reason = build_fail_reason(["o0 = 0, expected a pass"], {}, outputs)

    assert f"and {200 - MAX_LISTED_ITEMS} more" in reason
    assert "o7 = 7" in reason
    assert "o8 = 8" not in reason
    assert len(reason) < 1000


def test_the_failing_checks_are_capped_the_same_way():
    failures = [f"o{number} = 0, expected a pass" for number in range(50)]

    reason = build_fail_reason(failures, {}, {})

    assert f"and {50 - MAX_LISTED_ITEMS} more" in reason


def test_a_step_with_no_inputs_says_nothing_about_them():
    reason = build_fail_reason(["v = 1, expected a pass"], {}, {"v": 1})
    assert reason == "v = 1, expected a pass; outputs: v = 1."


def test_a_failing_step_records_the_reason_on_its_result():
    """End to end through run(): the reason is on error_info, so it reaches the
    step table's tooltip, the CLI's step line and the report's CSV as well as
    the log."""
    step = ReturnsDict(
        step_name="read_voltage",
        payload={"voltage": 4.2},
        inputs={"channel": 1},
        outputs={"voltage": {"type": "range", "min": "4.9", "max": "5.1"}},
    )

    result = step.run(Runtime())

    assert result.result is ResultType.FAIL
    assert result.error_info == (
        "voltage = 4.2, expected between 4.9 and 5.1; "
        "inputs: channel = 1; outputs: voltage = 4.2."
    )
    # to_outcome() is the projection the frontend and the Report receive.
    assert result.to_outcome().error_info == result.error_info


def test_a_passing_step_records_no_reason():
    """A reason beside a PASS would contradict it."""
    step = ReturnsDict(
        step_name="ok", payload={"v": 5.0},
        outputs={"v": {"type": "range", "min": "4.9", "max": "5.1"}},
    )

    result = step.run(Runtime())

    assert result.result is ResultType.PASS
    assert result.error_info == ""


def test_a_failing_check_before_a_passing_one_fails_with_its_reason():
    step = ReturnsDict(
        step_name="mixed",
        payload={"first": False, "second": True},
        outputs={"first": {"type": "passfail"}, "second": {"type": "passfail"}},
    )

    result = step.run(Runtime())

    assert result.result is ResultType.FAIL
    assert "first = False, expected a pass" in result.error_info


def test_process_outputs_collects_every_failing_check():
    failures = []
    step = ReturnsDict(
        step_name="mixed",
        outputs={"first": {"type": "passfail"}, "second": {"type": "passfail"}},
    )

    verdict = step.process_outputs(Runtime(), {"first": False, "second": False}, failures)

    assert verdict is ResultType.FAIL
    assert failures == [
        "first = False, expected a pass",
        "second = False, expected a pass",
    ]


# --------------------------------------------------------------------------
# The run() lifecycle
# --------------------------------------------------------------------------


def test_a_step_run_produces_a_result_and_both_events():
    events = []
    runtime = Runtime(emit=events.append)
    step = ReturnsDict(
        step_name="works", payload={"ok": True}, outputs={"ok": {"type": "passfail"}}
    )

    result = step.run(runtime)

    assert result.result is ResultType.PASS
    assert result.outputs == {"ok": True}
    # The rich StepExecuted for the Report follows; its own test is below.
    assert events[:2] == [
        StepStarted(step_id=step.id, step_name="works"),
        StepFinished(outcome=result.to_outcome()),
    ]


def test_a_step_run_emits_the_rich_record_for_the_report():
    """StepExecuted carries what the CSV needs: type, data, and timing.

    Emitted last, after StepFinished - the frontend's flat event is not held
    up by the record keeping.
    """
    events = []
    runtime = Runtime(emit=events.append)
    step = WaitStep(step_name="pause", wait_time="0.05")

    result = step.run(runtime)

    executed = [event for event in events if isinstance(event, StepExecuted)]
    assert len(executed) == 1
    record = executed[0]
    assert events[-1] is record
    assert record.outcome == result.to_outcome()
    assert record.step_type == "WaitStep"
    # A WaitStep has no inputs - wait_time sits on the step itself -
    # so its resolved inputs are legitimately empty.
    assert record.inputs == result.inputs == {}
    assert record.outputs == result.outputs
    assert record.duration_s >= 0.05
    assert record.started_at > 0


def test_the_rich_record_carries_the_resolved_inputs_and_outputs():
    events = []
    runtime = Runtime(emit=events.append)
    step = ReturnsDict(
        step_name="works",
        payload={"ok": True},
        inputs={"limit": "9"},
        outputs={"ok": {"type": "passfail"}},
    )

    step.run(runtime)

    record = events[-1]
    assert isinstance(record, StepExecuted)
    assert record.inputs == {"limit": "9"}
    assert record.outputs == {"ok": True}


def test_a_non_dict_return_is_wrapped_and_none_becomes_empty():
    wrapped = ReturnsDict(step_name="scalar", payload=42).run(Runtime())
    assert wrapped.outputs == {"output": 42}
    empty = ReturnsDict(step_name="nothing", payload=None).run(Runtime())
    assert empty.outputs == {}


def test_step_result_captures_errors_with_traceback():
    result = Raises(step_name="burns").run(Runtime())
    assert result.result is ResultType.ERROR
    assert "the hardware is on fire" in result.error_info
    assert "Traceback" in result.error_info


def test_a_failing_assert_is_the_dut_failing_the_check_not_a_software_fault():
    """assert in test code is the author's own pass/fail check (decision
    2026-10-16): a failing one is FAIL with the assert's message as the
    reason, never ERROR - a bad DUT must not read as a broken test setup."""

    class Asserts(Step):
        def _step(self, runtime, step_input):
            voltage = 4.2
            assert 4.9 <= voltage <= 5.1, "voltage 4.2 is not between 4.9 and 5.1"

    result = Asserts(step_name="check_rail", inputs={"channel": 2}).run(Runtime())

    assert result.result is ResultType.FAIL
    assert "voltage 4.2 is not between 4.9 and 5.1" in result.error_info
    # A FAIL reason, not an error: no traceback, no operator ERROR line.
    assert "Traceback" not in result.error_info
    assert result.error_summary == ""
    # The reason keeps the inputs, as any FAIL reason does.
    assert "channel = 2" in result.error_info


def test_a_bare_assert_still_gives_the_fail_a_reason():
    class Asserts(Step):
        def _step(self, runtime, step_input):
            voltage = 4.2
            assert voltage >= 4.9

    result = Asserts(step_name="check_rail").run(Runtime())

    assert result.result is ResultType.FAIL
    assert "assert" in result.error_info


def test_a_skipped_step_is_not_executed():
    step = Raises(step_name="never", skip=True)
    result = step.run(Runtime())
    assert result.result is ResultType.SKIP
    assert result.error_info == ""


def test_a_step_outcome_is_the_pickle_safe_projection():
    result = ReturnsDict(step_name="works", payload=None).run(Runtime())
    outcome = result.to_outcome()
    assert outcome == StepOutcome(
        step_id=result.step.id, step_name="works", result=ResultType.DONE, error_info=""
    )


def test_a_passing_step_outcome_carries_its_values_as_text():
    """M-3: the values reach the frontends on every verdict, not only in a FAIL reason."""
    step = ReturnsDict(
        step_name="Measure voltage",
        payload={"voltage": 12.1, "label": "ch1"},
        inputs={"channel": 1},
        outputs={"voltage": {"type": "range", "min": "11", "max": "13"}},
    )

    outcome = step.run(Runtime()).to_outcome()

    assert outcome.result is ResultType.PASS
    assert outcome.inputs == (("channel", "1"),)
    # Every returned value, declared or not; strings quoted as in a FAIL reason.
    assert outcome.outputs == (("voltage", "12.1"), ("label", "'ch1'"))
    assert outcome.expectations == (("voltage", "range 11 .. 13"),)


def test_an_outcome_value_is_text_even_when_the_step_returned_an_object():
    class Handle:
        def __str__(self):
            return "DMM on COM3"

    step = ReturnsDict(step_name="connect", payload={"dmm": Handle()})

    outcome = step.run(Runtime()).to_outcome()

    assert outcome.outputs == (("dmm", "DMM on COM3"),)


@pytest.mark.parametrize(
    ("config", "text"),
    [
        ({"type": "range", "min": "11", "max": "13"}, "range 11 .. 13"),
        ({"type": "equals", "value": 5}, "equals 5"),
        ({"type": "equals", "value": "Yes"}, "equals 'Yes'"),
        ({"type": "passfail"}, "must pass"),
        ({"type": "global", "global_name": "serial_number"}, "stored as global serial_number"),
        ({"type": "pass"}, "not judged"),
        ({"type": "nonsense"}, ""),
        ("not a mapping", ""),
    ],
)
def test_describe_expectation_says_what_an_output_is_checked_against(config, text):
    assert describe_expectation(config) == text


def test_steps_are_testable_standalone_with_a_fake_context():
    """"Tests executable stand-alone" is an explicit requirement in the spec."""
    step = WaitStep(step_name="pause", wait_time="0")
    result = step.run(Runtime())
    assert result.result is ResultType.DONE


def test_a_negative_wait_time_is_an_error():
    step = WaitStep(step_name="pause", wait_time="-1")
    result = step.run(Runtime())
    assert result.result is ResultType.ERROR


# --------------------------------------------------------------------------
# A judging failure is this step's ERROR, never an escape from run()
# --------------------------------------------------------------------------


def test_a_declared_output_the_step_never_returned_is_a_step_error():
    """A typo in the recipe used to raise KeyError straight out of run(). It is
    an ERROR on this step, and the message says whose fault it is."""
    step = ReturnsDict(
        step_name="read_voltage",
        payload={"volts": 4.2},
        outputs={"voltage": {"type": "range", "min": "4.9", "max": "5.1"}},
    )

    result = step.run(Runtime())

    assert result.result is ResultType.ERROR
    assert "voltage" in result.error_summary
    assert "did not return it" in result.error_summary
    # ...and it names what the step did return, which is where the typo shows.
    assert "volts" in result.error_summary


def test_a_passfail_value_that_is_not_a_bool_is_a_step_error():
    """Not FAIL: the test code returned something passfail cannot judge."""
    step = ReturnsDict(
        step_name="check_led",
        payload={"led_on": "FAIL"},
        outputs={"led_on": {"type": "passfail"}},
    )

    result = step.run(Runtime())

    assert result.result is ResultType.ERROR
    assert "led_on" in result.error_summary
    assert "'FAIL' (str)" in result.error_summary


def test_a_step_that_returned_nothing_at_all_says_so():
    step = ReturnsDict(
        step_name="silent", payload=None, outputs={"voltage": {"type": "passfail"}}
    )

    result = step.run(Runtime())

    assert result.result is ResultType.ERROR
    assert "returned: nothing" in result.error_summary


def test_a_range_check_over_something_that_is_not_a_number_is_a_step_error():
    """float('n/a') raises where the judging runs, not where the step does."""
    step = ReturnsDict(
        step_name="read_voltage",
        payload={"voltage": "n/a"},
        outputs={"voltage": {"type": "range", "min": "4.9", "max": "5.1"}},
    )

    result = step.run(Runtime())

    assert result.result is ResultType.ERROR
    assert "ValueError" in result.error_summary


def test_an_unknown_output_type_reaches_the_operator_as_a_step_error():
    """process_outputs() raises it; run() has to turn it into a result."""
    step = ReturnsDict(
        step_name="odd", payload={"x": 1}, outputs={"x": {"type": "telepathy"}}
    )

    assert step.run(Runtime()).result is ResultType.ERROR


def test_a_judging_failure_does_not_abandon_the_rest_of_the_sequence():
    """The whole point of the fix. An exception out of the judging unwound
    run_steps() and run_sequence() up to the Sequencer, so SequenceFinished
    never fired and every later step was dropped without even a SKIP row."""
    ran = []
    typo = ReturnsDict(
        step_name="typo", payload={"volts": 4.2}, outputs={"voltage": {"type": "passfail"}}
    )
    after = Notes(step_name="after", ran=ran)

    results = Step.run_steps(Runtime(), [typo, after])

    assert [result.result for result in results] == [ResultType.ERROR, ResultType.DONE]
    assert ran == ["after"]


def test_an_errored_step_keeps_the_outputs_it_had_already_produced():
    """Judging can fail after the measurement was taken, and the measurement is
    exactly what explains the failure."""
    step = ReturnsDict(
        step_name="half_judged",
        payload={"voltage": 4.2, "temperature": "n/a"},
        outputs={
            "voltage": {"type": "range", "min": "4.9", "max": "5.1"},
            "temperature": {"type": "range", "min": "10", "max": "40"},
        },
    )

    result = step.run(Runtime())

    assert result.result is ResultType.ERROR
    assert result.outputs == {"voltage": 4.2, "temperature": "n/a"}


def test_a_step_whose_own_work_raised_has_no_outputs_to_keep():
    assert Raises(step_name="burns").run(Runtime()).outputs == {}


def test_the_error_line_keeps_the_exception_type_and_the_whole_message():
    """The operator's line came off the end of the formatted traceback, so a
    message spanning lines lost its type and everything above the last line."""
    result = RaisesMultiline(step_name="gpib").run(Runtime())

    assert result.result is ResultType.ERROR
    assert result.error_summary == (
        "ValueError: the instrument did not answer; GPIB timeout after 5 s"
    )
    # The stack itself is still there, for DEBUG and for the report.
    assert "Traceback" in result.error_info


# --------------------------------------------------------------------------
# run_steps - the sequence-body policy
# --------------------------------------------------------------------------


def test_run_steps_runs_in_order():
    ran = []
    steps = [
        Notes(ran, step_name="one"),
        Notes(ran, step_name="two"),
        Notes(ran, step_name="three"),
    ]
    results = Step.run_steps(Runtime(), steps)
    assert ran == ["one", "two", "three"]
    assert len(results) == 3


def fails(step_name="fails", **kwargs):
    """A step that comes back FAIL - a failed measurement, not an exception."""
    return ReturnsDict(
        step_name=step_name,
        payload={"ok": False},
        outputs={"ok": {"type": "passfail"}},
        **kwargs,
    )


def test_an_error_does_not_stop_the_remaining_steps():
    """The continue_on_error: True default (step.md 3.1): one bad step is
    recorded and the sequence carries on, rather than deciding for the rest."""
    steps = [Raises(step_name="fails"), ReturnsDict(step_name="runs anyway", payload={})]
    results = Step.run_steps(Runtime(), steps)
    assert [r.result for r in results] == [ResultType.ERROR, ResultType.DONE]


def test_a_fail_does_not_stop_the_remaining_steps_either():
    """A failed measurement never halts anything by itself - a failing DUT is
    still fully characterised. Only continue_on_error: false changes that."""
    ran = []
    results = Step.run_steps(Runtime(), [fails(), Notes(ran, step_name="two")])
    assert ran == ["two"]
    assert [r.result for r in results] == [ResultType.FAIL, ResultType.DONE]


def test_continue_on_error_false_halts_the_run_on_an_error():
    """"Except this one": the step says so, and the sequence ends there."""
    ran = []
    steps = [
        Raises(step_name="critical", continue_on_error=False),
        Notes(ran, step_name="two"),
        Notes(ran, step_name="three"),
    ]
    results = Step.run_steps(Runtime(), steps)

    assert ran == []
    assert [r.result for r in results] == [ResultType.ERROR, ResultType.SKIP, ResultType.SKIP]


def test_continue_on_error_false_halts_the_run_on_a_fail_too():
    """The decision this change took on F7: with the flag off, either verdict
    halts. The old engine stopped on ERROR only."""
    ran = []
    steps = [fails(step_name="critical", continue_on_error=False), Notes(ran, step_name="two")]
    results = Step.run_steps(Runtime(), steps)

    assert ran == []
    assert [r.result for r in results] == [ResultType.FAIL, ResultType.SKIP]


def test_a_halted_run_says_why_every_remaining_step_was_skipped():
    """The reason rides on the StepOutcome, so the operator reads it in the
    step table's tooltip and in the CSV instead of wondering."""
    steps = [Raises(step_name="critical", continue_on_error=False), Notes([], step_name="two")]
    results = Step.run_steps(Runtime(), steps)
    assert "stopped at step 'critical'" in results[1].error_info


def test_continue_on_error_false_halts_nothing_when_the_step_is_fine():
    """The flag is about ERROR and FAIL. A PASS, a DONE and an author-written
    skip: true all carry on."""
    ran = []
    steps = [
        ReturnsDict(
            step_name="passes",
            payload={"ok": True},
            outputs={"ok": {"type": "passfail"}},
            continue_on_error=False,
        ),
        ReturnsDict(step_name="done", payload={}, continue_on_error=False),
        Notes(ran, step_name="skipped", skip=True, continue_on_error=False),
        Notes(ran, step_name="last"),
    ]
    results = Step.run_steps(Runtime(), steps)

    assert ran == ["last"]
    assert [r.result for r in results] == [
        ResultType.PASS,
        ResultType.DONE,
        ResultType.SKIP,
        ResultType.DONE,
    ]


def test_a_stop_still_ends_a_run_even_though_an_error_does_not():
    """The two are separate branches: continuing past ERROR must not make the
    loop deaf to the operator's Stop. The unrun step is recorded, not dropped."""
    ran = []
    stop_after_first = iter([False, True])
    runtime = Runtime(should_stop=lambda: next(stop_after_first))
    results = Step.run_steps(runtime, [Raises(step_name="fails"), Notes(ran, step_name="two")])
    assert ran == []
    assert [r.result for r in results] == [ResultType.ERROR, ResultType.SKIP]


def test_a_stop_request_is_honoured_between_steps():
    ran = []
    stop_after_first = iter([False, True])
    runtime = Runtime(should_stop=lambda: next(stop_after_first))
    results = Step.run_steps(runtime, [Notes(ran, step_name="one"), Notes(ran, step_name="two")])
    assert ran == ["one"]
    assert [r.result for r in results] == [ResultType.DONE, ResultType.SKIP]
    assert "stopped by the operator" in results[1].error_info


def test_every_step_settles_a_row_however_the_list_ended():
    """The point of recording the remainder rather than dropping it: a frontend
    pre-fills one row per step, so every step must emit its events or a row
    stays pending forever."""
    events = []
    runtime = Runtime(emit=events.append)
    steps = [Raises(step_name="critical", continue_on_error=False), Notes([], step_name="two")]
    Step.run_steps(runtime, steps)

    finished = [event for event in events if isinstance(event, StepFinished)]
    assert [event.outcome.step_name for event in finished] == ["critical", "two"]
    assert [event.outcome.result for event in finished] == [ResultType.ERROR, ResultType.SKIP]


def test_teardown_ignores_a_stop_request():
    """Teardown must run after an abort - it returns the bench to a known state."""
    ran = []
    runtime = Runtime(should_stop=lambda: True)
    Step.run_steps(runtime, [Notes(ran, step_name="cleanup")], run_to_end=True)
    assert ran == ["cleanup"]


def test_teardown_ignores_continue_on_error_too():
    """One failing cleanup step must not skip the rest of the cleanup - that is
    the opposite of what teardown is for."""
    ran = []
    steps = [
        Raises(step_name="bad cleanup", continue_on_error=False),
        Notes(ran, step_name="cleanup"),
    ]
    results = Step.run_steps(Runtime(), steps, run_to_end=True)
    assert ran == ["cleanup"]
    assert [r.result for r in results] == [ResultType.ERROR, ResultType.DONE]


def test_every_main_step_is_offered_to_the_pause_hold_before_it_runs():
    """The hold point is the boundary *before* a step, with the same numbers
    the operator's "Step 2/2 'two'" line uses - which is what lets RunPaused
    say where the run is held."""
    happened = []

    def hold(step_name, position, total):
        happened.append(("hold", step_name, position, total))

    runtime = Runtime(hold_if_paused=hold)
    Step.run_steps(runtime, [Notes(happened, step_name="one"), Notes(happened, step_name="two")])

    assert happened == [("hold", "one", 1, 2), "one", ("hold", "two", 2, 2), "two"]


def test_teardown_is_never_held():
    """Cleanup returns the bench to a known state; a Pause must not leave it
    half done."""
    holds = []
    runtime = Runtime(hold_if_paused=lambda step_name, position, total: holds.append(step_name))
    Step.run_steps(runtime, [Notes([], step_name="cleanup")], run_to_end=True)
    assert holds == []


def test_a_step_that_is_only_recorded_skip_is_not_held_before():
    """Once a halt has decided the rest of the list, there is no step left to
    pause before - the remaining rows are bookkeeping, not work."""
    holds = []
    runtime = Runtime(hold_if_paused=lambda step_name, position, total: holds.append(step_name))
    steps = [
        Raises(step_name="critical", continue_on_error=False),
        Notes([], step_name="two"),
        Notes([], step_name="three"),
    ]
    Step.run_steps(runtime, steps)
    assert holds == ["critical"]


def test_a_stop_that_ends_a_hold_skips_the_step_it_was_held_before():
    """The hold is asked before the stop check, so a Stop pressed while the
    run is held lands at once instead of letting one more step run."""
    ran = []
    stopped = {"value": False}

    def hold(step_name, position, total):
        if step_name == "two":
            stopped["value"] = True

    runtime = Runtime(hold_if_paused=hold, should_stop=lambda: stopped["value"])
    steps = [
        Notes(ran, step_name="one"),
        Notes(ran, step_name="two"),
        Notes(ran, step_name="three"),
    ]
    results = Step.run_steps(runtime, steps)

    assert ran == ["one"]
    assert [r.result for r in results] == [ResultType.DONE, ResultType.SKIP, ResultType.SKIP]
    assert "stopped by the operator" in results[1].error_info


def test_a_bare_runtime_neither_holds_nor_drops_a_pause():
    """The fake context stays complete: both new seams are no-ops."""
    runtime = Runtime()
    assert runtime.hold_if_paused("step", 1, 1) is None
    assert runtime.drop_pending_pause() is None


# --------------------------------------------------------------------------
# run_sequence - one sequence, start to finish
# --------------------------------------------------------------------------


def test_run_sequence_reports_and_aggregates():
    events = []
    runtime = Runtime(emit=events.append)
    step = ReturnsDict(
        step_name="works", payload={"ok": True}, outputs={"ok": {"type": "passfail"}}
    )

    result, results = run_sequence(runtime, FakeSequence(steps=[step]))

    assert result is ResultType.PASS
    assert [r.result for r in results] == [ResultType.PASS]
    assert events[0] == SequenceStarted(sequence_name="Main")
    assert events[-1] == SequenceFinished(sequence_name="Main", result=ResultType.PASS)


def test_teardown_runs_even_when_a_step_errors():
    ran = []
    sequence = FakeSequence(
        steps=[Raises(step_name="fails")], teardown_steps=[Notes(ran, step_name="cleanup")]
    )
    result, results = run_sequence(Runtime(), sequence)

    assert ran == ["cleanup"]
    assert result is ResultType.ERROR
    assert len(results) == 2


def test_teardown_runs_after_a_step_halts_the_run():
    """A halt ends the *steps*, never the cleanup: teardown is the only block
    guaranteed to run, exactly as it is after an operator Stop."""
    ran = []
    sequence = FakeSequence(
        steps=[
            Raises(step_name="critical", continue_on_error=False),
            Notes(ran, step_name="never"),
        ],
        teardown_steps=[Notes(ran, step_name="cleanup")],
    )
    result, results = run_sequence(Runtime(), sequence)

    assert ran == ["cleanup"]
    assert result is ResultType.ERROR
    assert [r.result for r in results] == [ResultType.ERROR, ResultType.SKIP, ResultType.DONE]


def test_run_sequence_drops_a_pending_pause_between_the_steps_and_teardown():
    """Once, after the last main step and before the first teardown step: the
    only moment a Pause that found no step to hold before can lapse."""
    happened = []
    runtime = Runtime(drop_pending_pause=lambda: happened.append("drop"))
    sequence = FakeSequence(
        steps=[Notes(happened, step_name="one"), Notes(happened, step_name="two")],
        teardown_steps=[Notes(happened, step_name="cleanup")],
    )

    run_sequence(runtime, sequence)

    assert happened == ["one", "two", "drop", "cleanup"]


def test_an_empty_sequence_aggregates_to_skip():
    """evaluate_multiple_step_results starts at SKIP - nothing ran, nothing passed."""
    result, results = run_sequence(Runtime(), FakeSequence())
    assert result is ResultType.SKIP
    assert results == []
    assert StepResult.evaluate_multiple_step_results([]) is ResultType.SKIP


def test_a_sequence_writes_the_runs_globals_and_nothing_else():
    """There is one scope. A step storing a value writes the run's globals,
    which outlive the sequence on purpose - the per-sequence frame that used
    to exist was dropped."""
    sequence = FakeSequence(
        steps=[
            ReturnsDict(
                step_name="write",
                payload={"out": 1},
                outputs={"out": {"type": "global", "global_name": "counter"}},
            )
        ],
    )
    runtime = Runtime()
    run_sequence(runtime, sequence)
    assert runtime.globals == {"counter": 1}
    assert not hasattr(runtime, "local_stack")


class SeesTeardown(Step):
    """Records whether it ran inside a teardown list."""

    def __init__(self, seen, **kwargs):
        super().__init__(**kwargs)
        self.seen = seen

    def _step(self, runtime, step_input):
        self.seen.append((self.name, runtime.in_teardown))
        return {}


# --------------------------------------------------------------------------
# Nesting state - what a step list needs to know about where it runs
# --------------------------------------------------------------------------


def test_a_bare_runtime_is_inside_no_sequence():
    runtime = Runtime()
    assert runtime.group_path == ""
    assert runtime.depth == 0
    assert runtime.in_teardown is False
    assert runtime.halt_reason == ""


def test_entering_a_sequence_extends_the_path_and_the_depth():
    """The run's first sequence is depth 0; every sequence it calls is one deeper."""
    runtime = Runtime()
    with runtime.entering("Main"):
        assert (runtime.group_path, runtime.depth) == ("Main", 0)
        with runtime.entering("PowerCycle"):
            assert (runtime.group_path, runtime.depth) == ("Main/PowerCycle", 1)
        assert (runtime.group_path, runtime.depth) == ("Main", 0)
    assert (runtime.group_path, runtime.depth) == ("", 0)


def test_entering_restores_the_context_when_the_block_raises():
    runtime = Runtime()
    with pytest.raises(RuntimeError), runtime.entering("Main"):
        raise RuntimeError("boom")
    assert (runtime.group_path, runtime.depth) == ("", 0)


def test_a_step_record_says_which_sequence_it_ran_in():
    events = []
    runtime = Runtime(emit=events.append)
    sequence = FakeSequence(name="Main", steps=[ReturnsDict(step_name="one", payload={})])
    run_sequence(runtime, sequence)

    executed = [event for event in events if isinstance(event, StepExecuted)]
    assert executed[0].group_path == "Main"


def test_a_halt_is_seen_by_every_later_step_list_sharing_the_runtime():
    """A halt inside a group must end the run, not just the group's list."""
    ran = []
    runtime = Runtime()
    Step.run_steps(runtime, [Raises(step_name="critical", continue_on_error=False)])
    results = Step.run_steps(runtime, [Notes(ran, step_name="later")])

    assert ran == []
    assert results[0].result is ResultType.SKIP
    assert "stopped at step 'critical'" in results[0].error_info


def test_a_halt_never_reaches_a_teardown_list():
    ran = []
    runtime = Runtime()
    runtime.halt_reason = "Not run: the sequence stopped at step 'critical'."
    Step.run_steps(runtime, [Notes(ran, step_name="cleanup")], run_to_end=True)
    assert ran == ["cleanup"]


def test_a_skip_reason_given_up_front_records_every_step_skip():
    ran = []
    results = Step.run_steps(
        Runtime(),
        [Notes(ran, step_name="one"), Notes(ran, step_name="two")],
        skip_reason="Not run: because.",
    )
    assert ran == []
    assert [r.result for r in results] == [ResultType.SKIP, ResultType.SKIP]
    assert [r.error_info for r in results] == ["Not run: because.", "Not run: because."]


def test_teardown_state_is_set_while_teardown_runs_and_restored_after():
    seen = []
    runtime = Runtime()
    sequence = FakeSequence(
        steps=[SeesTeardown(seen, step_name="main")],
        teardown_steps=[SeesTeardown(seen, step_name="cleanup")],
    )
    run_sequence(runtime, sequence)

    assert seen == [("main", False), ("cleanup", True)]
    assert runtime.in_teardown is False


def test_a_sequence_run_inside_teardown_runs_to_the_end():
    """A group called from teardown inherits run-to-end: Stop does not skip it."""
    ran = []
    runtime = Runtime(should_stop=lambda: True)
    runtime.in_teardown = True
    run_sequence(runtime, FakeSequence(steps=[Notes(ran, step_name="inside teardown")]))
    assert ran == ["inside teardown"]


def test_only_the_runs_first_sequence_drops_a_pending_pause():
    """A pause pressed during a group's last step still holds before main's next step."""
    happened = []
    runtime = Runtime(drop_pending_pause=lambda: happened.append("drop"))
    inner = FakeSequence(name="Inner", steps=[Notes(happened, step_name="inner")])
    with runtime.entering("Main"):
        run_sequence(runtime, inner)
    assert happened == ["inner"]


def test_lines_inside_a_called_sequence_are_indented(caplog):
    runtime = Runtime()
    inner = FakeSequence(name="Inner", steps=[ReturnsDict(step_name="one", payload={})])
    with caplog.at_level(logging.INFO), runtime.entering("Main"):
        run_sequence(runtime, inner)
    messages = [record.getMessage() for record in caplog.records]

    assert "  Sequence 'Inner' started: 1 steps." in messages
    assert any(message.startswith("  Step 1/1 'one' DONE") for message in messages)
    assert any(message.startswith("  Sequence 'Inner' finished: DONE") for message in messages)


def test_real_step_results_of_plain_steps_are_the_steps_themselves():
    results = Step.run_steps(Runtime(), [Notes([], step_name="a"), Notes([], step_name="b")])
    assert real_step_results(results) == results


# --------------------------------------------------------------------------
# SequenceStep - a called sequence runs as one group
# --------------------------------------------------------------------------


def group(name, steps=(), teardown_steps=(), description="", **kwargs):
    """What the parser builds for one call: a SequenceStep over its own copy."""
    sequence = FakeSequence(
        name=name, steps=steps, teardown_steps=teardown_steps, description=description
    )
    return SequenceStep(sequence_name=name.lower(), sequence=sequence, **kwargs)


def test_a_sequence_step_is_named_after_the_sequence_and_borrows_its_description():
    step = group("PowerCycle", description="Off and on again.")
    assert step.name == "PowerCycle"
    assert step.description == "Off and on again."
    assert step.contains_steps is True


def test_a_description_on_the_call_wins_over_the_sequences():
    sequence = FakeSequence(name="PowerCycle", description="Off and on again.")
    step = SequenceStep(sequence_name="PowerCycle", sequence=sequence, description="Before cal.")
    assert step.description == "Before cal."


@pytest.mark.parametrize("key", ["outputs", "id"])
def test_a_sequence_step_refuses_the_keys_a_call_cannot_carry(key):
    with pytest.raises(TypeError):
        SequenceStep(sequence_name="G", sequence=FakeSequence(name="G"), **{key: "x"})


def test_the_registry_builds_a_sequence_step():
    step = build_step(
        {"steptype": "Sequence", "sequence_name": "g", "sequence": FakeSequence(name="G")}
    )
    assert isinstance(step, SequenceStep)
    assert step.name == "G"


def test_a_group_reports_as_one_row_around_its_own_steps():
    events = []
    runtime = Runtime(emit=events.append)
    step = group(
        "G",
        steps=[ReturnsDict(step_name="inner", payload={})],
        teardown_steps=[ReturnsDict(step_name="cleanup", payload={})],
    )
    Step.run_steps(runtime, [step])

    order = []
    for event in events:
        if isinstance(event, StepStarted):
            order.append(("started", event.step_name))
        elif isinstance(event, StepFinished):
            order.append(("finished", event.outcome.step_name))
    assert order == [
        ("started", "G"),
        ("started", "inner"),
        ("finished", "inner"),
        ("started", "cleanup"),
        ("finished", "cleanup"),
        ("finished", "G"),
    ]


def test_a_group_verdict_is_the_worst_of_its_steps_including_teardown():
    passes = ReturnsDict(
        step_name="ok", payload={"ok": True}, outputs={"ok": {"type": "passfail"}}
    )
    step = group("G", steps=[passes], teardown_steps=[Raises(step_name="bad cleanup")])
    results = Step.run_steps(Runtime(), [step])

    assert results[0].result is ResultType.ERROR
    assert [r.result for r in results[0].subresults] == [ResultType.PASS, ResultType.ERROR]


def test_a_failing_group_says_which_step_failed():
    results = Step.run_steps(Runtime(), [group("G", steps=[fails("measure_v")])])
    assert results[0].result is ResultType.FAIL
    assert "'measure_v' FAIL" in results[0].error_info


def test_a_halt_inside_a_group_ends_the_run_and_every_teardown_still_runs():
    ran = []
    inner = group(
        "PowerCycle",
        steps=[fails("measure_v", continue_on_error=False), Notes(ran, step_name="check_i")],
        teardown_steps=[Notes(ran, step_name="power_on")],
    )
    main = FakeSequence(
        steps=[inner, Notes(ran, step_name="final_check")],
        teardown_steps=[Notes(ran, step_name="main cleanup")],
    )
    result, results = run_sequence(Runtime(), main)

    assert ran == ["power_on", "main cleanup"]
    assert result is ResultType.FAIL
    assert [r.result for r in results] == [ResultType.FAIL, ResultType.SKIP, ResultType.DONE]
    assert [r.result for r in results[0].subresults] == [
        ResultType.FAIL,
        ResultType.SKIP,
        ResultType.DONE,
    ]
    assert "stopped at step 'measure_v'" in results[1].error_info


def test_continue_on_error_false_on_a_group_halts_on_the_groups_verdict():
    ran = []
    halting_group = group("G", steps=[fails("x")], continue_on_error=False)
    results = Step.run_steps(Runtime(), [halting_group, Notes(ran, step_name="later")])

    assert ran == []
    assert "stopped at step 'G'" in results[1].error_info


class PressesStop(Step):
    """A step that presses Stop while it runs, through a flag the test owns."""

    def __init__(self, stopped, **kwargs):
        super().__init__(**kwargs)
        self.stopped = stopped

    def _step(self, runtime, step_input):
        self.stopped.append(True)
        return {}


def test_a_stop_inside_a_group_skips_the_rest_everywhere_and_runs_every_teardown():
    ran = []
    stopped = []
    inner = group(
        "G",
        steps=[PressesStop(stopped, step_name="presses stop"), Notes(ran, step_name="inner two")],
        teardown_steps=[Notes(ran, step_name="inner cleanup")],
    )
    main = FakeSequence(
        steps=[inner, Notes(ran, step_name="outer two")],
        teardown_steps=[Notes(ran, step_name="outer cleanup")],
    )
    run_sequence(Runtime(should_stop=lambda: bool(stopped)), main)

    assert ran == ["inner cleanup", "outer cleanup"]


def test_the_run_is_held_before_steps_inside_a_group_but_not_before_the_group():
    holds = []
    runtime = Runtime(hold_if_paused=lambda step_name, position, total: holds.append(step_name))
    inner = group(
        "G", steps=[Notes([], step_name="inner")], teardown_steps=[Notes([], step_name="c")]
    )
    main = FakeSequence(steps=[Notes([], step_name="one"), inner])
    run_sequence(runtime, main)
    assert holds == ["one", "inner"]


def test_a_pending_pause_lapses_only_when_the_runs_main_steps_end():
    happened = []
    runtime = Runtime(drop_pending_pause=lambda: happened.append("drop"))
    main = FakeSequence(
        steps=[
            group(
                "G",
                steps=[Notes(happened, step_name="inner")],
                teardown_steps=[Notes(happened, step_name="inner cleanup")],
            )
        ],
        teardown_steps=[Notes(happened, step_name="outer cleanup")],
    )
    run_sequence(runtime, main)
    assert happened == ["inner", "inner cleanup", "drop", "outer cleanup"]


def test_a_group_called_from_teardown_runs_to_the_end_and_is_never_held():
    ran = []
    holds = []
    runtime = Runtime(
        should_stop=lambda: True,
        hold_if_paused=lambda step_name, position, total: holds.append(step_name),
    )
    main = FakeSequence(
        steps=[Notes(ran, step_name="main")],
        teardown_steps=[
            group(
                "Shutdown",
                steps=[
                    Raises(step_name="bad", continue_on_error=False),
                    Notes(ran, step_name="after bad"),
                ],
            )
        ],
    )
    run_sequence(runtime, main)

    assert ran == ["after bad"]
    assert holds == ["main"]


def test_skip_true_on_a_group_skips_its_steps_but_runs_its_teardown():
    ran = []
    step = group(
        "G",
        steps=[Notes(ran, step_name="inner")],
        teardown_steps=[Notes(ran, step_name="cleanup")],
        skip=True,
    )
    results = Step.run_steps(Runtime(), [step])

    assert ran == ["cleanup"]
    assert results[0].result is ResultType.DONE
    assert [r.result for r in results[0].subresults] == [ResultType.SKIP, ResultType.DONE]
    assert "marked to skip" in results[0].subresults[0].error_info


def test_a_group_the_run_never_reaches_settles_every_row_and_runs_nothing():
    ran = []
    events = []
    nested = group("Nested", steps=[Notes(ran, step_name="deep")])
    steps = [
        Raises(step_name="critical", continue_on_error=False),
        group(
            "G",
            steps=[Notes(ran, step_name="inner"), nested],
            teardown_steps=[Notes(ran, step_name="cleanup")],
        ),
    ]
    Step.run_steps(Runtime(emit=events.append), steps)

    finished = [event.outcome for event in events if isinstance(event, StepFinished)]
    assert ran == []
    assert [outcome.step_name for outcome in finished] == [
        "critical",
        "inner",
        "deep",
        "Nested",
        "cleanup",
        "G",
    ]
    assert all(outcome.result is ResultType.SKIP for outcome in finished[1:])


def test_rows_inside_a_group_say_where_they_ran():
    events = []
    main = FakeSequence(
        name="Main", steps=[group("G", steps=[ReturnsDict(step_name="inner", payload={})])]
    )
    run_sequence(Runtime(emit=events.append), main)

    paths = {e.outcome.step_name: e.group_path for e in events if isinstance(e, StepExecuted)}
    assert paths == {"inner": "Main/G", "G": "Main"}


def test_totals_count_the_steps_inside_groups_and_not_the_groups():
    steps = [
        group("G", steps=[Notes([], step_name="a"), fails("b")]),
        Notes([], step_name="c"),
    ]
    results = Step.run_steps(Runtime(), steps)
    real = real_step_results(results)

    assert [r.step.name for r in real] == ["a", "b", "c"]
    counts = count_verdicts(real)
    assert counts[ResultType.DONE] == 2
    assert counts[ResultType.FAIL] == 1


def test_a_group_line_never_says_the_group_could_not_run(caplog):
    with caplog.at_level(logging.INFO):
        Step.run_steps(Runtime(), [group("G", steps=[Raises(step_name="inner")])])
    messages = [record.getMessage() for record in caplog.records]

    assert any("'inner' could not run" in message for message in messages)
    assert not any("'G' could not run" in message for message in messages)


# --------------------------------------------------------------------------
# PythonModuleStep - the minimal port: call one function, kwargs in, dict out
# --------------------------------------------------------------------------


def write_module(tmp_path, name="demo_tests.py"):
    module_file = tmp_path / name
    module_file.write_text(
        "def add(a, b):\n"
        "    return {'sum': a + b}\n"
        "\n"
        "def flag():\n"
        "    return True\n",
        encoding="utf-8",
    )
    return module_file


def test_python_module_step_calls_a_function_with_resolved_inputs(tmp_path):
    write_module(tmp_path)
    step = PythonModuleStep(
        step_name="add",
        module="demo_tests.py",
        method_name="add",
        inputs={"a": 2, "b": 3},
        outputs={"sum": {"type": "equals", "value": 5}},
    )
    result = step.run(Runtime(base_dir=str(tmp_path)))
    assert result.result is ResultType.PASS
    assert result.outputs == {"sum": 5}


def test_python_module_step_module_name_needs_no_py_suffix(tmp_path):
    """The old recipes spell both `example_tests` and `example_tests.py`."""
    write_module(tmp_path)
    step = PythonModuleStep(step_name="flag", module="demo_tests", method_name="flag")
    result = step.run(Runtime(base_dir=str(tmp_path)))
    assert result.result is ResultType.DONE
    assert result.outputs == {"output": True}


def test_python_module_step_imports_a_dotted_module_name():
    """No file by that name -> a plain import, so stdlib/installed code works."""
    step = PythonModuleStep(step_name="machine", module="platform", method_name="machine")
    result = step.run(Runtime())
    assert result.result is ResultType.DONE
    assert isinstance(result.outputs["output"], str)


def test_python_module_step_missing_module_is_a_step_error():
    step = PythonModuleStep(
        step_name="ghost", module="no_such_module_anywhere", method_name="f"
    )
    result = step.run(Runtime())
    assert result.result is ResultType.ERROR
    assert "no_such_module_anywhere" in result.error_info


def test_python_module_step_missing_function_is_a_step_error(tmp_path):
    write_module(tmp_path)
    step = PythonModuleStep(step_name="typo", module="demo_tests.py", method_name="addd")
    result = step.run(Runtime(base_dir=str(tmp_path)))
    assert result.result is ResultType.ERROR
    assert "addd" in result.error_info


def write_counter_module(folder, start=0):
    folder.mkdir(parents=True, exist_ok=True)
    module_file = folder / "bench_tests.py"
    module_file.write_text(
        f"counter = {start}\n"
        "\n"
        "def bump():\n"
        "    global counter\n"
        "    counter += 1\n"
        "    return {'counter': counter}\n",
        encoding="utf-8",
    )
    return module_file


def test_a_module_file_is_loaded_once_so_its_state_survives_between_steps(tmp_path):
    """The old engine imported a test module once per process: a handle a
    `connect()` step keeps at module level is still there for `measure()`."""
    write_counter_module(tmp_path)
    first = PythonModuleStep(step_name="one", module="bench_tests.py", method_name="bump")
    second = PythonModuleStep(step_name="two", module="bench_tests", method_name="bump")
    runtime = Runtime(base_dir=str(tmp_path))

    assert first.run(runtime).outputs == {"counter": 1}
    assert second.run(runtime).outputs == {"counter": 2}


def test_same_named_module_files_in_different_folders_stay_separate(tmp_path):
    write_counter_module(tmp_path / "bench_a", start=0)
    write_counter_module(tmp_path / "bench_b", start=100)
    step = PythonModuleStep(step_name="bump", module="bench_tests.py", method_name="bump")

    assert step.run(Runtime(base_dir=str(tmp_path / "bench_a"))).outputs == {"counter": 1}
    assert step.run(Runtime(base_dir=str(tmp_path / "bench_b"))).outputs == {"counter": 101}


def test_a_module_file_that_failed_to_load_is_tried_again(tmp_path):
    """A syntax error must not stick: once the file is fixed, the next step loads it."""
    module_file = tmp_path / "broken_tests.py"
    module_file.write_text("def bump(:\n", encoding="utf-8")
    step = PythonModuleStep(step_name="bump", module="broken_tests.py", method_name="bump")
    runtime = Runtime(base_dir=str(tmp_path))

    assert step.run(runtime).result is ResultType.ERROR

    module_file.write_text("def bump():\n    return {'ok': True}\n", encoding="utf-8")
    assert step.run(runtime).outputs == {"ok": True}


def test_python_module_step_requires_a_method_name():
    with pytest.raises(ValueError, match="method_name"):
        PythonModuleStep(step_name="nameless", module="demo_tests.py")


# --- find_module_file: what the GUI's "Open Python file" opens -----------------


def test_find_module_file_finds_a_file_beside_the_recipe_with_or_without_py(tmp_path):
    module_file = write_module(tmp_path)

    assert find_module_file("demo_tests.py", str(tmp_path)) == module_file.resolve()
    assert find_module_file("demo_tests", str(tmp_path)) == module_file.resolve()


def test_find_module_file_takes_an_absolute_path(tmp_path):
    module_file = write_module(tmp_path)

    assert find_module_file(str(module_file), "") == module_file.resolve()


def test_find_module_file_locates_a_dotted_name_without_running_it():
    """`platform` is a stdlib .py module: found by find_spec, not imported."""
    import platform

    found = find_module_file("platform", "")

    assert found is not None
    assert found.name == "platform.py"
    assert found == Path(platform.__file__)


def test_find_module_file_has_nothing_for_a_missing_module(tmp_path):
    assert find_module_file("no_such_module_anywhere", str(tmp_path)) is None
    assert find_module_file("missing_tests.py", str(tmp_path)) is None


def test_find_module_file_has_nothing_for_a_module_without_a_source_file():
    """A built-in module has no file to open."""
    assert find_module_file("sys", "") is None


# --- module_method_problem: the parser's load-time look at a PythonModule step --


def test_a_top_level_function_is_no_problem(tmp_path):
    write_module(tmp_path)

    assert module_method_problem("demo_tests.py", "add", str(tmp_path)) is None
    assert module_method_problem("demo_tests", "flag", str(tmp_path)) is None


def test_an_async_function_is_no_problem(tmp_path):
    (tmp_path / "demo_tests.py").write_text(
        "async def fetch():\n    return 1\n", encoding="utf-8"
    )

    assert module_method_problem("demo_tests.py", "fetch", str(tmp_path)) is None


def test_a_name_bound_by_import_or_assignment_is_no_problem(tmp_path):
    """The function may legitimately come from somewhere else - an AST scan
    that only saw `def` would cry wolf on `from helpers import measure`."""
    (tmp_path / "demo_tests.py").write_text(
        "from os.path import join as measure\n"
        "import platform\n"
        "add = max\n",
        encoding="utf-8",
    )

    assert module_method_problem("demo_tests.py", "measure", str(tmp_path)) is None
    assert module_method_problem("demo_tests.py", "platform", str(tmp_path)) is None
    assert module_method_problem("demo_tests.py", "add", str(tmp_path)) is None


def test_a_conditional_def_is_no_problem(tmp_path):
    (tmp_path / "demo_tests.py").write_text(
        "import sys\n"
        "if sys.platform == 'win32':\n"
        "    def probe():\n"
        "        return 'windows'\n"
        "else:\n"
        "    def probe():\n"
        "        return 'posix'\n",
        encoding="utf-8",
    )

    assert module_method_problem("demo_tests.py", "probe", str(tmp_path)) is None


def test_a_missing_function_is_a_problem(tmp_path):
    write_module(tmp_path)

    problem = module_method_problem("demo_tests.py", "addd", str(tmp_path))

    assert problem is not None
    assert "addd" in problem
    assert "demo_tests.py" in problem


def test_a_star_import_mutes_the_check(tmp_path):
    """`from x import *` may bind anything, so nothing can be said."""
    (tmp_path / "demo_tests.py").write_text("from os.path import *\n", encoding="utf-8")

    assert module_method_problem("demo_tests.py", "join", str(tmp_path)) is None
    assert module_method_problem("demo_tests.py", "no_such_thing", str(tmp_path)) is None


def test_a_missing_module_file_is_a_problem(tmp_path):
    problem = module_method_problem("missing_tests.py", "add", str(tmp_path))

    assert problem is not None
    assert "missing_tests.py" in problem


def test_a_file_that_does_not_parse_is_a_problem(tmp_path):
    (tmp_path / "demo_tests.py").write_text("def broken(:\n", encoding="utf-8")

    problem = module_method_problem("demo_tests.py", "broken", str(tmp_path))

    assert problem is not None
    assert "demo_tests.py" in problem


def test_a_dotted_name_is_not_checked(tmp_path):
    """Checking a dotted name would import its parent package at load time -
    a side effect the check must not have. Right or wrong, it is left to the
    run (and said so in recipe_guide.html)."""
    assert module_method_problem("platform", "node", str(tmp_path)) is None
    assert module_method_problem("no_such_module_anywhere", "x", str(tmp_path)) is None


def test_the_check_never_runs_the_module(tmp_path):
    """The whole point: finding the mistake must not execute user code."""
    marker = tmp_path / "ran.txt"
    (tmp_path / "demo_tests.py").write_text(
        f"from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('ran')\n"
        f"def add(a, b):\n"
        f"    return a + b\n",
        encoding="utf-8",
    )

    assert module_method_problem("demo_tests.py", "add", str(tmp_path)) is None
    assert not marker.exists()


def test_action_type_is_not_a_key_at_all():
    """Dropped outright (2026-09-02), not tolerated: the type calls methods and
    nothing else, so the key that used to select between three actions is now
    an unknown key like any other - a TypeError the recipe layer names."""
    with pytest.raises(TypeError, match="action_type"):
        PythonModuleStep(step_name="old", module="m", method_name="f", action_type="method")


# --------------------------------------------------------------------------
# Indexed values - one authored step, one ordinary step per position
# --------------------------------------------------------------------------


def an_indexed_add() -> dict:
    return {
        "steptype": "pythonmodule",
        "step_name": "Add numbers",
        "module": "example_tests.py",
        "method_name": "add",
        "inputs": {"a": {"indexed": [2, 2, 4]}, "b": {"indexed": [4, 6, 6]}, "mode": "fast"},
        "outputs": {"sum": {"type": "equals", "indexed": [6, 8, 10]}},
    }


def test_an_indexed_step_becomes_one_ordinary_step_per_position():
    from pypts.step.indexed_step import expand_indexed_step

    expanded = expand_indexed_step(an_indexed_add())

    assert [step["step_name"] for step in expanded] == [
        "Add numbers [a=2, b=4]",
        "Add numbers [a=2, b=6]",
        "Add numbers [a=4, b=6]",
    ]
    assert [step["inputs"] for step in expanded] == [
        {"a": 2, "b": 4, "mode": "fast"},
        {"a": 2, "b": 6, "mode": "fast"},
        {"a": 4, "b": 6, "mode": "fast"},
    ]
    assert [step["outputs"]["sum"] for step in expanded] == [
        {"type": "equals", "value": 6},
        {"type": "equals", "value": 8},
        {"type": "equals", "value": 10},
    ]


def test_expansion_leaves_the_authored_mapping_untouched():
    from pypts.step.indexed_step import expand_indexed_step

    step = an_indexed_add()
    expand_indexed_step(step)

    assert step == an_indexed_add()


def test_a_range_bound_may_be_indexed():
    from pypts.step.indexed_step import expand_indexed_step

    step = {
        "steptype": "pythonmodule",
        "step_name": "Measure",
        "module": "m.py",
        "method_name": "measure",
        "inputs": {"channel": {"indexed": [1, 2]}},
        "outputs": {"v": {"type": "range", "min": {"indexed": [4.9, 11.9]}, "max": 12.1}},
    }

    expanded = expand_indexed_step(step)

    assert [s["outputs"]["v"] for s in expanded] == [
        {"type": "range", "min": 4.9, "max": 12.1},
        {"type": "range", "min": 11.9, "max": 12.1},
    ]


def test_only_indexed_outputs_name_the_rows_by_position():
    from pypts.step.indexed_step import expand_indexed_step

    step = {
        "steptype": "pythonmodule",
        "step_name": "Read",
        "module": "m.py",
        "method_name": "read",
        "outputs": {"x": {"type": "equals", "indexed": [1, 2]}},
    }

    assert [s["step_name"] for s in expand_indexed_step(step)] == ["Read 1/2", "Read 2/2"]


def test_a_sequence_call_is_named_after_its_sequence():
    from pypts.step.indexed_step import expand_indexed_step

    call = {
        "steptype": "sequence",
        "sequence_name": "AIO_Tests",
        "inputs": {"slot": {"indexed": [1, 2, 4]}},
    }

    expanded = expand_indexed_step(call)

    assert [s["step_name"] for s in expanded] == [
        "AIO_Tests [slot=1]",
        "AIO_Tests [slot=2]",
        "AIO_Tests [slot=4]",
    ]
    assert [s["inputs"] for s in expanded] == [{"slot": 1}, {"slot": 2}, {"slot": 4}]


def test_the_step_s_own_fields_reach_every_row():
    from pypts.step.indexed_step import expand_indexed_step

    step = an_indexed_add()
    step["skip"] = True
    step["continue_on_error"] = False
    step["description"] = "Three additions"

    for generated in expand_indexed_step(step):
        assert generated["skip"] is True
        assert generated["continue_on_error"] is False
        assert generated["description"] == "Three additions"


def test_a_plain_step_is_not_indexed():
    from pypts.step.indexed_step import is_indexed_step

    assert is_indexed_step(an_indexed_add())
    assert not is_indexed_step({"steptype": "wait", "step_name": "W", "wait_time": 1})
    # A list written as itself is one argument, not an indexed value.
    assert not is_indexed_step({"steptype": "pythonmodule", "inputs": {"a": [1, 2]}})
    assert not is_indexed_step("not a mapping")


@pytest.mark.parametrize(
    "inputs",
    [
        {"a": {"indexed": [1, 2]}, "b": {"indexed": [1]}},
        {"a": {"indexed": []}},
    ],
)
def test_expanding_unequal_or_empty_lists_raises_rather_than_guessing(inputs):
    from pypts.step.indexed_step import expand_indexed_step

    with pytest.raises(ValueError):
        expand_indexed_step({"steptype": "pythonmodule", "step_name": "X", "inputs": inputs})


# --------------------------------------------------------------------------
# UserInteractionStep - the first type that blocks on a person
# --------------------------------------------------------------------------


def make_asker(answer, seen=None):
    """A fake Runtime.ask: records the request it was given, returns `answer`."""

    def ask(request):
        if seen is not None:
            seen.append(request)
        return answer

    return ask


def test_user_interaction_step_asks_and_returns_the_choice():
    seen = []
    step = UserInteractionStep(
        step_name="Check the LED",
        message="Is the red LED lit?",
        options=["Yes", "No"],
        outputs={"output": {"type": "equals", "value": "Yes"}},
    )
    result = step.run(Runtime(ask=make_asker("Yes", seen)))

    assert result.result is ResultType.PASS
    assert result.outputs == {"output": "Yes"}
    assert len(seen) == 1
    assert seen[0].message == "Is the red LED lit?"
    assert seen[0].options == ("Yes", "No")
    assert seen[0].image_path is None


def test_user_interaction_step_stores_the_choice_in_a_global():
    """The answer goes through the ordinary mapping vocabulary, not machinery
    of its own."""
    step = UserInteractionStep(
        step_name="Which port?",
        message="Which port is it on?",
        options=["COM1", "COM2"],
        outputs={"output": {"type": "global", "global_name": "port"}},
    )
    runtime = Runtime(ask=make_asker("COM2"))
    step.run(runtime)
    assert runtime.get_global("port") == "COM2"


def test_user_interaction_step_coerces_non_string_options():
    """`options: [1, 2]` is legal YAML; the message carries strings."""
    seen = []
    step = UserInteractionStep(step_name="pick", message="Pick", options=[1, 2])
    step.run(Runtime(ask=make_asker("1", seen)))
    assert seen[0].options == ("1", "2")


def test_user_interaction_step_refuses_a_prompt_with_no_buttons():
    """With no buttons the operator cannot answer, so it could only time out."""
    with pytest.raises(ValueError, match="at least one button"):
        UserInteractionStep(step_name="unanswerable", message="Well?", options=[])


def test_user_interaction_step_no_answer_is_a_step_error():
    """Timed out or cancelled - one rule, no special cases."""
    step = UserInteractionStep(step_name="ignored", message="Well?", options=["ok"])
    result = step.run(Runtime(ask=make_asker(None)))
    assert result.result is ResultType.ERROR
    assert "cancelled" in result.error_info


def test_user_interaction_step_says_so_when_the_run_was_stopped():
    """Same ERROR verdict, but the text has to be true."""
    step = UserInteractionStep(step_name="aborted", message="Well?", options=["ok"])
    runtime = Runtime(ask=make_asker(None), should_stop=lambda: True)
    result = step.run(runtime)
    assert result.result is ResultType.ERROR
    assert "stopped" in result.error_info


def test_user_interaction_step_declines_when_nothing_can_ask():
    """A bare Runtime has no engine behind it, so ask() returns None."""
    step = UserInteractionStep(step_name="alone", message="Well?", options=["ok"])
    assert step.run(Runtime()).result is ResultType.ERROR


def test_user_interaction_step_resolves_the_image_beside_the_recipe(tmp_path):
    """Absolute, because the HMI is another process and resolves nothing."""
    image = tmp_path / "led.png"
    image.write_bytes(b"not really a png")
    seen = []
    step = UserInteractionStep(
        step_name="Check the LED",
        message="Lit?",
        options=["Yes"],
        image_path="led.png",
    )
    step.run(Runtime(ask=make_asker("Yes", seen), base_dir=str(tmp_path)))
    assert seen[0].image_path == str(image.resolve())


def test_user_interaction_step_missing_image_still_asks(tmp_path):
    """A missing picture is not an error: the parser warned at load, and the
    GUI shows its "No image available" placeholder. The question is asked."""
    seen = []
    step = UserInteractionStep(
        step_name="Check the LED",
        message="Lit?",
        options=["Yes"],
        image_path="no_such_image.png",
    )
    result = step.run(Runtime(ask=make_asker("Yes", seen), base_dir=str(tmp_path)))
    assert result.result is not ResultType.ERROR
    assert seen[0].image_path == str((tmp_path / "no_such_image.png").resolve())


def test_the_registry_builds_a_user_interaction_step():
    step = build_step(
        {
            "steptype": "UserInteraction",
            "step_name": "Check the LED",
            "message": "Lit?",
            "options": ["Yes", "No"],
        }
    )
    assert isinstance(step, UserInteractionStep)
    assert step.options == ("Yes", "No")


# --------------------------------------------------------------------------
# UserWriteStep - the free-text half of the pair
# --------------------------------------------------------------------------


def test_user_write_step_asks_and_returns_the_text():
    seen = []
    step = UserWriteStep(
        step_name="get_serial_number",
        message="Type the serial number",
    )
    result = step.run(Runtime(ask=make_asker("SN-0042", seen)))

    assert result.result is ResultType.DONE
    assert result.outputs == {"output": "SN-0042"}
    assert len(seen) == 1
    assert seen[0].message == "Type the serial number"
    assert seen[0].image_path is None


def test_user_write_step_stores_the_text_in_a_global():
    """The convention the best-practices guide documents: the answer is a global.

    This is also the behaviour the old UserWriteStep got wrong - it overwrote
    the typed text with the literal "wrt" (recipe_guide F14).
    """
    step = UserWriteStep(
        step_name="get_serial_number",
        message="Type the serial number",
        outputs={"output": {"type": "global", "global_name": "serial_number"}},
    )
    runtime = Runtime(ask=make_asker("SN-0042"))
    step.run(runtime)
    assert runtime.get_global("serial_number") == "SN-0042"


def test_user_write_step_judges_the_text_when_the_recipe_asks_it_to():
    step = UserWriteStep(
        step_name="confirm",
        message="Type CONFIRM",
        outputs={"output": {"type": "equals", "value": "CONFIRM"}},
    )
    assert step.run(Runtime(ask=make_asker("CONFIRM"))).result is ResultType.PASS
    assert step.run(Runtime(ask=make_asker("nope"))).result is ResultType.FAIL


def test_user_write_step_no_answer_is_a_step_error():
    """Same one rule as UserInteraction - both go through ask_or_raise."""
    step = UserWriteStep(step_name="ignored", message="Type something")
    result = step.run(Runtime(ask=make_asker(None)))
    assert result.result is ResultType.ERROR
    assert "cancelled" in result.error_info


def test_user_write_step_says_so_when_the_run_was_stopped():
    step = UserWriteStep(step_name="aborted", message="Type something")
    runtime = Runtime(ask=make_asker(None), should_stop=lambda: True)
    result = step.run(runtime)
    assert result.result is ResultType.ERROR
    assert "stopped" in result.error_info


def test_user_write_step_declines_when_nothing_can_ask():
    step = UserWriteStep(step_name="alone", message="Type something")
    assert step.run(Runtime()).result is ResultType.ERROR


def test_user_write_step_resolves_the_image_beside_the_recipe(tmp_path):
    image = tmp_path / "label.png"
    image.write_bytes(b"not really a png")
    seen = []
    step = UserWriteStep(
        step_name="get_serial_number",
        message="Type what is on the label",
        image_path="label.png",
    )
    step.run(Runtime(ask=make_asker("SN-1", seen), base_dir=str(tmp_path)))
    assert seen[0].image_path == str(image.resolve())


def test_user_write_step_missing_image_still_asks(tmp_path):
    seen = []
    step = UserWriteStep(
        step_name="get_serial_number",
        message="Type what is on the label",
        image_path="no_such_image.png",
    )
    result = step.run(Runtime(ask=make_asker("SN-1", seen), base_dir=str(tmp_path)))
    assert result.result is not ResultType.ERROR
    assert seen[0].image_path == str((tmp_path / "no_such_image.png").resolve())


def test_the_registry_builds_a_user_write_step():
    step = build_step(
        {
            "steptype": "UserWrite",
            "step_name": "get_serial_number",
            "message": "Type the serial number",
        }
    )
    assert isinstance(step, UserWriteStep)
    assert step.message == "Type the serial number"


# --------------------------------------------------------------------------
# UserLoadingStep - the operator picks a file or a folder
# --------------------------------------------------------------------------


def test_user_loading_step_asks_and_returns_the_absolute_file_path(tmp_path):
    chosen = tmp_path / "cal.csv"
    chosen.write_text("1,2,3", encoding="utf-8")
    seen = []
    step = UserLoadingStep(
        step_name="pick_calibration_file",
        message="Select the calibration file",
        outputs={"output": {"type": "global", "global_name": "calibration_file"}},
    )
    runtime = Runtime(ask=make_asker(str(chosen), seen))
    result = step.run(runtime)

    assert result.result is ResultType.DONE
    assert result.outputs == {"output": str(chosen.resolve())}
    assert runtime.get_global("calibration_file") == str(chosen.resolve())
    assert len(seen) == 1
    assert isinstance(seen[0], UserPathRequest)
    assert seen[0].message == "Select the calibration file"
    assert seen[0].select == "file"
    assert seen[0].image_path is None


def test_user_loading_step_stores_an_absolute_path_for_a_relative_answer(tmp_path, monkeypatch):
    """What is stored is resolved, whatever form the answer came in."""
    (tmp_path / "cal.csv").write_text("x", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    step = UserLoadingStep(step_name="pick", message="Pick")
    result = step.run(Runtime(ask=make_asker("cal.csv")))
    assert result.outputs == {"output": str((tmp_path / "cal.csv").resolve())}


def test_user_loading_step_folder_mode(tmp_path):
    folder = tmp_path / "dumps"
    folder.mkdir()
    seen = []
    step = UserLoadingStep(step_name="pick_folder", message="Pick the folder", select="folder")
    result = step.run(Runtime(ask=make_asker(str(folder), seen)))

    assert result.result is ResultType.DONE
    assert result.outputs == {"output": str(folder.resolve())}
    assert seen[0].select == "folder"


def test_user_loading_step_select_is_case_insensitive():
    step = UserLoadingStep(step_name="pick", message="Pick", select="Folder")
    assert step.select == "folder"


def test_user_loading_step_refuses_an_unknown_select():
    with pytest.raises(ValueError, match="'select' must be 'file' or 'folder'") as excinfo:
        UserLoadingStep(step_name="pick", message="Pick", select="directory")
    assert "directory" in str(excinfo.value)


def test_user_loading_step_a_path_that_does_not_exist_is_a_step_error(tmp_path):
    missing = tmp_path / "no_such_file.csv"
    step = UserLoadingStep(step_name="pick", message="Pick")
    result = step.run(Runtime(ask=make_asker(str(missing))))
    assert result.result is ResultType.ERROR
    assert "no_such_file.csv" in result.error_info
    assert "does not exist" in result.error_info


def test_user_loading_step_a_folder_given_for_a_file_is_a_step_error(tmp_path):
    step = UserLoadingStep(step_name="pick", message="Pick", select="file")
    result = step.run(Runtime(ask=make_asker(str(tmp_path))))
    assert result.result is ResultType.ERROR
    assert str(tmp_path) in result.error_info
    assert "not a file" in result.error_info


def test_user_loading_step_a_file_given_for_a_folder_is_a_step_error(tmp_path):
    chosen = tmp_path / "cal.csv"
    chosen.write_text("x", encoding="utf-8")
    step = UserLoadingStep(step_name="pick", message="Pick", select="folder")
    result = step.run(Runtime(ask=make_asker(str(chosen))))
    assert result.result is ResultType.ERROR
    assert "cal.csv" in result.error_info
    assert "not a folder" in result.error_info


def test_user_loading_step_an_empty_answer_is_a_step_error():
    """Path('') is the current directory - it must not pass as a folder."""
    step = UserLoadingStep(step_name="pick", message="Pick", select="folder")
    result = step.run(Runtime(ask=make_asker("")))
    assert result.result is ResultType.ERROR
    assert "empty path" in result.error_info


def test_user_loading_step_no_answer_is_a_step_error():
    """Same one rule as the other two prompting types - ask_or_raise."""
    step = UserLoadingStep(step_name="ignored", message="Pick")
    result = step.run(Runtime(ask=make_asker(None)))
    assert result.result is ResultType.ERROR
    assert "cancelled" in result.error_info


def test_user_loading_step_says_so_when_the_run_was_stopped():
    step = UserLoadingStep(step_name="aborted", message="Pick")
    runtime = Runtime(ask=make_asker(None), should_stop=lambda: True)
    result = step.run(runtime)
    assert result.result is ResultType.ERROR
    assert "stopped" in result.error_info


def test_user_loading_step_resolves_the_image_beside_the_recipe(tmp_path):
    image = tmp_path / "cal.png"
    image.write_bytes(b"not really a png")
    chosen = tmp_path / "cal.csv"
    chosen.write_text("x", encoding="utf-8")
    seen = []
    step = UserLoadingStep(
        step_name="pick",
        message="Pick",
        select="FILE",
        image_path="cal.png",
    )
    step.run(Runtime(ask=make_asker(str(chosen), seen), base_dir=str(tmp_path)))
    assert seen[0].image_path == str(image.resolve())
    assert seen[0].select == "file"


def test_user_loading_step_missing_image_still_asks(tmp_path):
    chosen = tmp_path / "cal.csv"
    chosen.write_text("x", encoding="utf-8")
    seen = []
    step = UserLoadingStep(step_name="pick", message="Pick", image_path="no_such_image.png")
    result = step.run(Runtime(ask=make_asker(str(chosen), seen), base_dir=str(tmp_path)))
    assert result.result is not ResultType.ERROR
    assert seen[0].image_path == str((tmp_path / "no_such_image.png").resolve())


def test_the_registry_builds_a_user_loading_step():
    step = build_step(
        {
            "steptype": "UserLoading",
            "step_name": "pick_calibration_file",
            "message": "Select the calibration file",
            "select": "folder",
        }
    )
    assert isinstance(step, UserLoadingStep)
    assert step.select == "folder"


# --------------------------------------------------------------------------
# `inputs` - a bare value is the value
# --------------------------------------------------------------------------


def test_a_bare_input_value_is_the_value():
    """`a: 2` is the spelling for a literal, which is what most arguments are."""
    step = Step(step_name="literals", inputs={"a": 2, "b": "COM3", "c": [1, 2]})

    assert step.process_inputs(Runtime()) == {"a": 2, "b": "COM3", "c": [1, 2]}


def test_a_literal_is_the_only_way_to_write_a_literal():
    """`{value: 2}` and `{type: direct, value: 2}` were a second spelling of
    `a: 2` and are both gone: a mapping is a configuration, and the only
    configuration an input has is `global`."""
    step = Step(step_name="explicit", inputs={"a": {"value": 2}})

    with pytest.raises(ValueError, match="unknown input type"):
        step.process_inputs(Runtime())


def test_a_mapping_input_still_names_where_its_value_comes_from():
    runtime = Runtime(globals={"rig": "bench-2", "port": "COM1"})
    step = Step(
        step_name="mixed",
        inputs={
            "literal": 45,
            "from_global": {"type": "global", "global_name": "rig"},
            "also_global": {"type": "global", "global_name": "port"},
        },
    )

    assert step.process_inputs(runtime) == {
        "literal": 45,
        "from_global": "bench-2",
        "also_global": "COM1",
    }


def test_a_mapping_that_configures_nothing_says_so():
    """The cost of the short spelling: a mapping is always a configuration, so
    an argument whose value is genuinely a dict cannot be written directly.
    The error says so instead of failing obscurely."""
    step = Step(step_name="ambiguous", inputs={"payload": {"foo": 1}})

    with pytest.raises(ValueError, match="written as itself"):
        step.process_inputs(Runtime())


# --------------------------------------------------------------------------
# What is NOT checked when the recipe loads - all of it fails on the bench
# --------------------------------------------------------------------------


def test_an_argument_name_the_function_does_not_take_is_a_step_error(tmp_path):
    """The recipe names the arguments and nothing compares them with the
    signature, so a typo is a TypeError from the call itself. Checking it at
    load time is a roadmap TODO; this pins what happens until then."""
    write_module(tmp_path)
    step = PythonModuleStep(
        step_name="typo",
        module="demo_tests.py",
        method_name="add",
        inputs={"a": 1, "bb": 2},
    )

    result = step.run(Runtime(base_dir=str(tmp_path)))

    assert result.result is ResultType.ERROR
    assert "bb" in result.error_info


def test_too_few_arguments_is_a_step_error(tmp_path):
    """Same story from the other side: the call is what notices."""
    write_module(tmp_path)
    step = PythonModuleStep(
        step_name="short", module="demo_tests.py", method_name="add", inputs={"a": 1}
    )

    result = step.run(Runtime(base_dir=str(tmp_path)))

    assert result.result is ResultType.ERROR
    assert "add()" in result.error_info


def test_a_global_that_was_never_set_is_a_step_error():
    """A typo in `global_name` fails mid-run, not at load time. Making an
    undeclared variable a validation fault is a roadmap TODO (guide P4)."""
    step = Step(step_name="ghost", inputs={"x": {"type": "global", "global_name": "nope"}})

    result = step.run(Runtime())

    assert result.result is ResultType.ERROR
    assert "nope" in result.error_info


# --------------------------------------------------------------------------
# Engineering mode - steps left out by id
# --------------------------------------------------------------------------


def test_a_left_out_step_records_nothing_and_the_next_one_still_runs():
    ran = []
    one = Notes(ran, step_name="one")
    two = Notes(ran, step_name="two")
    three = Notes(ran, step_name="three")
    runtime = Runtime(excluded_step_ids=frozenset({two.id}))

    results = Step.run_steps(runtime, [one, two, three])

    assert ran == ["one", "three"]
    assert [r.step.name for r in results] == ["one", "three"]
    assert [r.result for r in results] == [ResultType.DONE, ResultType.DONE]


def test_a_left_out_step_emits_no_events():
    """Its row keeps what an earlier pass of the run gave it."""
    events = []
    step = Notes([], step_name="left out")
    runtime = Runtime(emit=events.append, excluded_step_ids=frozenset({step.id}))

    results = Step.run_steps(runtime, [step])

    assert results == []
    assert events == []


def test_a_left_out_step_records_nothing_after_a_stop_either():
    """A stop skips the steps still to run - not the ones the pass left out."""
    left_out = Notes([], step_name="left out")
    remaining = Notes([], step_name="remaining")
    runtime = Runtime(should_stop=lambda: True, excluded_step_ids=frozenset({left_out.id}))

    results = Step.run_steps(runtime, [left_out, remaining])

    assert [r.step.name for r in results] == ["remaining"]
    assert results[0].result is ResultType.SKIP


def test_a_left_out_step_is_never_held_before():
    held = []
    step = Notes([], step_name="left out")
    runtime = Runtime(
        hold_if_paused=lambda name, position, total: held.append(name),
        excluded_step_ids=frozenset({step.id}),
    )

    Step.run_steps(runtime, [step])

    assert held == []


def test_a_teardown_step_can_be_left_out_too():
    ran = []
    cleanup_one = Notes(ran, step_name="cleanup one")
    cleanup_two = Notes(ran, step_name="cleanup two")
    runtime = Runtime(excluded_step_ids=frozenset({cleanup_one.id}))

    sequence = FakeSequence(
        steps=[Notes(ran, step_name="main")], teardown_steps=[cleanup_one, cleanup_two]
    )
    run_sequence(runtime, sequence)

    assert ran == ["main", "cleanup two"]


def test_a_left_out_group_records_nothing_of_itself_or_inside_it():
    ran = []
    events = []
    inner = Notes(ran, step_name="inner")
    cleanup = Notes(ran, step_name="cleanup")
    called = group("G", steps=[inner], teardown_steps=[cleanup])
    runtime = Runtime(
        emit=events.append, excluded_step_ids=frozenset({called.id, inner.id, cleanup.id})
    )

    results = Step.run_steps(runtime, [called])

    assert ran == []
    assert results == []
    assert events == []


def test_one_step_picked_inside_a_group_runs_alone():
    """The group is entered only as the way in: its other rows, teardown too, record nothing."""
    ran = []
    picked = Notes(ran, step_name="picked")
    sibling = Notes(ran, step_name="sibling")
    cleanup = Notes(ran, step_name="cleanup")
    called = group("G", steps=[sibling, picked], teardown_steps=[cleanup])
    runtime = Runtime(excluded_step_ids=frozenset({sibling.id, cleanup.id}))

    results = Step.run_steps(runtime, [called])

    assert ran == ["picked"]
    assert [r.step.name for r in results[0].subresults] == ["picked"]


def test_run_teardown_runs_only_the_teardown_steps_and_names_the_sequence():
    ran = []
    events = []
    sequence = FakeSequence(
        steps=[Notes(ran, step_name="main")],
        teardown_steps=[Notes(ran, step_name="cleanup one"), Notes(ran, step_name="cleanup two")],
    )
    runtime = Runtime(emit=events.append)

    result, results = run_teardown(runtime, sequence)

    assert ran == ["cleanup one", "cleanup two"]
    assert result is ResultType.DONE
    assert [r.step.name for r in results] == ["cleanup one", "cleanup two"]
    assert isinstance(events[0], SequenceStarted)
    assert isinstance(events[-1], SequenceFinished)
    assert runtime.in_teardown is False


def test_run_teardown_runs_to_the_end_after_a_stop_and_a_halt():
    ran = []
    sequence = FakeSequence(
        steps=[], teardown_steps=[Notes(ran, step_name="one"), Notes(ran, step_name="two")]
    )
    runtime = Runtime(should_stop=lambda: True)
    runtime.halt_reason = "Not run: halted."

    _result, results = run_teardown(runtime, sequence)

    assert ran == ["one", "two"]
    assert all(r.result is ResultType.DONE for r in results)


def test_no_left_out_steps_changes_nothing():
    ran = []
    results = Step.run_steps(
        Runtime(), [Notes(ran, step_name="one"), Notes(ran, step_name="two")]
    )
    assert ran == ["one", "two"]
    assert all(r.result is ResultType.DONE for r in results)


# --------------------------------------------------------------------------
# Parameters - a called sequence's read-only values
# --------------------------------------------------------------------------


def test_a_parameter_is_read_from_the_innermost_call():
    runtime = Runtime()
    with runtime.with_parameters({"slot": 1}):
        assert runtime.get_parameter("slot") == 1
        with runtime.with_parameters({"slot": 2}):
            assert runtime.get_parameter("slot") == 2
        assert runtime.get_parameter("slot") == 1
    assert runtime.parameter_stack == []


def test_a_parameter_with_no_value_says_so():
    with pytest.raises(ValueError) as error:
        Runtime().get_parameter("slot")
    assert "slot" in str(error.value)


def test_a_local_input_reads_the_parameter():
    step = WaitStep(
        step_name="W", wait_time=0, inputs={"slot": {"type": "local", "local_name": "slot"}}
    )
    runtime = Runtime()
    with runtime.with_parameters({"slot": 4}):
        assert step.process_inputs(runtime) == {"slot": 4}


def test_a_sequence_call_hands_its_inputs_to_the_sequence_it_runs():
    """The call's inputs resolve in the caller, then become the called
    sequence's parameters for exactly as long as it runs."""
    seen = []

    class Probe(Step):
        def _step(self, runtime, step_input):
            seen.append(step_input["slot"])
            return None

    probe = Probe(step_name="Probe", inputs={"slot": {"type": "local", "local_name": "slot"}})
    group = Sequence(name="Group", description="", steps=[probe], teardown_steps=[])
    call = SequenceStep(
        sequence_name="Group",
        sequence=group,
        step_name="Group [slot=2]",
        inputs={"slot": {"type": "global", "global_name": "which"}},
    )
    runtime = Runtime(globals={"which": 2})

    result = call.run(runtime)

    assert seen == [2]
    assert call.name == "Group [slot=2]"
    assert result.result is ResultType.DONE
    assert runtime.parameter_stack == []


def test_a_parameter_never_passed_is_an_error_on_the_step_that_reads_it():
    """A sequence with parameters started on its own still runs; the step
    reading the missing value ends in ERROR."""
    step = WaitStep(
        step_name="W", wait_time=0, inputs={"slot": {"type": "local", "local_name": "slot"}}
    )

    result = step.run(Runtime())

    assert result.result is ResultType.ERROR


def _rows(events):
    """(event kind, step name, result) for every StepStarted/StepFinished, in order."""
    rows = []
    for event in events:
        if isinstance(event, StepStarted):
            rows.append(("started", event.step_name, None))
        elif isinstance(event, StepFinished):
            rows.append(("finished", event.outcome.step_name, event.outcome.result))
    return rows


def test_a_call_whose_inputs_do_not_resolve_settles_every_row_inside_it():
    """A sequence `Board` with `parameters: [slot]`, started on its own, calls
    `Slot` with its own `slot` - which nothing supplied - and a `skip: true`
    call reads a global no step ever set. Both calls are ERROR; every row
    inside them, steps and teardown, is settled SKIP, and none of them runs -
    nothing in the called sequence was set up."""
    ran = []
    slot_call = group(
        "Slot",
        steps=[Notes(ran, step_name="measure")],
        teardown_steps=[Notes(ran, step_name="slot cleanup")],
        inputs={"slot": {"type": "local", "local_name": "slot"}},
    )
    skipped_call = group(
        "Spare",
        steps=[Notes(ran, step_name="spare measure")],
        teardown_steps=[Notes(ran, step_name="spare cleanup")],
        inputs={"slot": {"type": "global", "global_name": "nope"}},
        skip=True,
    )
    board = FakeSequence(name="Board", steps=[slot_call, skipped_call])
    events = []

    _result, results = run_sequence(Runtime(emit=events.append), board)

    assert ran == []
    assert [r.result for r in results] == [ResultType.ERROR, ResultType.ERROR]
    assert "slot" in results[0].error_summary
    assert "nope" in results[1].error_summary
    for call_result in results:
        assert [r.result for r in call_result.subresults] == [ResultType.SKIP, ResultType.SKIP]
        for inner in call_result.subresults:
            assert "could not be resolved" in inner.error_info
    assert _rows(events) == [
        ("started", "Slot", None),
        ("started", "measure", None),
        ("finished", "measure", ResultType.SKIP),
        ("started", "slot cleanup", None),
        ("finished", "slot cleanup", ResultType.SKIP),
        ("finished", "Slot", ResultType.ERROR),
        ("started", "Spare", None),
        ("started", "spare measure", None),
        ("finished", "spare measure", ResultType.SKIP),
        ("started", "spare cleanup", None),
        ("finished", "spare cleanup", ResultType.SKIP),
        ("finished", "Spare", ResultType.ERROR),
    ]
    executed = [e.outcome.step_name for e in events if isinstance(e, StepExecuted)]
    assert executed == [
        "measure", "slot cleanup", "Slot", "spare measure", "spare cleanup", "Spare"
    ]


def test_a_second_run_of_a_call_does_not_carry_the_first_runs_results():
    """The same Recipe objects run twice: the second run's call row holds only
    what the second run produced, even when its inputs fail to resolve."""
    call = group(
        "Slot",
        steps=[ReturnsDict(step_name="measure", payload={})],
        inputs={"slot": {"type": "global", "global_name": "which"}},
    )

    first = call.run(Runtime(globals={"which": 1}))
    assert [r.result for r in first.subresults] == [ResultType.DONE]

    second = call.run(Runtime())

    assert second.result is ResultType.ERROR
    assert [r.result for r in second.subresults] == [ResultType.SKIP]
    assert all(r is not first.subresults[0] for r in second.subresults)
