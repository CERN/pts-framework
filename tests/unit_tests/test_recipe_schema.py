"""
Unit tests for the recipe schema: the Pydantic models in recipe_schema.py.

The models see a recipe after the parser has normalized it (keys and the
steptype value lowercased), so these tests feed them lowercase mappings. What
a model must accept is what a recipe loads with today: the parser hands the
validated mapping to the step constructors, so a key the constructor takes is
accepted here and a key it would refuse is refused here - earlier, and
alongside every other problem in the file.
"""

import datetime
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from pypts.recipe.recipe_parser import steptype_key, validate_document
from pypts.recipe.recipe_schema import (
    OUTPUT_SCHEMAS,
    OUTPUT_TYPES,
    PASSFAIL_REFUSED_STEP_TYPES,
    REMOVED_SEQUENCE_KEYS,
    RENAMED_STEP_TYPES,
    STEP_COMMON_DEFAULTS,
    STEP_REQUIRED,
    STEP_SCHEMAS,
    STEP_TYPE_NAMES,
    STEP_TYPE_REQUIRED,
    UNNAMED_STEP_TYPES,
    WAIT_STEP_REFUSED_KEYS,
    HeaderSchema,
    PythonModuleStepSchema,
    SequenceSchema,
    SequenceStepSchema,
    UserInteractionStepSchema,
    UserLoadingStepSchema,
    UserWriteStepSchema,
    WaitStepSchema,
    output_types_for,
)
from pypts.step.sequence_step import REFUSED_KEYS

# -- helpers -------------------------------------------------------------------


def _header(**changes: Any) -> dict[str, Any]:
    header: dict[str, Any] = {"name": "Demo", "version": "0.2"}
    header.update(changes)
    return header


def _wait(**changes: Any) -> dict[str, Any]:
    step: dict[str, Any] = {"steptype": "wait", "step_name": "w", "wait_time": "1"}
    step.update(changes)
    return step


def _module(**changes: Any) -> dict[str, Any]:
    step: dict[str, Any] = {
        "steptype": "pythonmodule",
        "step_name": "x",
        "module": "m.py",
        "method_name": "f",
    }
    step.update(changes)
    return step


def _one_step(raw: Any) -> Any:
    return SequenceSchema.model_validate({"sequence_name": "M", "steps": [raw]}).steps[0]


def _problems(cls: type[BaseModel], raw: dict[str, Any]) -> list[tuple[tuple[Any, ...], str]]:
    """Every (location, message) the model reports for `raw`; [] if it is valid."""
    try:
        cls.model_validate(raw)
    except ValidationError as error:
        return [(tuple(e["loc"]), e["msg"]) for e in error.errors()]
    return []


def _step_problems(raw: Any) -> list[tuple[tuple[Any, ...], str]]:
    return _problems(SequenceSchema, {"sequence_name": "M", "steps": [raw]})


# -- HeaderSchema ----------------------------------------------------------------


def test_header_minimal_gets_every_default():
    header = HeaderSchema.model_validate(_header())
    assert header.name == "Demo"
    assert header.version == "0.2"
    assert header.description == ""
    assert header.main_sequence == ""
    assert header.globals == {}
    assert header.report_metadata == ["serial_number"]


def test_header_numeric_version_is_read_as_text():
    """`version: 0.2` is a float to YAML; every demo recipe writes it that way."""
    assert HeaderSchema.model_validate(_header(version=0.2)).version == "0.2"


@pytest.mark.parametrize("field", ["name", "version"])
def test_header_required_field_missing(field):
    raw = _header()
    del raw[field]
    assert _problems(HeaderSchema, raw) == [((field,), "Field required")]


@pytest.mark.parametrize("field", ["name", "version"])
def test_header_required_field_written_bare_is_missing(field):
    """A bare `name:` line reads as None - the same as not writing it."""
    assert _problems(HeaderSchema, _header(**{field: None})) == [((field,), "Field required")]


@pytest.mark.parametrize(
    "field, default",
    [
        ("description", ""),
        ("main_sequence", ""),
        ("globals", {}),
        ("report_metadata", ["serial_number"]),
    ],
)
def test_header_optional_field_written_bare_gets_its_default(field, default):
    header = HeaderSchema.model_validate(_header(**{field: None}))
    assert getattr(header, field) == default


