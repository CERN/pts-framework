# SPDX-FileCopyrightText: 2025 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
Unit tests for the Recipe module (src/pypts/recipe/).

The layer under test is pure data: parse a multi-document YAML file into
Recipe -> Sequence -> Step objects, refuse anything malformed, execute
nothing. The format rules live in recipe_schema.py (the constants and
the Pydantic models that check them), and the parser raises one
RecipeError naming every problem at once - so CORE has exactly
one type to catch, and every one of the old loader's silent mistakes
(skipped unnamed sequences, last-wins duplicates) is a loud error here.

The fixture is data/wait_recipe.yml - the smallest recipe that runs.
"""

import logging
import subprocess
import sys
from pathlib import Path

import pytest

from pypts.messages.common_messages import ResultType
from pypts.recipe import step_source
from pypts.recipe.recipe import Recipe, RecipeError, Sequence
from pypts.recipe.recipe_parser import current_recipe_version
from pypts.recipe.recipe_schema import REMOVED_SEQUENCE_KEYS
from pypts.step.python_module_step import PythonModuleStep
from pypts.step.runtime import Runtime
from pypts.step.sequence_step import SequenceStep
from pypts.step.step import real_step_results, run_sequence
from pypts.step.wait_step import WaitStep

WAIT_RECIPE = Path(__file__).parent / "data" / "wait_recipe.yml"
DEMOS = Path(__file__).parents[2] / "resources" / "recipes"
PYTHONMODULE_DEMO = DEMOS / "pythonmodulestep_recipes" / "pythonmodulestep_demo.yml"
INDEXED_DEMO = DEMOS / "indexedstep_recipes" / "indexedstep_demo.yml"
USER_INTERACTION_DEMO = DEMOS / "userinteractionstep_recipes" / "userinteractionstep_demo.yml"
USER_WRITE_DEMO = DEMOS / "userwritestep_recipes" / "userwritestep_demo.yml"
USER_LOADING_DEMO = DEMOS / "userloadingstep_recipes" / "userloadingstep_demo.yml"
SEQUENCE_DEMO = DEMOS / "sequencestep_recipes" / "sequencestep_demo.yml"
WAIT_DEMO = DEMOS / "waitstep_recipes" / "wait_recipe.yml"
HAL_DEMO = DEMOS / "HAL_recipes" / "hal_demo.yml"
METEO_DEMO = DEMOS / "HAL_recipes" / "meteo_demo.yml"
BENCH_DEMO = DEMOS / "HAL_recipes" / "bench_demo.yml"
STEPIMAGE_DEMO = DEMOS / "stepimage_recipes" / "stepimage_demo.yml"
AUTOMATED_SHOWCASE = DEMOS / "showcase_recipes" / "showcase_automated.yml"
FULL_SHOWCASE = DEMOS / "showcase_recipes" / "showcase_full.yml"

#: The pypts this suite runs against, which is what a recipe declares to
#: match it. Asked rather than written out, so the fixtures do not start
#: warning the day the framework's minor version moves.
CURRENT_VERSION = current_recipe_version() or "0.2"

#: A minimal, valid recipe as text, so a test can break one thing at a time.
#: Only the two required header fields and the two required sequence ones
#: are here - every optional field is left out and the parser assumes it.
VALID = f"""\
name: Wait demo
version: {CURRENT_VERSION}
main_sequence: Main
---
sequence_name: Main
steps:
  - steptype: Wait
    step_name: Only wait
    wait_time: '0.01'
"""


def test_recipe_is_parsed_from_yaml():
    recipe = Recipe.from_file(str(WAIT_RECIPE))

    assert recipe.name == "Wait demo"
    assert recipe.version == CURRENT_VERSION
    assert recipe.main_sequence == "Main"
    assert recipe.globals == {}
    assert recipe.file_name == "wait_recipe.yml"
    assert list(recipe.sequences) == ["Main"]

    main = recipe.sequences["Main"]
    assert isinstance(main, Sequence)
    assert [step.name for step in main.steps] == ["First wait", "Second wait"]
    assert all(isinstance(step, WaitStep) for step in main.steps)
    assert main.teardown_steps == []


def test_setup_steps_is_refused_with_what_to_do_instead():
    """`setup_steps` ran in front of `steps` and meant nothing else. It is
    gone; a recipe still spelling it used to load without its setup."""
    text = VALID.replace(
        "steps:\n",
        """\
setup_steps:
  - steptype: Wait
    step_name: Warm up
    wait_time: '0'
steps:
""",
    )
    with pytest.raises(RecipeError) as error:
        Recipe.from_yaml_text(text)

    assert REMOVED_SEQUENCE_KEYS["setup_steps"] in str(error.value)


def test_a_misspelled_sequence_key_is_refused():
    """`teardown_step` for `teardown_steps` used to load with no teardown."""
    text = VALID + "teardown_step:\n  - steptype: Wait\n    step_name: Off\n    wait_time: '0'\n"

    with pytest.raises(RecipeError) as error:
        Recipe.from_yaml_text(text)

    assert "teardown_step: Extra inputs are not permitted" in str(error.value)


def test_a_misspelled_header_key_is_refused():
    """`main_sequnce` used to load and run the first sequence instead."""
    text = VALID.replace("main_sequence: Main", "main_sequnce: Main")

    with pytest.raises(RecipeError) as error:
        Recipe.from_yaml_text(text)

    assert "main_sequnce: Extra inputs are not permitted" in str(error.value)


def test_recipe_is_data_only_and_carries_no_execution_logic():
    """The old Recipe mixed data, engine and events - the split is the point of the port."""
    assert not hasattr(Recipe, "run")
    assert not hasattr(Sequence, "run")
    # In a fresh interpreter (this suite has long since imported everything),
    # importing the recipe layer must not pull in the Sequencer.
    check = "import sys, pypts.recipe.recipe; sys.exit('pypts.sequencer' in sys.modules)"
    subprocess.run([sys.executable, "-c", check], check=True)


def test_a_missing_recipe_file_is_a_recipe_error():
    with pytest.raises(RecipeError, match="no_such_file"):
        Recipe.from_file("no_such_file.yml")


def test_unparseable_yaml_is_a_recipe_error():
    with pytest.raises(RecipeError):
        Recipe.from_yaml_text("name: [unclosed")


def test_an_empty_file_is_a_recipe_error():
    with pytest.raises(RecipeError):
        Recipe.from_yaml_text("")


def test_the_only_required_header_field_is_name():
    broken = "\n".join(line for line in VALID.splitlines() if not line.startswith("name:"))
    with pytest.raises(RecipeError, match="name"):
        Recipe.from_yaml_text(broken)


def test_optional_header_fields_get_their_defaults():
    """VALID carries no description and no globals - the rules fill them in.
    `version` is not among them: it is required, and has its own tests below."""
    recipe = Recipe.from_yaml_text(VALID)
    assert recipe.description == ""
    assert recipe.globals == {}
    # The convention the framework proposes, and the only place it is
    # spelled: a recipe that says nothing reports its serial_number global.
    assert recipe.report_metadata == ("serial_number",)


@pytest.mark.parametrize("written", ["5", "[1, 2]", "'text'"])
def test_globals_that_are_not_a_mapping_are_refused_at_load(written):
    """`globals: 5` used to load and only fail when a run started."""
    text = VALID.replace("name: ", f"globals: {written}\nname: ", 1)

    with pytest.raises(RecipeError, match="header: globals: Input should be a valid dictionary"):
        Recipe.from_yaml_text(text)


def test_globals_written_as_a_mapping_load():
    text = VALID.replace("name: ", "globals:\n  limit: 5\n  unit: V\nname: ", 1)

    assert Recipe.from_yaml_text(text).globals == {"limit": 5, "unit": "V"}


def test_an_empty_globals_line_means_no_globals():
    text = VALID.replace("name: ", "globals:\nname: ", 1)

    assert Recipe.from_yaml_text(text).globals == {}


@pytest.mark.parametrize("field", ["name", "description", "main_sequence"])
def test_a_single_value_header_field_written_as_a_list_is_refused(field):
    lines = [line for line in VALID.splitlines() if not line.startswith(f"{field}:")]
    text = "\n".join([f"{field}: [a, b]", *lines])

    with pytest.raises(RecipeError, match=f"header: {field}: Input should be a valid string"):
        Recipe.from_yaml_text(text)


def test_every_header_problem_is_named_in_one_error():
    text = VALID.replace("name: Wait demo", "name: [a]\nglobals: 5", 1)

    with pytest.raises(RecipeError) as raised:
        Recipe.from_yaml_text(text)

    assert "header: name: Input should be a valid string" in str(raised.value)
    assert "header: globals: Input should be a valid dictionary" in str(raised.value)


def test_a_recipe_may_name_its_own_report_metadata():
    """A convention, not a policy - a recipe testing cables names its own."""
    recipe = Recipe.from_yaml_text(
        VALID.replace("name: ", "report_metadata: [batch_id, operator]\nname: ", 1)
    )
    assert recipe.report_metadata == ("batch_id", "operator")


def test_a_recipe_may_report_no_metadata_at_all():
    recipe = Recipe.from_yaml_text(
        VALID.replace("name: ", "report_metadata: []\nname: ", 1)
    )
    assert recipe.report_metadata == ()


def test_report_metadata_must_be_a_list_of_names():
    """They become CSV columns, so a column called `3` is refused at load time."""
    with pytest.raises(RecipeError, match="report_metadata"):
        Recipe.from_yaml_text(
            VALID.replace("name: ", "report_metadata: 3\nname: ", 1)
        )
    with pytest.raises(RecipeError, match="report_metadata"):
        Recipe.from_yaml_text(
            VALID.replace("name: ", "report_metadata: [3]\nname: ", 1)
        )


def test_optional_sequence_fields_get_their_defaults():
    main = Recipe.from_yaml_text(VALID).sequences["Main"]
    assert main.description == ""
    assert main.teardown_steps == []
    # `parameters` and `outputs` were the declared interface of a subsequence,
    # and `locals` was a scope per sequence. All three are gone: a sequence is
    # a name and an ordered list of steps.
    assert not hasattr(main, "parameters")
    assert not hasattr(main, "outputs")
    assert not hasattr(main, "locals")


def test_an_optional_key_written_without_a_value_counts_as_absent():
    """YAML reads a bare `teardown_steps:` line as None - that means the
    default, not None."""
    text = VALID.replace("sequence_name: Main", "sequence_name: Main\nteardown_steps:")
    main = Recipe.from_yaml_text(text).sequences["Main"]
    assert main.teardown_steps == []


def test_an_omitted_main_sequence_means_the_first_sequence_in_the_file():
    text = "\n".join(
        line for line in VALID.splitlines() if not line.startswith("main_sequence:")
    )
    recipe = Recipe.from_yaml_text(text)
    assert recipe.main_sequence == "Main"


def test_the_recipe_language_is_case_insensitive():
    """Keys and structural values may be spelled in any case."""
    text = f"""\