@pytest.mark.parametrize("field", ["name", "version", "description", "main_sequence"])
def test_header_single_value_field_refuses_a_list(field):
    problems = _problems(HeaderSchema, _header(**{field: ["a", "b"]}))
    assert [loc for loc, _ in problems] == [(field,)]


@pytest.mark.parametrize("written", [5, [1, 2], "text"])
def test_header_globals_must_be_a_mapping(written):
    problems = _problems(HeaderSchema, _header(globals=written))
    assert [loc for loc, _ in problems] == [("globals",)]


def test_header_report_metadata_names_are_stripped():
    header = HeaderSchema.model_validate(_header(report_metadata=[" batch_id ", "operator"]))
    assert header.report_metadata == ["batch_id", "operator"]


def test_header_report_metadata_refuses_a_name_given_twice():
    """Two columns of one name: the second would hide the first."""
    problems = _problems(HeaderSchema, _header(report_metadata=["sn", "lot", " sn"]))
    assert len(problems) == 1
    loc, message = problems[0]
    assert loc == ("report_metadata",)
    assert "'sn'" in message


@pytest.mark.parametrize("name", ["result", "step_name", "run_result", "recipe_name"])
def test_header_report_metadata_may_share_a_name_with_a_report_column(name):
    """The Report prefixes metadata columns, so a global called `result` clashes with nothing."""
    header = HeaderSchema.model_validate(_header(report_metadata=[name]))
    assert header.report_metadata == [name]


def test_header_report_metadata_may_be_empty():
    assert HeaderSchema.model_validate(_header(report_metadata=[])).report_metadata == []


@pytest.mark.parametrize("written", [3, "serial_number", [3], [""], ["  "], [None]])
def test_header_report_metadata_must_be_a_list_of_names(written):
    """They become CSV columns, so a column called `3` or `` is refused."""
    problems = _problems(HeaderSchema, _header(report_metadata=written))
    assert problems
    assert all(loc[0] == "report_metadata" for loc, _ in problems)


def test_header_unknown_key_is_refused():
    assert _problems(HeaderSchema, _header(bogus_key="hello")) == [
        (("bogus_key",), "Extra inputs are not permitted")
    ]


def test_header_reports_every_problem_at_once():
    problems = _problems(HeaderSchema, {"name": ["a"], "globals": 5})
    assert sorted(loc for loc, _ in problems) == [("globals",), ("name",), ("version",)]


# -- SequenceSchema --------------------------------------------------------------


def test_sequence_minimal_gets_every_default():
    sequence = SequenceSchema.model_validate({"sequence_name": "Main", "steps": [_wait()]})
    assert sequence.sequence_name == "Main"
    assert sequence.description == ""
    assert sequence.teardown_steps == []
    assert len(sequence.steps) == 1


def test_sequence_numeric_name_is_read_as_text():
    sequence = SequenceSchema.model_validate({"sequence_name": 7, "steps": [_wait()]})
    assert sequence.sequence_name == "7"


@pytest.mark.parametrize("field", ["sequence_name", "steps"])
def test_sequence_required_field_missing(field):
    raw: dict[str, Any] = {"sequence_name": "Main", "steps": [_wait()]}
    del raw[field]
    assert _problems(SequenceSchema, raw) == [((field,), "Field required")]


def test_sequence_steps_must_hold_a_step():
    problems = _problems(SequenceSchema, {"sequence_name": "Main", "steps": []})
    assert [loc for loc, _ in problems] == [("steps",)]


def test_sequence_teardown_steps_may_be_empty():
    raw = {"sequence_name": "Main", "steps": [_wait()], "teardown_steps": []}
    assert _problems(SequenceSchema, raw) == []


def test_sequence_bare_teardown_steps_means_none():
    raw = {"sequence_name": "Main", "steps": [_wait()], "teardown_steps": None}
    assert SequenceSchema.model_validate(raw).teardown_steps == []


def test_sequence_unknown_key_is_refused():
    raw = {"sequence_name": "Main", "steps": [_wait()], "bogus_key": 1}
    assert _problems(SequenceSchema, raw) == [(("bogus_key",), "Extra inputs are not permitted")]


@pytest.mark.parametrize("key", sorted(REMOVED_SEQUENCE_KEYS))
def test_a_removed_sequence_key_is_refused_with_its_reason(key):
    raw = {"sequence_name": "Main", "steps": [_wait()], key: []}
    problems, _ = validate_document(raw, SequenceSchema, "sequence 'Main'")
    assert [str(problem) for problem in problems] == [
        f"sequence 'Main': {key}: {REMOVED_SEQUENCE_KEYS[key]}"
    ]


def test_a_removed_sequence_key_is_only_a_sequence_s_reason():
    """`outputs` is removed from a sequence; in the header it is merely unknown."""
    problems, _ = validate_document(_header(outputs=[]), HeaderSchema, "header")
    assert [str(problem) for problem in problems] == [
        "header: outputs: Extra inputs are not permitted"
    ]


def test_teardown_steps_are_validated_too():
    raw = {"sequence_name": "Main", "steps": [_wait()], "teardown_steps": [_wait(wait_time=None)]}
    locs = [loc for loc, _ in _problems(SequenceSchema, raw)]
    assert locs == [("teardown_steps", 0, "wait", "wait_time")]


# -- every steptype --------------------------------------------------------------

_ONE_OF_EACH: dict[str, tuple[dict[str, Any], type[BaseModel]]] = {
    "pythonmodule": (_module(), PythonModuleStepSchema),
    "userinteraction": (
        {"steptype": "userinteraction", "step_name": "q", "message": "m", "options": ["Y", "N"]},
        UserInteractionStepSchema,
    ),
    "userwrite": ({"steptype": "userwrite", "step_name": "q", "message": "m"}, UserWriteStepSchema),
    "userloading": (
        {"steptype": "userloading", "step_name": "q", "message": "m"},
        UserLoadingStepSchema,
    ),
    "wait": (_wait(), WaitStepSchema),
    "sequence": ({"steptype": "sequence", "sequence_name": "Other"}, SequenceStepSchema),
}


def test_every_steptype_in_the_rules_has_a_model():
    assert sorted(_ONE_OF_EACH) == sorted(STEP_TYPE_REQUIRED)


@pytest.mark.parametrize("steptype", sorted(_ONE_OF_EACH))
def test_step_schemas_names_each_steptype_s_model(steptype):
    """The table a tool reads to ask a steptype which keys it takes."""
    assert STEP_SCHEMAS[steptype] is _ONE_OF_EACH[steptype][1]
    assert sorted(STEP_SCHEMAS) == sorted(STEP_TYPE_REQUIRED)


@pytest.mark.parametrize("steptype", sorted(_ONE_OF_EACH))
def test_a_valid_step_parses_into_its_model(steptype):
    raw, model = _ONE_OF_EACH[steptype]
    assert isinstance(_one_step(raw), model)


@pytest.mark.parametrize("steptype", sorted(_ONE_OF_EACH))
def test_the_required_fields_are_the_ones_the_rules_name(steptype):
    """The constants (read by the Recipe Creator) and the models must not drift."""
    _, model = _ONE_OF_EACH[steptype]
    expected = set(STEP_REQUIRED) | set(STEP_TYPE_REQUIRED[steptype])
    if steptype in UNNAMED_STEP_TYPES:
        expected.discard("step_name")
    required = {name for name, field in model.model_fields.items() if field.is_required()}
    assert required == expected


@pytest.mark.parametrize("steptype", sorted(_ONE_OF_EACH))
def test_each_required_field_written_bare_is_missing(steptype):
    raw, _ = _ONE_OF_EACH[steptype]
    for field in STEP_TYPE_REQUIRED[steptype]:
        problems = _step_problems({**raw, field: None})
        assert [(loc[-1], msg) for loc, msg in problems] == [(field, "Field required")]


def test_unknown_steptype_names_the_ones_that_exist():
    problems = _step_problems(_wait(steptype="bogus"))
    assert len(problems) == 1
    loc, message = problems[0]
    assert loc == ("steps", 0)
    assert "'bogus'" in message
    assert "'pythonmodule'" in message


def test_missing_steptype_is_refused():
    problems = _step_problems({"step_name": "x"})
    assert [loc for loc, _ in problems] == [("steps", 0)]