NAME: Wait demo
Version: {CURRENT_VERSION}
Main_Sequence: MAIN
---
Sequence_Name: Main
STEPS:
  - StepType: WAIT
    Step_Name: Only wait
    Wait_Time: '0.01'
"""
    recipe = Recipe.from_yaml_text(text)
    assert recipe.name == "Wait demo"
    assert recipe.main_sequence == "Main"
    assert [step.name for step in recipe.sequences["Main"].steps] == ["Only wait"]


def test_mapping_configs_are_case_insensitive_but_entry_names_keep_theirs():
    """`Type: EQUALS` is fine; entry names become keyword arguments and output
    keys, so they are the user's case-sensitive namespace."""
    text = f"""\
name: Demo
version: {CURRENT_VERSION}
---
sequence_name: Main
steps:
  - steptype: PythonModule
    step_name: Add
    module: example_tests.py
    method_name: add
    Inputs:
      a: 2
      B: {{Type: GLOBAL, Global_Name: rig}}
    Outputs:
      sum: {{Type: EQUALS, value: 5}}
"""
    step = Recipe.from_yaml_text(text).sequences["Main"].steps[0]
    assert step.inputs == {"a": 2, "B": {"type": "global", "global_name": "rig"}}
    assert step.outputs == {"sum": {"type": "equals", "value": 5}}


def test_sequence_names_differing_only_by_case_are_duplicates():
    """main_sequence finds its sequence case-insensitively, so names that
    collide without case would make the lookup ambiguous."""
    header, sequence = VALID.split("---")
    doubled = (
        header
        + "---"
        + sequence
        + "---"
        + sequence.replace("sequence_name: Main", "sequence_name: MAIN")
    )
    with pytest.raises(RecipeError, match="duplicate"):
        Recipe.from_yaml_text(doubled)


def test_a_sequence_without_a_name_is_refused():
    """The old loader logged and silently skipped it."""
    broken = VALID.replace("sequence_name: Main", "description_only: oops")
    with pytest.raises(RecipeError, match="sequence_name"):
        Recipe.from_yaml_text(broken)


def test_a_duplicate_sequence_name_is_refused():
    """The old loader let the last one silently win."""
    header, sequence = VALID.split("---")
    doubled = header + "---" + sequence + "---" + sequence
    with pytest.raises(RecipeError, match="Main"):
        Recipe.from_yaml_text(doubled)


def test_a_recipe_without_sequences_is_refused():
    header = VALID.split("---")[0]
    with pytest.raises(RecipeError, match="no sequence"):
        Recipe.from_yaml_text(header)


def test_a_missing_main_sequence_is_refused():
    broken = VALID.replace("main_sequence: Main", "main_sequence: Missing")
    with pytest.raises(RecipeError, match="Missing"):
        Recipe.from_yaml_text(broken)


def test_an_unknown_steptype_names_itself_and_the_sequence():
    broken = VALID.replace("steptype: Wait", "steptype: PythonModul")
    with pytest.raises(RecipeError, match="pythonmodul") as excinfo:
        Recipe.from_yaml_text(broken)
    assert "Main" in str(excinfo.value)


def test_an_unknown_step_key_is_refused_with_context():
    """Every YAML key is a constructor argument, so a typo fails at load time."""
    broken = VALID.replace("step_name: Only wait", "step_name: Only wait\n    stepp_skip: true")
    with pytest.raises(RecipeError, match=r"Only wait|Main"):
        Recipe.from_yaml_text(broken)


def test_a_sequence_missing_its_steps_is_refused():
    broken = VALID.split("---")[0] + "---\nsequence_name: Main\n"
    with pytest.raises(RecipeError, match="steps"):
        Recipe.from_yaml_text(broken)


def test_a_sequence_with_an_empty_step_list_is_refused():
    """A sequence exists to run something - `steps: []` is not a sequence."""
    broken = VALID.split("---")[0] + "---\nsequence_name: Main\nsteps: []\n"
    with pytest.raises(RecipeError, match="steps: List should have at least 1 item"):
        Recipe.from_yaml_text(broken)


def test_steptype_specific_required_fields_are_enforced():
    """recipe_schema.STEP_TYPE_REQUIRED: a Wait needs wait_time, a PythonModule
    needs module and method_name."""
    broken = VALID.replace("    wait_time: '0.01'\n", "")
    with pytest.raises(RecipeError, match="wait_time"):
        Recipe.from_yaml_text(broken)

    broken = VALID.replace(
        "  - steptype: Wait\n    step_name: Only wait\n    wait_time: '0.01'\n",
        "  - steptype: PythonModule\n    step_name: No module\n",
    )
    with pytest.raises(RecipeError, match="module") as excinfo:
        Recipe.from_yaml_text(broken)
    assert "method_name" in str(excinfo.value)


USER_LOADING_STEP = """\
  - steptype: userloading
    step_name: pick_calibration_file
    message: Select the calibration file for this unit.
    outputs:
      output: {type: global, global_name: calibration_file}
"""


def test_a_user_loading_step_loads_and_selects_a_file_by_default():
    from pypts.step.user_loading_step import UserLoadingStep

    text = VALID + USER_LOADING_STEP
    step = Recipe.from_yaml_text(text).sequences["Main"].steps[1]

    assert isinstance(step, UserLoadingStep)
    assert step.select == "file"
    assert step.image_path is None
    assert step.outputs == {"output": {"type": "global", "global_name": "calibration_file"}}


def test_a_user_loading_step_accepts_folder_in_any_case():
    text = VALID + USER_LOADING_STEP + "    select: Folder\n"
    step = Recipe.from_yaml_text(text).sequences["Main"].steps[1]
    assert step.select == "folder"


def test_a_user_loading_step_with_an_unknown_select_is_refused():
    text = VALID + USER_LOADING_STEP + "    select: directory\n"
    with pytest.raises(RecipeError, match="'select' must be 'file' or 'folder'") as excinfo:
        Recipe.from_yaml_text(text)
    assert "pick_calibration_file" in str(excinfo.value)


def test_a_user_loading_step_needs_a_message():
    text = VALID + "  - steptype: UserLoading\n    step_name: pick\n"
    with pytest.raises(RecipeError, match="message"):
        Recipe.from_yaml_text(text)


def test_every_problem_is_reported_in_one_error():
    """The validator collects; the user fixes the file in one round trip."""
    broken = "\n".join(
        line
        for line in VALID.splitlines()
        if not line.startswith("name:") and "wait_time" not in line
    )
    with pytest.raises(RecipeError) as excinfo:
        Recipe.from_yaml_text(broken)
    message = str(excinfo.value)
    assert "name" in message
    assert "wait_time" in message


def test_steptype_value_is_case_insensitive_pascal_case():
    """PythonModule (Pascal case) must parse the same as pythonmodule (lowercase)."""
    text = f"""\
name: Demo
version: {CURRENT_VERSION}
---
sequence_name: Main
steps:
  - steptype: PythonModule
    step_name: Mod
    module: example_tests.py
    method_name: add
"""
    recipe = Recipe.from_yaml_text(text)
    assert recipe.sequences["Main"].steps[0].name == "Mod"


# How a problem reads: Pydantic's own message, with a location an author can
# find - steps counted from 1 as the step table counts them, the step named.


def _problem(text: str) -> str:
    with pytest.raises(RecipeError) as excinfo:
        Recipe.from_yaml_text(text)
    return str(excinfo.value)


def test_a_step_problem_names_the_sequence_the_position_and_the_step():
    message = _problem(VALID.replace("    wait_time: '0.01'\n", ""))
    assert "sequence 'Main', steps[1] 'Only wait': wait_time: Field required" in message


def test_a_header_problem_names_the_field():
    message = _problem(VALID.replace("name: Wait demo", "name: [a]", 1))
    assert "header: name: Input should be a valid string" in message


def test_an_unknown_steptype_lists_the_ones_that_exist():
    message = _problem(VALID.replace("steptype: Wait", "steptype: PythonModul"))
    expected = "sequence 'Main', steps[1] 'Only wait': steptype 'pythonmodul' is not one of: "
    assert expected in message
    assert "'pythonmodule'" in message