def test_steptype_is_matched_in_lowercase_only():
    """The parser lowercases the value before validating; the models do not."""
    assert _step_problems(_wait(steptype="Wait"))


def test_a_step_that_is_not_a_mapping_is_refused():
    assert _step_problems("just text")


def test_a_typo_in_a_step_key_is_refused():
    """The step constructor would refuse it at build time; now it is named with the rest."""
    problems = _step_problems(_wait(contine_on_error=False))
    assert problems == [
        (("steps", 0, "wait", "contine_on_error"), "Extra inputs are not permitted")
    ]


def test_a_step_id_is_accepted():
    assert _one_step(_wait(id="6f1c2d9e")).id == "6f1c2d9e"


def test_a_numeric_step_name_is_read_as_text():
    assert _one_step(_wait(step_name=7)).step_name == "7"


def test_an_optional_step_field_written_bare_stays_unset():
    """Unset, so model_dump(exclude_unset=True) leaves the default to the constructor."""
    step = _one_step(_wait(skip=None, continue_on_error=None, description=None, id=None))
    assert step.skip is False
    assert step.continue_on_error is True
    assert step.description == ""
    assert step.id == ""
    assert step.model_fields_set == {"steptype", "step_name", "wait_time"}


@pytest.mark.parametrize("written", [True, datetime.date(2024, 1, 1), ["a", "b"]])
def test_a_text_field_refuses_what_is_not_text_or_a_number(written):
    """`message: yes` is a YAML boolean, and a date is a date: the author quotes
    the value. Only numbers are read as text."""
    raw = {"steptype": "userwrite", "step_name": "q", "message": written}
    problems = _step_problems(raw)
    assert [(loc[-1], msg) for loc, msg in problems] == [
        ("message", "Input should be a valid string")
    ]


def test_userloading_select_defaults_to_file():
    raw, _ = _ONE_OF_EACH["userloading"]
    assert _one_step(raw).select == "file"


def test_a_falsy_value_is_still_a_value():
    step = _one_step(_wait(wait_time=0))
    assert step.wait_time == 0


# -- inputs and outputs ----------------------------------------------------------


def test_an_input_written_as_itself_is_a_literal():
    step = _one_step(_module(inputs={"limit": 42, "names": ["a", "b"]}))
    assert step.inputs == {"limit": 42, "names": ["a", "b"]}


def test_a_global_input_needs_its_global_name():
    problems = _step_problems(_module(inputs={"v": {"type": "global"}}))
    assert len(problems) == 1
    loc, message = problems[0]
    assert loc == ("steps", 0, "pythonmodule", "inputs", "v")
    assert "global_name" in message


def test_an_input_mapping_must_name_its_type():
    problems = _step_problems(_module(inputs={"v": {"global_name": "g"}}))
    assert len(problems) == 1
    assert "type" in problems[0][1]


def test_an_unknown_input_type_is_refused():
    problems = _step_problems(_module(inputs={"v": {"type": "local", "global_name": "g"}}))
    assert len(problems) == 1
    assert "'local'" in problems[0][1]


@pytest.mark.parametrize("declared", [{"a": 1}, ["global"]])
def test_an_input_type_that_is_not_a_name_is_refused_not_raised(declared):
    # A mapping or list cannot be looked up by name; it used to escape as a TypeError.
    problems = _step_problems(_module(inputs={"v": {"type": declared, "global_name": "g"}}))
    assert len(problems) == 1
    assert "unknown type" in problems[0][1]


def test_a_well_formed_global_input_is_kept_as_written():
    entry = {"type": "global", "global_name": "g"}
    assert _one_step(_module(inputs={"v": entry})).inputs == {"v": entry}


@pytest.mark.parametrize(
    "entry",
    [
        {"type": "pass"},
        {"type": "passfail"},
        {"type": "equals", "value": 0},
        {"type": "range", "min": 1, "max": 2},
        {"type": "global", "global_name": "g"},
    ],
)
def test_every_output_type_is_accepted(entry):
    step = _one_step(_module(outputs={"r": entry}))
    assert step.model_dump(exclude_unset=True)["outputs"] == {"r": entry}


def test_an_unknown_output_type_is_refused():
    problems = _step_problems(_module(outputs={"r": {"type": "local"}}))
    assert len(problems) == 1
    assert "'local'" in problems[0][1]