def test_a_typo_in_a_step_key_is_named_before_anything_is_built():
    typo = "step_name: Only wait\n    skipp: true"
    message = _problem(VALID.replace("step_name: Only wait", typo))
    assert "steps[1] 'Only wait': skipp: Extra inputs are not permitted" in message


def _valid_with_outputs(output: str) -> str:
    """VALID with its Wait swapped for a UserWrite carrying `output` - a Wait refuses outputs."""
    step = "  - steptype: UserWrite\n    step_name: Only wait\n    message: m\n"
    return VALID.replace(
        "  - steptype: Wait\n    step_name: Only wait\n    wait_time: '0.01'\n",
        step + output,
    )


def test_a_nested_problem_reads_without_the_union_tag():
    text = _valid_with_outputs("    outputs:\n      r: {type: range, min: 1}\n")
    assert "steps[1] 'Only wait': outputs -> r -> max: Field required" in _problem(text)


def test_an_output_named_like_its_type_keeps_its_name():
    text = _valid_with_outputs("    outputs:\n      range: {type: range, min: 1}\n")
    assert "steps[1] 'Only wait': outputs -> range -> max: Field required" in _problem(text)


def test_a_template_problem_reads_as_the_template_s():
    text = INDEXED.replace("      method_name: add\n", "")
    assert "steps[1] 'Add numbers': template -> method_name: Field required" in _problem(text)


def test_a_numeric_output_name_reads_as_a_name():
    """`1:` under outputs is a key, not a list position - and its union tag still goes."""
    text = _valid_with_outputs("    outputs:\n      1: {type: equals}\n")
    assert "steps[1] 'Only wait': outputs -> 1 -> value: Field required" in _problem(text)


def test_steps_written_without_the_dash_are_not_a_list():
    """recipe_guide.html §12: forgetting `-` turns the step into the list's own mapping."""
    text = VALID.replace("  - steptype: Wait\n    step_name", "  steptype: Wait\n  step_name")
    text = text.replace("    wait_time: '0.01'", "  wait_time: '0.01'")
    assert "sequence 'Main': steps: Input should be a valid list" in _problem(text)


def test_the_recipe_guide_s_example_recipe_loads():
    """recipe_guide.html §2 shows one whole recipe; an author copies it, so it must load."""
    import html
    import re

    guide_path = Path(__file__).parents[2] / "docs" / "Usage_manuals" / "recipe_guide.html"
    guide = guide_path.read_text(encoding="utf-8")
    found = re.search(r'<code class="language-yaml" id="guide-example">(.*?)</code>', guide, re.S)
    assert found, "recipe_guide.html has no example marked id=\"guide-example\""
    recipe = Recipe.from_yaml_text(html.unescape(found.group(1)))
    assert list(recipe.sequences) == ["Main", "Power off"]
    assert recipe.main_sequence == "Main"


def test_a_bare_steptype_reads_as_a_missing_one():
    """`steptype:` with nothing after it is not a steptype called 'None'."""
    text = VALID.replace("steptype: Wait", "steptype:")
    assert "steps[1] 'Only wait': steptype: Field required" in _problem(text)


def test_a_bare_output_type_reads_as_a_missing_one():
    text = _valid_with_outputs("    outputs:\n      r: {type: }\n")
    assert "steps[1] 'Only wait': outputs -> r -> type: Field required" in _problem(text)


def test_a_parameter_set_that_is_not_a_mapping_names_no_python_class():
    second_set = "      - inputs: {a: 2, b: 3}\n        expect: {sum: 5}\n"
    message = _problem(INDEXED.replace(second_set, "      - 5\n"))
    assert "parameter_sets[2]: Input should be a valid dictionary" in message
    assert "ParameterSet" not in message


def test_a_parameter_set_is_counted_from_one():
    text = INDEXED.replace("      - inputs: {a: 2, b: 3}\n", "      - bogus: {a: 2, b: 3}\n")
    message = _problem(text)
    assert "steps[1] 'Add numbers': parameter_sets[2] -> bogus: Extra inputs" in message


def test_a_sequence_step_names_the_sequence_it_calls():
    text = VALID + "  - steptype: Sequence\n    sequence_name: Other\n    step_name: x\n"
    assert "steps[2] 'Other': step_name: a Sequence step is named after" in _problem(text)


def test_a_problem_in_a_document_without_a_name_says_which_document():
    message = _problem(VALID.replace("sequence_name: Main", "description_only: oops"))
    assert "document 2: sequence_name: Field required" in message


def test_a_numeric_version_loads():
    """`version: 0.2` is a float to YAML - every demo recipe writes it that way."""
    text = VALID.replace(f"version: {CURRENT_VERSION}", "version: 0.2", 1)
    assert Recipe.from_yaml_text(text).version == "0.2"


def test_a_numeric_global_name_is_the_same_global_everywhere():
    """A global is looked up by plain dict key, so a name is kept as written - in the
    header, in an input and in an output alike - or the run misses what the file says."""
    text = f"""\
name: Demo
version: {CURRENT_VERSION}
globals: {{7: start}}
---
sequence_name: Main
steps:
  - steptype: PythonModule
    step_name: p
    module: m.py
    method_name: f
    inputs: {{x: {{type: global, global_name: 7}}}}
    outputs: {{0: {{type: global, global_name: 7}}}}
"""
    recipe = Recipe.from_yaml_text(text)
    step = recipe.sequences["Main"].steps[0]

    assert step.process_inputs(Runtime(globals=dict(recipe.globals))) == {"x": "start"}
    assert step.outputs == {0: {"type": "global", "global_name": 7}}


def test_a_bare_skip_on_an_indexed_step_leaves_the_template_s_own():
    """A bare `skip:` is no skip; the generated steps keep whatever the template says."""
    text = INDEXED.replace(
        "      method_name: add\n", "      method_name: add\n      skip: true\n"
    ).replace("    step_name: Add numbers\n", "    step_name: Add numbers\n    skip:\n")
    steps = Recipe.from_yaml_text(text).sequences["Main"].steps
    assert [step.skip for step in steps] == [True, True]


def test_to_summary_covers_every_step_that_will_emit_events():
    """The summary is what pre-fills a frontend's step table, and teardown
    steps emit StepStarted/StepFinished too - so they must have rows."""
    text = (
        VALID
        + """\
teardown_steps:
  - steptype: Wait
    step_name: Cool down
    wait_time: '0'
"""
    )
    recipe = Recipe.from_yaml_text(text)

    summaries = recipe.to_summary()
    assert [s.sequence_name for s in summaries] == ["Main"]
    steps = summaries[0].steps
    assert [s.step_name for s in steps] == ["Only wait", "Cool down"]
    real = recipe.sequences["Main"]
    assert [s.step_id for s in steps] == [step.id for step in real.steps + real.teardown_steps]


def test_the_pythonmodule_demo_recipe_parses_and_knows_its_folder():
    """resources/recipes/pythonmodulestep_recipes/pythonmodulestep_demo.yml is the PythonModule
    showcase and the reference for the simplified format; its `module:`
    entries resolve against base_dir, which from_file must set."""
    recipe = Recipe.from_file(str(PYTHONMODULE_DEMO))

    assert recipe.name == "PythonModule demo"
    # The demo omits main_sequence - the first sequence is the one.
    assert recipe.main_sequence == "Main"
    names = [step.name for step in recipe.sequences["Main"].steps]
    assert names == [
        "Add numbers",
        "Measure voltage",
        "Even check (fails on purpose)",
        "Greet the operator",
    ]
    assert recipe.base_dir == str(PYTHONMODULE_DEMO.resolve().parent)


def test_the_indexed_demo_recipe_expands_every_parameter_set():
    """resources/recipes/indexedstep_recipes/indexedstep_demo.yml is the Indexed showcase: two
    authored steps, thirteen real ones, each named after its own parameters
    and none of them an Indexed step by the time the Sequencer sees it."""
    recipe = Recipe.from_file(str(INDEXED_DEMO))

    steps = recipe.sequences["Main"].steps
    assert [step.name for step in steps] == [
        "Add numbers [a=1, b=1]",
        "Add numbers [a=2, b=3]",
        "Add numbers [a=10, b=5]",
        "Add numbers [a=0, b=0]",
        "Add numbers [a=-4, b=4]",
        "Add numbers [a=100, b=250]",
        "Add numbers [a=7, b=8]",
        "Add numbers [a=-6, b=-9]",
        "Add numbers [a=1.5, b=2.5]",
        "Add numbers [a=6, b=7]",
        "Even check [number=2]",
        "Even check [number=4]",
        "Even check [number=7]",
    ]
    assert all(isinstance(step, PythonModuleStep) for step in steps)
    # The template's shared outputs reached every generated step.
    assert steps[-1].outputs == {"even": {"type": "passfail"}}


def test_the_user_interaction_demo_recipe_parses():
    """resources/recipes/userinteractionstep_recipes/userinteractionstep_demo.yml is the
    UserInteraction showcase; the last step reads back the answer the fourth one stored."""
    recipe = Recipe.from_file(str(USER_INTERACTION_DEMO))

    steps = recipe.sequences["Main"].steps
    assert [step.name for step in steps] == [
        "Check the indicator",
        "Connect the DUT",
        "Confirm the fixture is closed",
        "Which port",
        "Report the port",
    ]
    assert steps[2].options == ("Confirm",)
    assert steps[2].outputs == {"output": {"type": "equals", "value": "Confirm"}}
    assert steps[3].outputs == {"output": {"type": "global", "global_name": "port"}}
    assert steps[4].inputs == {"name": {"type": "global", "global_name": "port"}}


def test_the_user_write_demo_recipe_parses():
    """resources/recipes/userwritestep_recipes/userwritestep_demo.yml is the UserWrite
    showcase, and the worked example behind best_practices.md: the first step is
    named get_serial_number and writes the global the header names."""
    recipe = Recipe.from_file(str(USER_WRITE_DEMO))

    assert recipe.report_metadata == ("serial_number",)
    steps = recipe.sequences["Main"].steps
    assert [step.name for step in steps] == [
        "get_serial_number",
        "Read the meter",
        "Report the serial number",
    ]
    assert steps[0].outputs == {
        "output": {"type": "global", "global_name": "serial_number"}
    }
    # The last step reads back what the first one wrote - the whole point of
    # storing an answer.
    assert steps[2].inputs == {
        "name": {"type": "global", "global_name": "serial_number"}
    }


def test_the_user_loading_demo_recipe_parses():
    """resources/recipes/userloadingstep_recipes/userloadingstep_demo.yml is the UserLoading
    showcase: a file pick and a folder pick, each stored in a global that a
    later PythonModule step reads."""
    recipe = Recipe.from_file(str(USER_LOADING_DEMO))

    steps = recipe.sequences["Main"].steps
    assert [step.name for step in steps] == [
        "pick_calibration_file",
        "Pick the dump folder",
        "Check the calibration file",
        "Count the dump folder",
    ]
    assert [type(step).__name__ for step in steps] == [
        "UserLoadingStep",
        "UserLoadingStep",
        "PythonModuleStep",
        "PythonModuleStep",
    ]
    # `select: Folder` in the file - lowercased when the step is built.
    assert steps[0].select == "file"
    assert steps[1].select == "folder"
    assert steps[0].outputs == {
        "output": {"type": "global", "global_name": "calibration_file"}
    }
    assert steps[2].inputs == {
        "path": {"type": "global", "global_name": "calibration_file"}
    }
    assert steps[3].inputs == {"path": {"type": "global", "global_name": "dump_folder"}}


def test_the_sequence_demo_recipe_builds_its_call_tree():
    """resources/recipes/sequencestep_recipes/sequencestep_demo.yml is the Sequence
    showcase: main calls groups, one of them twice, groups nest, an Indexed step
    expands inside a group and a group is called from teardown."""
    main = Recipe.from_file(str(SEQUENCE_DEMO)).sequences["Main"]

    assert [step.name for step in main.steps] == [
        "Warm up",
        "PowerCycle",
        "Calibrate",
        "PowerCycle",
        "Optional checks",
    ]
    first_cycle, calibrate, second_cycle = main.steps[1], main.steps[2], main.steps[3]
    assert first_cycle.sequence is not second_cycle.sequence
    assert [step.name for step in first_cycle.sequence.steps] == ["Power off", "Settle"]
    assert calibrate.description.startswith("Written on the call")
    assert len(calibrate.sequence.steps) == 3
    assert [step.name for step in main.teardown_steps] == ["Shutdown"]


def test_the_sequence_demo_recipe_runs_to_its_intended_verdicts():
    """Headless, it runs end to end: every group passes except Calibrate, whose
    deliberate FAIL makes the run FAIL; the skipped group still tidies up."""
    recipe = Recipe.from_file(str(SEQUENCE_DEMO))
    runtime = Runtime(base_dir=recipe.base_dir)

    result, results = run_sequence(runtime, recipe.sequences["Main"])

    assert result is ResultType.FAIL
    assert [(r.step.name, r.result) for r in results] == [
        ("Warm up", ResultType.DONE),
        ("PowerCycle", ResultType.PASS),
        ("Calibrate", ResultType.FAIL),
        ("PowerCycle", ResultType.PASS),
        ("Optional checks", ResultType.DONE),
        ("Shutdown", ResultType.DONE),
    ]
    skipped = results[4].subresults
    assert [(r.step.name, r.result) for r in skipped] == [
        ("Even check", ResultType.SKIP),
        ("Tidy up", ResultType.DONE),
    ]
    assert len(real_step_results(results)) == 15


def every_step_type(steps):
    """The class names of these steps and of every step a Sequence step under them calls."""
    names = set()
    for step in steps:
        names.add(type(step).__name__)
        if isinstance(step, SequenceStep):
            names |= every_step_type(step.sequence.steps + step.sequence.teardown_steps)
    return names


#: Each showcase group, and the demo whose steps it holds: (file, sequence, how many steps).
SHOWCASE_GROUPS = {
    "Wait steps": (WAIT_DEMO, "Main", None),
    "PythonModule steps": (PYTHONMODULE_DEMO, "Main", None),
    "Indexed steps": (INDEXED_DEMO, "Main", None),
    "Sequence steps": (SEQUENCE_DEMO, "Main", None),
    "Step pictures": (STEPIMAGE_DEMO, "Main", None),
    # Only the loopback step: the SSH one needs a host of the bench's own.
    "HAL loopback": (HAL_DEMO, "Main", 1),
    "Meteo": (METEO_DEMO, "Main", None),
    "UserWrite steps": (USER_WRITE_DEMO, "Main", None),
    "UserInteraction steps": (USER_INTERACTION_DEMO, "Main", None),
    "UserLoading steps": (USER_LOADING_DEMO, "Main", None),
}

MANUAL_GROUPS = {"UserWrite steps", "UserInteraction steps", "UserLoading steps"}


def test_the_full_showcase_calls_every_demo_and_builds_every_step_type():
    """resources/recipes/showcase_recipes/showcase_full.yml is the one run that
    exercises everything - each demo a group called from Main."""
    recipe = Recipe.from_file(str(FULL_SHOWCASE))
    main = recipe.sequences["Main"]

    assert [step.name for step in main.steps] == [
        "UserWrite steps",
        "Wait steps",
        "PythonModule steps",
        "Indexed steps",
        "Sequence steps",
        "Step pictures",
        "HAL loopback",
        "Meteo",
        "UserInteraction steps",
        "UserLoading steps",
    ]
    # Indexed is gone by build time: its sets became ordinary steps.
    assert every_step_type(main.steps) == {
        "SequenceStep",
        "WaitStep",
        "PythonModuleStep",
        "UserWriteStep",
        "UserInteractionStep",
        "UserLoadingStep",
    }
    assert recipe.report_metadata == ("serial_number",)


def test_the_automated_showcase_is_the_full_one_without_a_question():
    """showcase_automated.yml runs headless: the full showcase's groups, in the
    same order, less the three that ask the operator."""
    automated = Recipe.from_file(str(AUTOMATED_SHOWCASE)).sequences["Main"]
    full = Recipe.from_file(str(FULL_SHOWCASE)).sequences["Main"]

    assert [step.name for step in automated.steps] == [
        step.name for step in full.steps if step.name not in MANUAL_GROUPS
    ]
    assert every_step_type(automated.steps) == {"SequenceStep", "WaitStep", "PythonModuleStep"}


@pytest.mark.parametrize("showcase", [AUTOMATED_SHOWCASE, FULL_SHOWCASE], ids=lambda p: p.stem)
def test_each_showcase_group_holds_the_steps_of_its_demo(showcase):
    """The showcases copy the demos; this is what notices when a demo changes
    and the copy does not. Compared after the build, so Indexed sets and the
    groups a Sequence step calls are compared too. Descriptions may differ -
    a demo's Main is a group in the showcase, and some say so.

    The groups in CORRECTED_GROUPS are compared by structure only - step
    types and nesting - because the showcases fix the demos' deliberate FAILs,
    which changes names and values there."""
    main = Recipe.from_file(str(showcase)).sequences["Main"]

    def shape(steps, with_values):
        rows = []
        for step in steps:
            if with_values:
                rows.append(
                    (
                        type(step).__name__,
                        step.name,
                        getattr(step, "inputs", None),
                        getattr(step, "outputs", None),
                    )
                )
            else:
                rows.append(type(step).__name__)
            if isinstance(step, SequenceStep):
                rows.append(
                    shape(step.sequence.steps + step.sequence.teardown_steps, with_values)
                )
        return rows

    for call in main.steps:
        demo_file, demo_sequence, count = SHOWCASE_GROUPS[call.name]
        demo = Recipe.from_file(str(demo_file)).sequences[demo_sequence]
        demo_steps = demo.steps[:count] + demo.teardown_steps
        group = call.sequence
        with_values = call.name not in CORRECTED_GROUPS
        group_shape = shape(group.steps + group.teardown_steps, with_values)
        assert group_shape == shape(demo_steps, with_values), call.name


#: The showcase groups whose demos carry a deliberate FAIL, corrected in the showcases.
CORRECTED_GROUPS = {"PythonModule steps", "Indexed steps", "Sequence steps"}


@pytest.mark.parametrize("showcase", [AUTOMATED_SHOWCASE, FULL_SHOWCASE], ids=lambda p: p.stem)
def test_the_showcases_carry_no_deliberate_fail(showcase):
    """What the showcases changed from the demos: every value that failed on
    purpose now passes. Checked on the built steps, by running the example
    functions the same way the step would."""
    import importlib.util

    module_path = DEMOS / "common" / "example_tests.py"
    spec = importlib.util.spec_from_file_location("example_tests", module_path)
    example_tests = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(example_tests)

    def python_steps(steps):
        found = []
        for step in steps:
            if isinstance(step, SequenceStep):
                found.extend(python_steps(step.sequence.steps + step.sequence.teardown_steps))
            elif isinstance(step, PythonModuleStep):
                found.append(step)
        return found

    main = Recipe.from_file(str(showcase)).sequences["Main"]
    checked = 0
    for call in main.steps:
        if call.name not in CORRECTED_GROUPS:
            continue
        for step in python_steps([call]):
            if step.method_name not in ("add", "is_even"):
                continue
            checked += 1
            returned = getattr(example_tests, step.method_name)(**step.inputs)
            for name, check in step.outputs.items():
                if check["type"] == "equals":
                    assert returned[name] == check["value"], step.name
                elif check["type"] == "passfail":
                    assert returned[name] is True, step.name
    # The three formerly failing values and the rest of their groups.
    assert checked > 10