def test_a_typo_in_an_output_entry_is_refused():
    """`mx` for `max` used to load and be ignored."""
    entry = {"type": "range", "min": 1, "max": 2, "mx": 3}
    problems = _step_problems(_module(outputs={"r": entry}))
    location = ("steps", 0, "pythonmodule", "outputs", "r", "range", "mx")
    assert problems == [(location, "Extra inputs are not permitted")]


def test_a_range_output_needs_both_bounds():
    problems = _step_problems(_module(outputs={"r": {"type": "range", "min": 1}}))
    assert problems == [
        (("steps", 0, "pythonmodule", "outputs", "r", "range", "max"), "Field required")
    ]


def test_an_equals_output_written_bare_has_no_value():
    problems = _step_problems(_module(outputs={"r": {"type": "equals", "value": None}}))
    assert [msg for _, msg in problems] == [
        "an equals entry needs 'value' (or 'indexed' on an indexed step)"
    ]


def test_an_output_must_be_a_mapping():
    assert _step_problems(_module(outputs={"r": "pass"}))


@pytest.mark.parametrize(
    ("steptype", "extra"),
    [
        ("userinteraction", {"message": "m", "options": ["Pass", "Fail"]}),
        ("userwrite", {"message": "m"}),
    ],
)
def test_an_operator_step_refuses_passfail(steptype, extra):
    """Its output is text, so passfail could never judge it; equals can."""
    step = {"steptype": steptype, "step_name": "q", "outputs": {"r": {"type": "passfail"}}}
    step.update(extra)
    problems = _step_problems(step)
    assert len(problems) == 1
    assert "passfail cannot judge" in problems[0][1]
    assert "equals" in problems[0][1]


@pytest.mark.parametrize(
    "step",
    [
        {"steptype": "userinteraction", "step_name": "q", "message": "m", "options": ["Pass"]},
        {"steptype": "userwrite", "step_name": "q", "message": "m"},
    ],
)
def test_an_operator_step_may_still_judge_with_equals(step):
    step["outputs"] = {"r": {"type": "equals", "value": "Pass"}}
    assert _step_problems(step) == []


def test_passfail_refused_step_types_name_real_steptypes():
    assert set(PASSFAIL_REFUSED_STEP_TYPES) <= set(STEP_SCHEMAS)


def test_output_types_for_leaves_out_what_a_steptype_refuses():
    """The list a tool offers matches what the step's schema accepts."""
    for steptype in PASSFAIL_REFUSED_STEP_TYPES:
        offered = output_types_for(steptype)
        assert "passfail" not in offered
        assert sorted(offered) == sorted(set(OUTPUT_TYPES) - {"passfail"})


def test_output_types_for_gives_the_full_set_everywhere_else():
    assert output_types_for("pythonmodule") == OUTPUT_SCHEMAS
    # Not refused at load, by choice: left to the run-time check.
    assert output_types_for("userloading") == OUTPUT_SCHEMAS
    assert output_types_for("") == OUTPUT_SCHEMAS


def test_a_userloading_step_is_not_refused_passfail():
    """Left to the run-time check, by choice."""
    step = {
        "steptype": "userloading",
        "step_name": "q",
        "message": "m",
        "outputs": {"r": {"type": "passfail"}},
    }
    assert _step_problems(step) == []


@pytest.mark.parametrize("key", sorted(WAIT_STEP_REFUSED_KEYS))
def test_a_wait_step_refuses_inputs_and_outputs_with_the_reason(key):
    """A Wait resolves no inputs and returns nothing: `wait_time` is its one value."""
    problems = _step_problems(_wait(**{key: {"a": 1}}))
    assert problems == [(("steps", 0, "wait", key), WAIT_STEP_REFUSED_KEYS[key])]


# -- Sequence steps --------------------------------------------------------------


@pytest.mark.parametrize("key", sorted(REFUSED_KEYS))
def test_a_sequence_step_refuses_its_refused_keys_with_the_reason(key):
    raw = {"steptype": "sequence", "sequence_name": "Other", key: "x"}
    problems = _step_problems(raw)
    assert problems == [(("steps", 0, "sequence", key), REFUSED_KEYS[key])]


def test_a_sequence_step_refuses_a_sequence_object():
    """`sequence` is the called Sequence, which the parser adds after validation."""
    raw = {"steptype": "sequence", "sequence_name": "Other", "sequence": "x"}
    assert _step_problems(raw)


@pytest.mark.parametrize("blank", ["   ", "\t", " \n "])
def test_a_sequence_step_refuses_a_name_of_only_whitespace(blank):
    """Caught here, with every other problem and its line - not at build time, alone."""
    raw = {"steptype": "sequence", "sequence_name": blank}
    problems = _step_problems(raw)
    assert problems == [
        (
            ("steps", 0, "sequence", "sequence_name"),
            "'sequence_name' must be the name of a sequence in this recipe",
        )
    ]


def test_a_sequence_step_must_name_a_sequence():
    raw = {"steptype": "sequence", "sequence_name": ""}
    problems = _step_problems(raw)
    assert [loc for loc, _ in problems] == [("steps", 0, "sequence", "sequence_name")]


# -- the hand-off to the build pipeline ------------------------------------------


def test_exclude_unset_dump_holds_only_what_the_recipe_wrote():
    raw = {"sequence_name": "Main", "steps": [_wait(skip=None)]}
    dumped = SequenceSchema.model_validate(raw).model_dump(exclude_unset=True)
    assert dumped == {
        "sequence_name": "Main",
        "steps": [{"steptype": "wait", "step_name": "w", "wait_time": "1"}],
    }


def test_exclude_unset_dump_keeps_the_text_a_number_was_read_as():
    raw = {"sequence_name": "Main", "steps": [_wait(step_name=7)]}
    dumped = SequenceSchema.model_validate(raw).model_dump(exclude_unset=True)
    assert dumped["steps"][0]["step_name"] == "7"


# -- the author-facing text on every field -----------------------------------------
#
# The wording a recipe author reads - the Recipe Creator's hints, later its form -
# lives on the fields themselves. A new field without it fails here, naming itself.

_TAG_FIELDS = ("steptype", "type")


def _author_models() -> list[type[BaseModel]]:
    models: list[type[BaseModel]] = [HeaderSchema, SequenceSchema]
    models.extend(STEP_SCHEMAS.values())
    models.extend(OUTPUT_SCHEMAS.values())
    return models


def _author_fields() -> list[tuple[str, str, Any]]:
    """(model name, field name, FieldInfo) for every field an author can write."""
    found = []
    for model in _author_models():
        for name, field in model.model_fields.items():
            # A field typed None is declared only to be refused with its reason.
            if field.annotation is type(None):
                continue
            found.append((model.__name__, name, field))
    return found


def test_every_author_field_is_described():
    undescribed = []
    for model_name, name, field in _author_fields():
        if not (field.description or "").strip():
            undescribed.append(f"{model_name}.{name}")
    assert undescribed == []


def test_every_required_field_has_an_example():
    missing = []
    for model_name, name, field in _author_fields():
        if name in _TAG_FIELDS or not field.is_required():
            continue
        if not field.examples:
            missing.append(f"{model_name}.{name}")
    assert missing == []


def test_output_schemas_cover_every_output_type():
    assert sorted(OUTPUT_SCHEMAS) == sorted(OUTPUT_TYPES)


def test_removed_sequence_keys_are_not_live_fields():
    assert set(REMOVED_SEQUENCE_KEYS).isdisjoint(SequenceSchema.model_fields)


def test_renamed_step_types_are_not_live_steptypes():
    assert set(RENAMED_STEP_TYPES).isdisjoint(STEP_TYPE_REQUIRED)


def test_every_steptype_has_a_display_name_of_the_same_spelling():
    assert set(STEP_TYPE_NAMES) == set(STEP_TYPE_REQUIRED)
    for key, name in STEP_TYPE_NAMES.items():
        assert steptype_key(name) == key


def test_graph_is_a_common_step_key():
    assert STEP_COMMON_DEFAULTS["graph"] is None
    step = _one_step(_module(graph="sine"))
    assert step.graph == "sine"


# -- indexed values ----------------------------------------------------------------