def test_the_old_header_keys_are_refused_as_unknown():
    """continue_on_error and recipe_version appear in old example recipes;
    nothing reads them (F1, F2). They are refused like any unknown key: a
    header continue_on_error looked like it ended the run, and never did."""
    text = VALID.replace(
        "name: Wait demo", "name: Wait demo\nrecipe_version: 1.0.0\ncontinue_on_error: true"
    )
    with pytest.raises(RecipeError) as error:
        Recipe.from_yaml_text(text)

    assert "recipe_version: Extra inputs are not permitted" in str(error.value)
    assert "continue_on_error: Extra inputs are not permitted" in str(error.value)


def test_invalid_recipe_never_reaches_the_sequencer(tmp_path):
    """Validation gates execution: CORE refuses the file, reports the error to
    the operator, and sends the Sequencer nothing at all."""
    from test_core import build_core_that_spawns_nothing

    from pypts.messages.core_hmi_communication import LoadRecipe, ModuleErrorReported

    broken_file = tmp_path / "broken.yml"
    broken_file.write_text("description: a recipe with no name\n", encoding="utf-8")
    core = build_core_that_spawns_nothing()

    core.from_hmi.send(LoadRecipe(recipe_path=str(broken_file)))
    core.poll_all_sources()

    assert list(core.to_sequencer.receive()) == []
    to_hmi = list(core.to_hmi.receive())
    assert len(to_hmi) == 1
    assert isinstance(to_hmi[0], ModuleErrorReported)
    assert "name" in to_hmi[0].error.message
    assert core.recipe is None


def test_the_header_version_is_required():
    """A recipe says which pypts it was written for. There is no default:
    an absent version is a file nobody can date."""
    text = VALID.replace(f"version: {CURRENT_VERSION}\n", "")
    with pytest.raises(RecipeError, match="version"):
        Recipe.from_yaml_text(text)


def test_a_version_written_for_another_pypts_is_reported_and_still_loads(caplog):
    """Warn-only for the duration of the refactor: an ERROR in the log, a
    notice for the operator, and the recipe loads unchanged. Nothing edits
    the file. The hard refusal comes with the compatibility policy, ~v1.0.
    """
    text = VALID.replace(f"version: {CURRENT_VERSION}", "version: 9.9")
    with caplog.at_level(logging.ERROR):
        recipe = Recipe.from_yaml_text(text)

    assert recipe.name == "Wait demo"
    assert len(recipe.load_notices) == 1
    assert "9.9" in recipe.load_notices[0]
    complaints = [r.getMessage() for r in caplog.records if "9.9" in r.getMessage()]
    assert len(complaints) == 1


def test_only_major_and_minor_are_compared(caplog):
    """The running version carries a setuptools-scm suffix
    (`0.2.2.dev25+g27956b5f9`) that no recipe could ever match, so the patch
    level and everything after it is not part of the comparison."""
    text = VALID.replace(f"version: {CURRENT_VERSION}", f"version: {CURRENT_VERSION}.7")
    with caplog.at_level(logging.ERROR):
        recipe = Recipe.from_yaml_text(text)
        matching = Recipe.from_yaml_text(VALID)

    assert recipe.load_notices == ()
    assert matching.load_notices == ()
    assert not caplog.records


def test_a_version_that_is_not_a_version_is_reported(caplog):
    """`version: my-recipe-v2` cannot be compared with anything. Saying so
    beats checking nothing and saying nothing."""
    text = VALID.replace(f"version: {CURRENT_VERSION}", "version: my-recipe-v2")
    with caplog.at_level(logging.ERROR):
        recipe = Recipe.from_yaml_text(text)

    assert len(recipe.load_notices) == 1
    assert "my-recipe-v2" in recipe.load_notices[0]
    assert len(caplog.records) == 1


# --------------------------------------------------------------------------
# Indexed steps - expanded while the recipe loads
# --------------------------------------------------------------------------

#: Two parameter sets, the terse spelling indexedstep_demo.yml uses.
INDEXED = f"""\
name: Indexed demo
version: {CURRENT_VERSION}
""" + """\n---
sequence_name: Main
steps:
  - steptype: Indexed
    step_name: Add numbers
    description: Additions with their own expected sums.
    template:
      steptype: PythonModule
      module: example_tests.py
      method_name: add
    parameter_sets:
      - inputs: {a: 1, b: 1}
        expect: {sum: 2}
      - inputs: {a: 2, b: 3}
        expect: {sum: 5}
"""


def test_an_indexed_step_is_expanded_into_real_steps_at_load_time():
    """Nothing loops at run time: the recipe holds N ordinary steps, and the
    Indexed steptype is gone before anything is built."""
    recipe = Recipe.from_yaml_text(INDEXED)

    steps = recipe.sequences["Main"].steps
    assert [step.name for step in steps] == [
        "Add numbers [a=1, b=1]",
        "Add numbers [a=2, b=3]",
    ]
    # A set's inputs are direct values, and a direct value is now the value.
    assert [step.inputs["a"] for step in steps] == [1, 2]
    assert [step.outputs["sum"]["value"] for step in steps] == [2, 5]


def test_continue_on_error_on_the_wrapper_reaches_every_generated_step():
    """"Do not continue past this indexed step" can only be said on the wrapper,
    so it carries to every row - the same way `skip` does."""
    text = INDEXED.replace(
        "    step_name: Add numbers\n", "    step_name: Add numbers\n    continue_on_error: false\n"
    )
    steps = Recipe.from_yaml_text(text).sequences["Main"].steps

    assert len(steps) == 2
    assert [step.continue_on_error for step in steps] == [False, False]


def test_a_step_defaults_to_continuing_past_its_own_error():
    """Unstated in the recipe means True: one bad step does not decide for the
    other nineteen."""
    step = Recipe.from_yaml_text(VALID).sequences["Main"].steps[0]
    assert step.continue_on_error is True


def test_the_dropped_critical_field_is_refused_by_name():
    """`critical` was the old per-step override of a run-wide continue_on_error
    (recipe_guide 9.2). With the flag itself per-step it says the same thing
    twice, so it is gone - and a recipe still spelling it must be told, not
    silently ignored the way the old engine ignored header-level settings."""
    text = VALID.replace("    wait_time: '0.01'\n", "    wait_time: '0.01'\n    critical: true\n")

    with pytest.raises(RecipeError) as error:
        Recipe.from_yaml_text(text)

    assert "critical" in str(error.value)
    assert "Only wait" in str(error.value)


def test_generated_steps_have_ids_of_their_own():
    """The step table is keyed by step id, so N rows need N ids."""
    steps = Recipe.from_yaml_text(INDEXED).sequences["Main"].steps

    assert len({step.id for step in steps}) == len(steps)


def test_an_indexed_step_pre_fills_one_table_row_per_set():
    """What a frontend receives in RecipeLoaded - no frontend knows the
    steptype exists, it just gets more rows."""
    recipe = Recipe.from_yaml_text(INDEXED)

    rows = recipe.to_summary()[0].steps
    assert [row.step_name for row in rows] == [
        "Add numbers [a=1, b=1]",
        "Add numbers [a=2, b=3]",
    ]


def test_an_indexed_step_without_its_own_keys_is_refused_with_context():
    text = INDEXED.replace("    parameter_sets:\n", "    other_key:\n")

    with pytest.raises(RecipeError) as error:
        Recipe.from_yaml_text(text)

    assert "parameter_sets" in str(error.value)
    assert "Main" in str(error.value)


def test_a_broken_template_is_reported_before_anything_is_built():
    """The template is checked as the step it will become."""
    text = INDEXED.replace("      method_name: add\n", "")

    with pytest.raises(RecipeError) as error:
        Recipe.from_yaml_text(text)

    assert "template" in str(error.value)
    assert "method_name" in str(error.value)


def test_the_indexed_keys_are_case_insensitive_but_parameter_names_are_not():
    """The recipe's own language is case-insensitive; argument names are
    Python keyword arguments and must survive exactly as written."""
    text = INDEXED.replace("    template:", "    TEMPLATE:").replace(
        "      - inputs: {a: 1, b: 1}", "      - INPUTS: {a: 1, B: 1}"
    )
    recipe = Recipe.from_yaml_text(text)

    first = recipe.sequences["Main"].steps[0]
    assert set(first.inputs) == {"a", "B"}


# --- step_source.py: the YAML behind each step table row ----------------------
#
# What the GUI's click panel shows: for every row, the sequence document the step
# belongs to, as written, and the lines of the step in it. The contract that
# matters is the *order*: one StepSource per row of the step table, exactly what
# to_summary() emits.


def highlighted(source):
    """The lines a StepSource highlights."""
    return source.text.split("\n")[source.first_line : source.last_line + 1]


def test_one_step_source_per_step_table_row(tmp_path):
    """The sources line up with to_summary(), teardown steps included."""
    text = (
        VALID
        + """\
teardown_steps:
  - steptype: Wait
    step_name: Cool down
    wait_time: '0'
"""
    )
    path = tmp_path / "recipe.yml"
    path.write_text(text, encoding="utf-8")

    sources = step_source.step_sources_by_sequence(str(path))
    rows = Recipe.from_yaml_text(text).to_summary()[0].steps

    assert list(sources) == ["Main"]
    assert len(sources["Main"]) == len(rows)
    assert "step_name: Only wait" in highlighted(sources["Main"][0])[1]
    assert "step_name: Cool down" in highlighted(sources["Main"][1])[1]


def test_the_panel_text_is_the_whole_sequence_as_written(tmp_path):
    """Comments, spelling and formatting are the author's - nothing is re-rendered."""
    text = f"""\
name: Commented
version: {CURRENT_VERSION}
---
# Why this sequence exists.
sequence_name: Main
Steps:
  # The only step.
  - steptype: Wait
    step_name: Only wait
    wait_time: '0.01'

  - steptype: Wait
    step_name: Second
    wait_time: '0'
"""
    path = tmp_path / "recipe.yml"
    path.write_text(text, encoding="utf-8")

    first, second = step_source.step_sources_by_sequence(str(path))["Main"]

    assert first.text == text.split("---\n", 1)[1].rstrip("\n")
    assert first.text.startswith("# Why this sequence exists.")
    assert highlighted(first) == [
        "  - steptype: Wait",
        "    step_name: Only wait",
        "    wait_time: '0.01'",
    ]
    assert highlighted(second)[0] == "  - steptype: Wait"
    assert highlighted(second)[-1] == "    wait_time: '0'"


def test_every_expanded_indexed_row_highlights_its_authored_block(tmp_path):
    """The generated steps exist in no file, so each of them points at the one
    Indexed block the author wrote."""
    path = tmp_path / "recipe.yml"
    path.write_text(INDEXED, encoding="utf-8")

    first, second = step_source.step_sources_by_sequence(str(path))["Main"]

    assert first == second
    block = highlighted(first)
    assert block[0] == "  - steptype: Indexed"
    assert block[-1] == "        expect: {sum: 5}"


def test_a_recipe_that_cannot_be_read_costs_only_the_panel(tmp_path):
    """A convenience view is never a reason a recipe fails to display."""
    missing = tmp_path / "not_here.yml"
    broken = tmp_path / "broken.yml"
    broken.write_text("name: Broken\n---\n  - this: is not a mapping\n", encoding="utf-8")

    assert step_source.step_sources_by_sequence(str(missing)) == {}
    assert step_source.step_sources_by_sequence(str(broken)) == {}


def test_the_full_showcase_has_a_source_for_every_row():
    """The everything recipe end to end - many of its rows come from Indexed
    steps and exist in no file, and Sequence steps' rows come from other
    documents, nested, so this is the real test of the ordering contract."""
    sources = step_source.step_sources_by_sequence(str(FULL_SHOWCASE))
    recipe = Recipe.from_file(str(FULL_SHOWCASE))

    for summary in recipe.to_summary():
        rows = sources[summary.sequence_name]
        assert len(rows) == len(summary.steps)
        for row, source in zip(summary.steps, rows, strict=True):
            block = "\n".join(highlighted(source))
            if row.is_group:
                # A call's row shows the sequence it calls, whole.
                assert f"sequence_name: {row.step_name}" in source.text.split("\n")
                assert source.highlights is False
            elif " [" not in row.step_name:
                assert f"step_name: {row.step_name}" in block


def test_a_python_module_row_carries_the_file_its_module_names(tmp_path):
    """What the step table's "Open Python file" opens: resolved beside the
    recipe as a run resolves it, for every row that runs Python - an Indexed
    step's generated rows too - and nothing for any other row."""
    module_file = tmp_path / "bench_tests.py"
    module_file.write_text("def add(a, b):\n    return {'sum': a + b}\n", encoding="utf-8")
    text = f"""\
name: Python files
version: {CURRENT_VERSION}
main_sequence: Main
---
sequence_name: Main
steps:
  - steptype: PythonModule
    step_name: Add
    module: bench_tests
    method_name: add
  - steptype: Wait
    step_name: Settle
    wait_time: '0'
  - steptype: Sequence
    sequence_name: Sub
  - steptype: Indexed
    step_name: Add many
    template:
      steptype: PythonModule
      module: bench_tests.py
      method_name: add
    parameter_sets:
      - inputs: {{a: 1, b: 1}}
        expect: {{sum: 2}}
      - inputs: {{a: 2, b: 3}}
        expect: {{sum: 5}}
  - steptype: PythonModule
    step_name: Ghost
    module: not_written_yet.py
    method_name: add
---
sequence_name: Sub
steps:
  - steptype: PythonModule
    step_name: Add inside
    module: bench_tests.py
    method_name: add
"""
    path = tmp_path / "recipe.yml"
    path.write_text(text, encoding="utf-8")

    rows = step_source.step_sources_by_sequence(str(path))["Main"]

    expected = str(module_file.resolve())
    assert [row.python_file for row in rows] == [
        expected,  # Add
        "",  # Settle - a Wait step
        "",  # the call to Sub - a group row
        expected,  # Add inside, in Sub
        expected,  # Add many [a=1, b=1]
        expected,  # Add many [a=2, b=3]
        "",  # Ghost - no such file
    ]


def test_an_unknown_mapping_type_is_refused_when_the_recipe_loads():
    """`Step.process_inputs` would only meet it while the step runs, which
    means on the bench. `local` is the one that bites: it existed until the
    scope was dropped, so a recipe may still spell it."""
    text = VALID.replace(
        "  - steptype: Wait\n    step_name: Only wait\n    wait_time: '0.01'\n",
        "  - steptype: PythonModule\n"
        "    step_name: Add\n"
        "    module: m.py\n"
        "    method_name: add\n"
        "    inputs:\n"
        "      a: {type: local, local_name: x}\n",
    )
    with pytest.raises(RecipeError, match="unknown type 'local'"):
        Recipe.from_yaml_text(text)


def test_a_mapping_entry_missing_the_key_its_type_needs_is_refused():
    text = VALID.replace(
        "  - steptype: Wait\n    step_name: Only wait\n    wait_time: '0.01'\n",
        "  - steptype: PythonModule\n"
        "    step_name: Add\n"
        "    module: m.py\n"
        "    method_name: add\n"
        "    outputs:\n"
        "      sum: {type: range, min: 1}\n",
    )
    with pytest.raises(RecipeError, match="outputs -> sum -> max: Field required"):
        Recipe.from_yaml_text(text)


def test_a_bare_input_value_names_no_type_and_is_accepted():
    """The literal spelling must not be mistaken for a broken configuration."""
    text = VALID.replace(
        "  - steptype: Wait\n    step_name: Only wait\n    wait_time: '0.01'\n",
        "  - steptype: PythonModule\n"
        "    step_name: Add\n"
        "    module: m.py\n"
        "    method_name: add\n"
        "    inputs:\n"
        "      a: 2\n"
        "      b: {type: global, global_name: rig}\n",
    )
    step = Recipe.from_yaml_text(text).sequences["Main"].steps[0]
    assert step.inputs == {"a": 2, "b": {"type": "global", "global_name": "rig"}}


# --------------------------------------------------------------------------
# Sequence steps - the shape of a call
# --------------------------------------------------------------------------

#: A tiny recipe with one call, for breaking one thing at a time.
ONE_CALL = f"""\
name: One call
version: {CURRENT_VERSION}
main_sequence: Main
---
sequence_name: Main
steps:
  - steptype: Sequence
    sequence_name: Group
---
sequence_name: Group
steps:
  - steptype: Wait
    step_name: Inside
    wait_time: '0'
"""

CALL_LINE = "  - steptype: Sequence\n    sequence_name: Group\n"


@pytest.mark.parametrize(
    ("key", "line"),
    [
        ("step_name", "    step_name: Cycle\n"),
        ("inputs", "    inputs: {a: 1}\n"),
        ("outputs", "    outputs: {x: {type: pass}}\n"),
        ("id", "    id: 00000000-0000-0000-0000-000000000001\n"),
    ],
)
def test_a_sequence_step_may_not_carry_a_step_name_inputs_outputs_or_id(key, line):
    """A call is named after the sequence it calls, shares the run's globals,
    takes its verdict from its steps and gets fresh ids per call."""
    text = ONE_CALL.replace(CALL_LINE, CALL_LINE + line)

    with pytest.raises(RecipeError) as error:
        Recipe.from_yaml_text(text)

    assert key in str(error.value)
    assert "Sequence step" in str(error.value)


def test_a_sequence_step_needs_no_step_name_but_needs_a_sequence_name():
    text = ONE_CALL.replace("    sequence_name: Group\n", "")

    with pytest.raises(RecipeError) as error:
        Recipe.from_yaml_text(text)

    message = str(error.value)
    assert "sequence_name" in message
    assert "step_name" not in message


def test_a_sequence_step_cannot_be_the_template_of_an_indexed_step():
    """A sequence is a group of steps; Indexed parametrizes one step. The two
    do not mix."""
    text = f"""\
name: Mixed
version: {CURRENT_VERSION}
---
sequence_name: Main
steps:
  - steptype: Indexed
    step_name: Repeat the group
    template:
      steptype: Sequence
      sequence_name: Group
    parameter_sets:
      - inputs: {{a: 1}}
---
sequence_name: Group
steps:
  - steptype: Wait
    step_name: Inside
    wait_time: '0'
"""
    with pytest.raises(RecipeError) as error:
        Recipe.from_yaml_text(text)

    assert "Sequence step cannot be the 'template'" in str(error.value)