def add_step(**overrides: Any) -> dict[str, Any]:
    step = {
        "steptype": "pythonmodule",
        "step_name": "Add",
        "module": "m.py",
        "method_name": "add",
        "inputs": {"a": {"indexed": [1, 2]}, "b": {"indexed": [3, 4]}},
        "outputs": {"sum": {"type": "equals", "indexed": [4, 6]}},
    }
    step.update(overrides)
    return step


def test_indexed_inputs_and_outputs_are_accepted():
    PythonModuleStepSchema.model_validate(add_step())


def test_a_range_bound_may_be_indexed():
    PythonModuleStepSchema.model_validate(
        add_step(outputs={"v": {"type": "range", "min": {"indexed": [1, 2]}, "max": 5}})
    )


@pytest.mark.parametrize(
    ("inputs", "words"),
    [
        ({"a": {"indexed": [1, 2]}, "b": {"indexed": [1]}}, "same length"),
        ({"a": {"indexed": []}}, "empty"),
        ({"a": {"indexed": 3}}, "list"),
        ({"a": {"indexed": [1], "type": "global"}}, "indexed"),
        ({"a": {"indexed": [{"x": 1}]}}, "mapping"),
    ],
)
def test_bad_indexed_values_are_refused(inputs, words):
    with pytest.raises(ValidationError) as error:
        PythonModuleStepSchema.model_validate(add_step(inputs=inputs, outputs={}))
    assert words in str(error.value)


def test_an_equals_output_takes_value_or_indexed_not_both():
    for entry in ({"type": "equals"}, {"type": "equals", "value": 1, "indexed": [1]}):
        with pytest.raises(ValidationError):
            PythonModuleStepSchema.model_validate(add_step(inputs={}, outputs={"x": entry}))


def test_a_range_bound_mapping_must_be_indexed():
    with pytest.raises(ValidationError) as error:
        PythonModuleStepSchema.model_validate(
            add_step(inputs={}, outputs={"v": {"type": "range", "min": {"a": 1}, "max": 2}})
        )
    assert "indexed" in str(error.value)


def test_an_indexed_step_cannot_carry_an_id():
    with pytest.raises(ValidationError) as error:
        PythonModuleStepSchema.model_validate(add_step(id="00000000-0000-0000-0000-000000000001"))
    assert "id" in str(error.value)


def test_the_indexed_steptype_is_gone_and_says_what_replaced_it():
    assert "indexed" not in STEP_SCHEMAS
    assert "indexed" not in STEP_TYPE_REQUIRED
    assert "{indexed: [...]}" in RENAMED_STEP_TYPES["indexed"]
    assert "{indexed: [...]}" in RENAMED_STEP_TYPES["indexedstep"]


# -- local inputs and sequence parameters -------------------------------------------

def test_a_local_input_needs_its_name():
    PythonModuleStepSchema.model_validate(
        add_step(inputs={"slot": {"type": "local", "local_name": "slot"}}, outputs={})
    )
    with pytest.raises(ValidationError) as error:
        PythonModuleStepSchema.model_validate(
            add_step(inputs={"slot": {"type": "local"}}, outputs={})
        )
    assert "local_name" in str(error.value)


def test_a_local_output_does_not_exist():
    with pytest.raises(ValidationError):
        PythonModuleStepSchema.model_validate(
            add_step(inputs={}, outputs={"x": {"type": "local", "local_name": "x"}})
        )


def test_a_sequence_declares_its_parameters_by_name():
    document = {
        "sequence_name": "AIO_Tests",
        "parameters": ["slot", "mode"],
        "steps": [{"steptype": "wait", "step_name": "W", "wait_time": 0}],
    }
    assert SequenceSchema.model_validate(document).parameters == ["slot", "mode"]


@pytest.mark.parametrize("parameters", [["slot", "slot"], [""], [3]])
def test_bad_parameter_lists_are_refused(parameters):
    document = {
        "sequence_name": "S",
        "parameters": parameters,
        "steps": [{"steptype": "wait", "step_name": "W", "wait_time": 0}],
    }
    with pytest.raises(ValidationError):
        SequenceSchema.model_validate(document)


def test_a_sequence_call_may_carry_inputs():
    call = {
        "steptype": "sequence",
        "sequence_name": "AIO_Tests",
        "inputs": {"slot": {"indexed": [1, 2, 4]}, "mode": "fast"},
    }
    SequenceStepSchema.model_validate(call)