# --------------------------------------------------------------------------
# Sequence steps - the call tree built when the recipe loads
# --------------------------------------------------------------------------

NESTED = f"""\
name: Nested demo
version: {CURRENT_VERSION}
main_sequence: Main
---
sequence_name: Main
steps:
  - steptype: Sequence
    sequence_name: PowerCycle
  - steptype: Wait
    step_name: Between
    wait_time: '0'
  - steptype: SEQUENCE
    sequence_name: powercycle
teardown_steps:
  - steptype: Sequence
    sequence_name: Shutdown
---
sequence_name: PowerCycle
description: Power the DUT off and on again.
steps:
  - steptype: Wait
    step_name: Power off
    wait_time: '0'
  - steptype: Sequence
    sequence_name: Settle
teardown_steps:
  - steptype: Wait
    step_name: Power on
    wait_time: '0'
---
sequence_name: Settle
steps:
  - steptype: Wait
    step_name: Settle wait
    wait_time: '0'
---
sequence_name: Shutdown
steps:
  - steptype: Wait
    step_name: Everything off
    wait_time: '0'
"""

SETTLE_BODY = "    step_name: Settle wait\n    wait_time: '0'\n"
SHUTDOWN_BODY = "    step_name: Everything off\n    wait_time: '0'\n"


def main_rows(recipe):
    for summary in recipe.to_summary():
        if summary.sequence_name == "Main":
            return summary.steps
    raise AssertionError("no Main summary")


def test_every_call_holds_its_own_copy_of_the_called_sequence():
    main = Recipe.from_yaml_text(NESTED).sequences["Main"]
    first, between, second = main.steps

    assert isinstance(first, SequenceStep)
    assert isinstance(second, SequenceStep)
    assert (first.name, between.name, second.name) == ("PowerCycle", "Between", "PowerCycle")
    assert first.description == "Power the DUT off and on again."
    assert [step.name for step in first.sequence.steps] == ["Power off", "Settle"]
    assert first.sequence is not second.sequence
    assert not {s.id for s in first.sequence.steps} & {s.id for s in second.sequence.steps}


def test_a_sequence_may_be_called_from_teardown():
    main = Recipe.from_yaml_text(NESTED).sequences["Main"]
    shutdown = main.teardown_steps[0]
    assert isinstance(shutdown, SequenceStep)
    assert [step.name for step in shutdown.sequence.steps] == ["Everything off"]


def test_calling_the_same_sequence_many_times_is_not_a_cycle():
    calls = "  - steptype: Sequence\n    sequence_name: Group\n" * 45
    text = ONE_CALL.replace(CALL_LINE, calls)
    main = Recipe.from_yaml_text(text).sequences["Main"]

    assert len(main.steps) == 45
    inner_ids = [step.sequence.steps[0].id for step in main.steps]
    assert len(set(inner_ids)) == 45


def test_the_summary_lists_the_call_tree_depth_first():
    recipe = Recipe.from_yaml_text(NESTED)
    rows = main_rows(recipe)

    assert [(row.step_name, row.depth, row.is_group) for row in rows] == [
        ("PowerCycle", 0, True),
        ("Power off", 1, False),
        ("Settle", 1, True),
        ("Settle wait", 2, False),
        ("Power on", 1, False),
        ("Between", 0, False),
        ("PowerCycle", 0, True),
        ("Power off", 1, False),
        ("Settle", 1, True),
        ("Settle wait", 2, False),
        ("Power on", 1, False),
        ("Shutdown", 0, True),
        ("Everything off", 1, False),
    ]
    assert len({row.step_id for row in rows}) == len(rows)


def test_calling_a_sequence_that_does_not_exist_is_refused():
    text = NESTED.replace("    sequence_name: Shutdown\n", "    sequence_name: Shutdwn\n")

    with pytest.raises(RecipeError) as error:
        Recipe.from_yaml_text(text)

    message = str(error.value)
    assert "no sequence called 'Shutdwn'" in message
    assert "PowerCycle" in message


def test_the_main_sequence_cannot_be_called():
    call = "  - steptype: Sequence\n    sequence_name: Main\n"
    text = NESTED.replace(SETTLE_BODY, SETTLE_BODY + call)

    with pytest.raises(RecipeError) as error:
        Recipe.from_yaml_text(text)

    assert "main sequence" in str(error.value)


def test_a_sequence_that_ends_up_calling_itself_is_refused_with_the_chain():
    call = "  - steptype: Sequence\n    sequence_name: PowerCycle\n"
    text = NESTED.replace(SETTLE_BODY, SETTLE_BODY + call)

    with pytest.raises(RecipeError) as error:
        Recipe.from_yaml_text(text)

    assert "Main -> PowerCycle -> Settle -> PowerCycle" in str(error.value)


def test_a_sequence_that_calls_itself_directly_is_refused():
    call = "  - steptype: Sequence\n    sequence_name: Shutdown\n"
    text = NESTED.replace(SHUTDOWN_BODY, SHUTDOWN_BODY + call)

    with pytest.raises(RecipeError) as error:
        Recipe.from_yaml_text(text)

    assert "Shutdown -> Shutdown" in str(error.value)


def test_an_indexed_step_inside_a_called_sequence_is_expanded_as_usual():
    indexed = """\
  - steptype: Indexed
    step_name: Add numbers
    template:
      steptype: PythonModule
      module: example_tests.py
      method_name: add
    parameter_sets:
      - inputs: {a: 1, b: 1}
      - inputs: {a: 2, b: 3}
"""
    text = NESTED.replace(SETTLE_BODY, SETTLE_BODY + indexed)
    first = Recipe.from_yaml_text(text).sequences["Main"].steps[0]
    settle = first.sequence.steps[1]

    assert [step.name for step in settle.sequence.steps] == [
        "Settle wait",
        "Add numbers [a=1, b=1]",
        "Add numbers [a=2, b=3]",
    ]


def test_a_row_inside_a_called_sequence_shows_that_sequence(tmp_path):
    """The panel shows the sequence the clicked step is in - and a call's own row
    shows what the call runs: the called sequence, whole, nothing picked out."""
    path = tmp_path / "nested.yml"
    path.write_text(NESTED, encoding="utf-8")

    sources = step_source.step_sources_by_sequence(str(path))["Main"]
    rows = main_rows(Recipe.from_file(str(path)))

    assert len(sources) == len(rows)
    # Row 0 is the call to PowerCycle: PowerCycle's document, no band.
    assert sources[0].text.startswith("sequence_name: PowerCycle")
    assert sources[0].highlights is False
    # Row 1 is a step inside PowerCycle: the same document, that step banded.
    assert sources[1].text == sources[0].text
    assert "step_name: Power off" in highlighted(sources[1])[1]
    # Row 2 calls Settle; row 3 is inside it.
    assert sources[2].text.startswith("sequence_name: Settle")
    assert sources[2].highlights is False
    assert "step_name: Settle wait" in highlighted(sources[3])[1]
    # Row 5 is a step of Main itself.
    assert sources[5].text.startswith("sequence_name: Main")
    assert "step_name: Between" in highlighted(sources[5])[1]
    assert sources[-1].text.startswith("sequence_name: Shutdown")


def test_the_recipe_preview_gets_the_whole_file_as_written(tmp_path):
    path = tmp_path / "nested.yml"
    path.write_text(NESTED, encoding="utf-8")

    assert step_source.recipe_file_text(str(path)) == NESTED
    assert step_source.recipe_file_text(str(tmp_path / "missing.yml")) == ""


def test_the_hal_demo_recipe_parses():
    """resources/recipes/HAL_recipes/hal_demo.yml shows test code reaching
    devices by logical name; running it needs [hardware.loop1] (and ssh1) in config.ini."""
    recipe = Recipe.from_file(str(HAL_DEMO))

    assert recipe.name == "HAL demo"
    names = [step.name for step in recipe.sequences["Main"].steps]
    assert names == ["Loopback echo", "Remote system name"]


def test_the_bench_demo_recipe_parses():
    """resources/recipes/HAL_recipes/bench_demo.yml: the simulated supply and meter and the
    weather station; its test functions also run standalone (bench_demo_standalone.py)."""
    recipe = Recipe.from_file(str(BENCH_DEMO))

    assert recipe.name == "Bench demo"
    names = [step.name for step in recipe.sequences["Main"].steps]
    assert names == [
        "Supply identity",
        "Supply power up",
        "Supply current limit",
        "Supply power down",
        "Meter DC volts",
        "Meter AC waveform",
        "Weather at CERN",
    ]


# --------------------------------------------------------------------------
# image_path on every step and on a sequence: resolved at load, a missing
# file a notice and never a reason not to load
# --------------------------------------------------------------------------

PICTURES = f"""\
name: Pictures
version: {CURRENT_VERSION}
main_sequence: Main
---
sequence_name: Main
image_path: fixture.png
steps:
  - steptype: Wait
    step_name: With its own
    wait_time: 0
    image_path: probe.png
  - steptype: Wait
    step_name: Without
    wait_time: 0
  - steptype: Sequence
    sequence_name: Called
    image_path: called_step.png
  - steptype: Indexed
    step_name: Each
    image_path: wrapper.png
    template:
      steptype: Wait
      wait_time: 0
    parameter_sets:
      - inputs: {{a: 1}}
  - steptype: Indexed
    step_name: Own
    image_path: wrapper.png
    template:
      steptype: Wait
      wait_time: 0
      image_path: template.png
    parameter_sets:
      - inputs: {{a: 1}}
teardown_steps:
  - steptype: Wait
    step_name: Tidy
    wait_time: 0
    image_path: tidy.png
---
sequence_name: Called
image_path: called.png
steps:
  - steptype: Wait
    step_name: Inner
    wait_time: 0
    image_path: inner.png
"""

_PICTURE_FILES = (
    "fixture.png",
    "probe.png",
    "called_step.png",
    "wrapper.png",
    "template.png",
    "tidy.png",
    "called.png",
    "inner.png",
)


def _picture_recipe(tmp_path, missing=()):
    for name in _PICTURE_FILES:
        if name not in missing:
            (tmp_path / name).write_bytes(b"not really a png")
    path = tmp_path / "pictures.yml"
    path.write_text(PICTURES, encoding="utf-8")
    return Recipe.from_file(str(path))


def test_every_picture_is_resolved_beside_the_recipe(tmp_path):
    recipe = _picture_recipe(tmp_path)
    main = recipe.sequences["Main"]

    def where(name):
        return str((tmp_path / name).resolve())

    assert main.image_path == where("fixture.png")
    assert main.steps[0].image_path == where("probe.png")
    assert main.steps[1].image_path is None
    assert main.steps[2].image_path == where("called_step.png")
    # The called copy inside the Sequence step is resolved too.
    assert main.steps[2].sequence.image_path == where("called.png")
    assert main.steps[2].sequence.steps[0].image_path == where("inner.png")
    assert main.teardown_steps[0].image_path == where("tidy.png")
    assert recipe.load_notices == ()


def test_an_indexed_template_picture_wins_over_the_wrapper(tmp_path):
    """The picture follows the description: the wrapper's, unless the
    template names its own."""
    main = _picture_recipe(tmp_path).sequences["Main"]

    assert main.steps[3].image_path == str((tmp_path / "wrapper.png").resolve())
    assert main.steps[4].image_path == str((tmp_path / "template.png").resolve())


def test_the_summaries_carry_the_resolved_pictures(tmp_path):
    recipe = _picture_recipe(tmp_path)
    main = next(s for s in recipe.to_summary() if s.sequence_name == "Main")

    assert main.image_path == str((tmp_path / "fixture.png").resolve())
    rows = {row.step_name: row.image_path for row in main.steps}
    assert rows["With its own"] == str((tmp_path / "probe.png").resolve())
    assert rows["Without"] is None
    assert rows["Inner"] == str((tmp_path / "inner.png").resolve())


def test_a_missing_picture_is_a_notice_and_the_recipe_still_loads(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        recipe = _picture_recipe(tmp_path, missing=("probe.png", "called.png"))

    main = recipe.sequences["Main"]
    # Kept absolute: the GUI draws "No image available" in its place.
    assert main.steps[0].image_path == str((tmp_path / "probe.png").resolve())
    assert len(recipe.load_notices) == 1
    notice = recipe.load_notices[0]
    assert "2 pictures are missing" in notice
    assert "probe.png" in notice
    assert "called.png" in notice
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    # called.png is met twice - the Called document and its copy inside the
    # Sequence step - and said once.
    assert sum("probe.png" in r.getMessage() for r in warnings) == 1
    assert sum("called.png" in r.getMessage() for r in warnings) == 1


def test_a_recipe_from_text_keeps_its_pictures_as_written():
    """Only a file has a folder to resolve against; from text, nothing is
    checked and nothing is said."""
    recipe = Recipe.from_yaml_text(VALID.replace(
        "    wait_time: '0.01'\n", "    wait_time: '0.01'\n    image_path: x.png\n"
    ))

    assert recipe.sequences["Main"].steps[0].image_path == "x.png"
    assert recipe.load_notices == ()


# --------------------------------------------------------------------------
# PythonModule steps: module and method_name looked at when the file loads,
# a mistake a notice and never a reason not to load
# --------------------------------------------------------------------------

MODULES = f"""\
name: Modules
version: {CURRENT_VERSION}
main_sequence: Main
---
sequence_name: Main
steps:
  - steptype: PythonModule
    step_name: Good
    module: good_tests.py
    method_name: add
  - steptype: PythonModule
    step_name: Typo in method
    module: good_tests.py
    method_name: addd
  - steptype: PythonModule
    step_name: Missing file
    module: not_there_tests.py
    method_name: add
  - steptype: Sequence
    sequence_name: Called
---
sequence_name: Called
steps:
  - steptype: PythonModule
    step_name: Inner typo
    module: good_tests.py
    method_name: measure
"""


def _modules_recipe(tmp_path, text):
    (tmp_path / "good_tests.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    path = tmp_path / "modules.yml"
    path.write_text(text, encoding="utf-8")
    return Recipe.from_file(str(path))


def test_a_module_mistake_is_a_notice_and_the_recipe_still_loads(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        recipe = _modules_recipe(tmp_path, MODULES)

    assert len(recipe.load_notices) == 1
    notice = recipe.load_notices[0]
    assert "3 PythonModule steps" in notice
    assert "addd" in notice
    assert "not_there_tests.py" in notice
    assert "measure" in notice
    assert "runs normally" in notice
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    # The Called document is built twice - as its own tree and as the copy
    # inside the Sequence step - and its mistake is said once.
    assert sum("measure" in message for message in warnings) == 1
    assert sum("addd" in message for message in warnings) == 1
    assert sum("not_there_tests.py" in message for message in warnings) == 1


def test_a_recipe_whose_modules_check_out_has_no_notice(tmp_path):
    good_only = MODULES.replace("addd", "add").replace(
        "not_there_tests.py", "good_tests.py"
    ).replace("method_name: measure", "method_name: add")

    recipe = _modules_recipe(tmp_path, good_only)

    assert recipe.load_notices == ()


def test_a_recipe_from_text_does_not_check_modules():
    """Only a file has a folder to resolve against - same rule as pictures."""
    recipe = Recipe.from_yaml_text(MODULES)

    assert recipe.load_notices == ()


def test_the_picture_demo_loads_with_its_one_missing_picture_named():
    """resources/recipes/stepimage_recipes/stepimage_demo.yml is the
    image_path showcase: a step picture and a sequence picture that are in the
    repository, and one missing on purpose - which is a notice, not a refusal."""
    recipe = Recipe.from_file(str(STEPIMAGE_DEMO))
    main = recipe.sequences["Main"]
    images = (DEMOS.parent / "images").resolve()

    assert main.image_path is None
    assert main.steps[0].image_path is None
    assert main.steps[1].image_path == str(images / "CERN_Logo.png")
    assert main.steps[2].sequence.image_path == str(images / "Front_Panel_Test.jpg")
    assert Path(main.steps[1].image_path).is_file()
    assert Path(main.steps[2].sequence.image_path).is_file()
    assert len(recipe.load_notices) == 1
    assert "not_there_on_purpose.png" in recipe.load_notices[0]


# --------------------------------------------------------------------------
# graph on every step type: the name of a live stream, kept as written
# --------------------------------------------------------------------------

GRAPHS = f"""name: Graphs
version: {CURRENT_VERSION}
main_sequence: Main
---
sequence_name: Main
steps:
  - steptype: PythonModule
    step_name: Module
    module: m.py
    method_name: f
    graph: sine
  - steptype: UserInteraction
    step_name: Ask
    message: Ready?
    options: [Yes, No]
    graph: sine
  - steptype: UserWrite
    step_name: Write
    message: Type
    graph: sine
  - steptype: UserLoading
    step_name: Load
    message: Pick
    graph: sine
  - steptype: Wait
    step_name: Pause
    wait_time: 0
    graph: sine
  - steptype: Sequence
    sequence_name: Called
    graph: sine
  - steptype: Indexed
    step_name: Each
    graph: sine
    template:
      steptype: Wait
      wait_time: 0
    parameter_sets:
      - inputs: {{a: 1}}
  - steptype: Indexed
    step_name: Own
    graph: sine
    template:
      steptype: Wait
      wait_time: 0
      graph: other
    parameter_sets:
      - inputs: {{a: 1}}
  - steptype: Wait
    step_name: Plain
    wait_time: 0
---
sequence_name: Called
steps:
  - steptype: Wait
    step_name: Inner
    wait_time: 0
"""


def _graph_recipe(tmp_path):
    path = tmp_path / "graphs.yml"
    path.write_text(GRAPHS, encoding="utf-8")
    return Recipe.from_file(str(path))


def test_graph_on_every_step_type_loads(tmp_path):
    steps = _graph_recipe(tmp_path).sequences["Main"].steps
    assert [step.graph for step in steps[:6]] == ["sine"] * 6
    # The Indexed wrapper's generated step carries the wrapper's graph ...
    assert steps[6].graph == "sine"
    # ... unless the template names its own.
    assert steps[7].graph == "other"
    assert steps[8].graph is None


def test_summary_rows_carry_graph(tmp_path):
    rows = _graph_recipe(tmp_path).sequences["Main"].to_summary().steps
    assert [row.graph for row in rows[:6]] == ["sine"] * 6
    by_name = {row.step_name: row.graph for row in rows}
    assert by_name["Plain"] is None
    assert by_name["Inner"] is None


def test_unquoted_numeric_graph_loads_as_text(tmp_path):
    before = "    graph: sine\n  - steptype: UserInteraction"
    text = GRAPHS.replace(before, before.replace("sine", "07"), 1)
    path = tmp_path / "numeric.yml"
    path.write_text(text, encoding="utf-8")
    steps = Recipe.from_file(str(path)).sequences["Main"].steps
    assert steps[0].graph == "7"
