# Indexed inputs and sequence parameters — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace `steptype: Indexed` with inline `{indexed: [...]}` values on any step's `inputs`/`outputs`, and give sequences read-only `parameters` that a `Sequence` call supplies through `inputs` — so the old `rtm_recipe.yml` pattern (one sequence run once per slot) is expressible.

**Architecture:** Both features are load-time first. A step mapping carrying any `{indexed: [...]}` value is expanded by the parser into N ordinary step mappings (run i takes the i-th value of every list), exactly as `Indexed` is expanded today, so the Sequencer, messages, frontends and report never learn about it. A Sequence call's `inputs` resolve at run time through the existing `Step.process_inputs()`; `SequenceStep._step()` pushes them onto a new parameter stack in `Runtime`, and the new `{type: local, local_name: x}` input reads the top frame.

**Tech Stack:** Python 3.11, Pydantic v2 (`recipe_schema.py`), PyYAML, PySide6 (Recipe Editor), pytest, ruff, mypy.

## Global Constraints

- Read the module context file before touching a module (`CLAUDE.md` table). Documentation moves in the same change — a task is not done until its docs describe the code.
- Old-school plain Python: `if`/`else` over conditional expressions, named locals over one-liners; `%`-style logging only, never f-strings in log calls.
- `match`/`case` closed with `unhandled()` / `case _:` stays where it is.
- Never `git checkout` a file to undo an experiment. Never `git add -A` — add the named files only (parallel sessions share the branch). Commit only when the user asks; the commit steps below are *proposals* to batch at the user's OK.
- Use the venv: `.venv/Scripts/python -m pytest ...`. The full suite is slow (~19 min) — run it in the background in Task 10 only; per task run the named test files.
- Do not touch `src/pypts/old_code/` (does not exist any more; rule stands) or `resources/recipes/Old_architecture_recipes/rtm_recipe.yml` (not converted in this change).
- Recipe syntax (decided with the user, verbatim):
  - input: `a: {indexed: [2, 2, 4]}`
  - equals output: `sum: {type: equals, indexed: [6, 8, 10]}` (`indexed` takes the place of `value`)
  - range output: `v: {type: range, min: {indexed: [1, 2]}, max: 5}` (either bound, or both)
  - every indexed list on one step has the same length (refused at load otherwise), none empty; run i takes the i-th value of each; **no combinations, no truncation**
  - indexed values are plain literals (no mapping items; a `global`/`local` cannot be indexed)
  - generated rows: `<base> [a=2, b=4]` from the indexed **inputs**; `<base> 1/3` when only outputs are indexed; base = `step_name`, or for a Sequence call its `sequence_name`
  - a step with any indexed value may not carry `id`
  - sequence document: `parameters: [slot, mode]` — names, no defaults; read inside with `{type: local, local_name: slot}`, read-only (no `local` output type)
  - a Sequence call may carry `inputs` (literal, `global`, `local`, `{indexed: ...}`); a declared parameter not supplied → refused at load; a supplied name not declared → refused at load
  - a `local` naming a parameter its own sequence does not declare → refused at load
  - a sequence with parameters started on its own still runs; a step reading a parameter that has no value ends in ERROR
  - `skip`, `continue_on_error`, `description`, `image_path`, `graph` on an indexed step are copied to every generated row (falls out of copying the mapping)
  - "only main runs" **and the "never called from main" warning** are dropped from the roadmap and every doc that lists them
- **No commits in this change (user's decision).** Ignore every "Commit" step; leave changes in the working tree. Never run `git add`, `git commit`, `git stash` or `git checkout`.

---

## File map

| File | Change |
|---|---|
| `src/pypts/step/indexed_step.py` | Rewritten: detect and expand inline indexed values |
| `src/pypts/step/runtime.py` | Parameter stack: `parameter_stack`, `with_parameters()`, `get_parameter()` |
| `src/pypts/step/step.py` | `process_inputs()`: `case "local"` |
| `src/pypts/step/sequence_step.py` | Accepts `inputs` and an optional `step_name`; pushes parameters in `_step()`; `REFUSED_KEYS` loses `inputs` |
| `src/pypts/step/__init__.py` | Module docstring: file list and the Indexed sentence |
| `src/pypts/recipe/recipe_schema.py` | Indexed values in inputs/outputs, `local` input type, step-level length/id check, `SequenceSchema.parameters`, Sequence step `inputs`; `Indexed` steptype, `IndexedStepSchema`, `ParameterSet`, `INDEXED_STEP_REFUSED_KEYS`, `EXPANDED_STEP_TYPES` removed |
| `src/pypts/recipe/recipe_parser.py` | Normalization of range bounds, expansion of inline indexed steps, call parameter checks, `local` declared check; `_normalize_indexed_step` removed |
| `src/pypts/recipe/step_source.py` | Rows for expanded steps, including expanded Sequence calls |
| `src/pypts/helper_applications/recipe_creator/verificator.py` | Indexed-steptype hints removed; build hint wording |
| `src/pypts/helper_applications/recipe_editor/schema_form.py` | Input kinds `local` and `indexed`; template/parameter-sets groups removed |
| `resources/recipes/indexedstep_recipes/indexedstep_demo.yml` | Rewritten in the inline form |
| `resources/recipes/sequencestep_recipes/sequencestep_demo.yml` | Indexed block converted; a parameterized group added |
| `resources/recipes/showcase_recipes/showcase_full.yml`, `showcase_automated.yml` | Same conversions as the demos they mirror |
| tests | `test_step.py`, `test_recipe_schema.py`, `test_recipe.py`, `test_verificator.py`, `test_recipe_editor_form.py`, `test_recipe_editor_window.py` |
| docs | `step/step.md`, `recipe/recipe.md`, `recipe_creator/recipe_creator.md` (if it names Indexed), `recipe_editor/recipe_editor.md`, `hmi/gui/gui.md`, `docs/Usage_manuals/recipe_guide.html`, `migration_instructions.html`, `pypts_implementation_status.html`, `CLAUDE.md` (architecture line "Indexed — expanded at load time") |

---

### Task 1: The expansion — `indexed_step.py`

**Files:**
- Rewrite: `src/pypts/step/indexed_step.py`
- Test: `tests/unit_tests/test_step.py` (replace the five tests from `test_an_indexed_step_becomes_one_ordinary_step_per_set` at line ~1786 through `test_expanding_a_broken_indexed_step_raises_rather_than_guessing`, and the helper `an_indexed_step()` they use)

**Interfaces:**
- Produces:
  - `INDEXED_KEY: str = "indexed"`
  - `indexed_list(value: Any) -> list[Any] | None` — the list if `value` is exactly `{"indexed": [...]}`, else None
  - `indexed_lists(step_data: dict[str, Any]) -> dict[str, list[Any]]` — every indexed list on the step, keyed by where it is: `"inputs.a"`, `"outputs.sum"`, `"outputs.v.min"`
  - `is_indexed_step(step_data: Any) -> bool` — True when `indexed_lists()` is non-empty
  - `expand_indexed_step(step_data: dict[str, Any]) -> list[dict[str, Any]]` — raises `ValueError` on lists of different lengths or an empty list

- [ ] **Step 1: Write the failing tests** (in `test_step.py`, replacing the old block)

```python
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
```

- [ ] **Step 2: Run them to verify they fail**

Run: `.venv/Scripts/python -m pytest tests/unit_tests/test_step.py -k "indexed or range_bound or by_position or named_after_its_sequence or own_fields" -v`
Expected: FAIL (old module has no `indexed` support / wrong names).

- [ ] **Step 3: Rewrite `src/pypts/step/indexed_step.py`**

```python
# SPDX-FileCopyrightText: 2026 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
Indexed values: one authored step, run once per position of its lists.

Any value of a step's `inputs`, an `equals` output's expected value, or a
`range` output's bound may be written as a list to run through:

    - steptype: PythonModule
      step_name: Add numbers
      module: example_tests.py
      method_name: add
      inputs:
        a: {indexed: [2, 2, 4]}
        b: {indexed: [4, 6, 6]}
      outputs:
        sum: {type: equals, indexed: [6, 8, 10]}

Run i takes the i-th value of every list, so the lists of one step have one
length (recipe_schema refuses anything else, and expand_indexed_step() says
so too for a caller that skipped validation). A Sequence call is indexed the
same way, through its `inputs`.

Expanded **at load time**: the parser hands a step mapping with an indexed
value to expand_indexed_step() and gets back one ordinary step mapping per
position, which it builds like any other. Every generated step is a real Step
with its own UUID, so the step table pre-fills with N rows and the report gets
N rows; nothing in the message layer, the Sequencer or the frontends knows an
indexed step exists. The cost is that N is fixed when the recipe loads.

The old engine's `indexed: true` lists iterated at run time to the length of
the shortest list, silently dropping the rest; here unequal lists are refused.
"""

import copy
from typing import Any

#: The key of an indexed value: `{indexed: [...]}`, or beside `type: equals`.
INDEXED_KEY = "indexed"

#: The two bounds of a range output, either of which may be indexed.
_RANGE_BOUNDS = ("min", "max")


def indexed_list(value: Any) -> list[Any] | None:
    """The list of an indexed value `{indexed: [...]}`, or None for anything else."""
    if not isinstance(value, dict):
        return None
    if set(value) != {INDEXED_KEY}:
        return None
    values = value[INDEXED_KEY]
    if not isinstance(values, list):
        return None
    return values


def indexed_lists(step_data: dict[str, Any]) -> dict[str, list[Any]]:
    """
    Every indexed list on one step, keyed by where it is written:
    `inputs.a`, `outputs.sum` (an equals output), `outputs.v.min` (a range bound).
    """
    found: dict[str, list[Any]] = {}
    inputs = step_data.get("inputs")
    if isinstance(inputs, dict):
        for name, entry in inputs.items():
            values = indexed_list(entry)
            if values is not None:
                found[f"inputs.{name}"] = values
    outputs = step_data.get("outputs")
    if isinstance(outputs, dict):
        for name, entry in outputs.items():
            if not isinstance(entry, dict):
                continue
            if isinstance(entry.get(INDEXED_KEY), list):
                found[f"outputs.{name}"] = entry[INDEXED_KEY]
            for bound in _RANGE_BOUNDS:
                values = indexed_list(entry.get(bound))
                if values is not None:
                    found[f"outputs.{name}.{bound}"] = values
    return found


def is_indexed_step(step_data: Any) -> bool:
    """Whether this step mapping carries an indexed value and needs expanding."""
    if not isinstance(step_data, dict):
        return False
    return bool(indexed_lists(step_data))


def run_count(step_data: dict[str, Any]) -> int:
    """
    How many steps an indexed step becomes: the one length its lists share.

    Raises:
        ValueError: a list is empty, or two lists differ in length.
    """
    lists = indexed_lists(step_data)
    lengths = {where: len(values) for where, values in lists.items()}
    for where, length in lengths.items():
        if length == 0:
            raise ValueError(f"the indexed list at '{where}' is empty")
    if len(set(lengths.values())) > 1:
        listed = ", ".join(f"{where}: {length}" for where, length in lengths.items())
        raise ValueError(
            f"every indexed list on a step must have the same length; found {listed}"
        )
    return next(iter(lengths.values()))


def expand_indexed_step(step_data: dict[str, Any]) -> list[dict[str, Any]]:
    """
    One indexed step mapping in, one ordinary step mapping per position out.

    The caller builds each of them exactly as if the author had written them
    all out by hand. The authored mapping is not touched.

    Raises:
        ValueError: see run_count() - the guard for a caller that skipped
            validation, so it cannot silently expand to the wrong count.
    """
    total = run_count(step_data)
    base_name = str(step_data.get("step_name") or step_data.get("sequence_name") or "")
    expanded = []
    for position in range(total):
        expanded.append(_build_one(step_data, base_name, position, total))
    return expanded


def _build_one(
    step_data: dict[str, Any], base_name: str, position: int, total: int
) -> dict[str, Any]:
    """The step mapping for one position: every indexed value replaced by its i-th entry."""
    generated = copy.deepcopy(step_data)
    shown: dict[str, Any] = {}

    inputs = generated.get("inputs")
    if isinstance(inputs, dict):
        for name, entry in inputs.items():
            values = indexed_list(entry)
            if values is not None:
                inputs[name] = values[position]
                shown[name] = values[position]

    outputs = generated.get("outputs")
    if isinstance(outputs, dict):
        for entry in outputs.values():
            if not isinstance(entry, dict):
                continue
            if isinstance(entry.get(INDEXED_KEY), list):
                entry["value"] = entry.pop(INDEXED_KEY)[position]
            for bound in _RANGE_BOUNDS:
                values = indexed_list(entry.get(bound))
                if values is not None:
                    entry[bound] = values[position]

    generated["step_name"] = _name_for(base_name, shown, position, total)
    return generated


def _name_for(base_name: str, shown: dict[str, Any], position: int, total: int) -> str:
    """
    What the operator reads in the step table, and what lands in the CSV.

    The indexed inputs that make the row distinct, so a failed row explains
    itself without opening the recipe: `Add numbers [a=2, b=4]`. A step that
    indexes only its expectations has no inputs to show, so it falls back to
    the position.
    """
    if not shown:
        return f"{base_name} {position + 1}/{total}"
    listed = ", ".join(f"{name}={value}" for name, value in shown.items())
    return f"{base_name} [{listed}]"
```

Note: the old `TEMPLATE_KEY`, `SETS_KEY` and `INDEXED_STEPTYPE` are gone. `grep -rn "TEMPLATE_KEY\|SETS_KEY\|INDEXED_STEPTYPE" src tests` must come back empty by the end of Task 4.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `.venv/Scripts/python -m pytest tests/unit_tests/test_step.py -k "indexed or range_bound or by_position or named_after_its_sequence or own_fields" -v`
Expected: PASS. (Other test files will fail until Task 4 — expected.)

- [ ] **Step 5: Update the `indexed_step.py` line in `src/pypts/step/__init__.py`'s docstring**

Replace the `indexed_step.py` entry with:
```
    indexed_step.py        indexed values ({indexed: [...]} in inputs and
                           outputs): one authored step expanded, at load
                           time, into one ordinary step per position
```
and in the last paragraph replace "IndexedStep came back as `Indexed`, expanded at load time rather than looped at run time" with "IndexedStep came back as indexed values on any step (`{indexed: [...]}`), expanded at load time rather than looped at run time".

---

### Task 2: The schema

**Files:**
- Modify: `src/pypts/recipe/recipe_schema.py`
- Test: `tests/unit_tests/test_recipe_schema.py` (delete `test_an_indexed_template_*`, `test_an_indexed_step_refuses_what_belongs_on_the_template`, `test_bad_parameter_sets_are_refused`, `test_a_parameter_set_may_carry_only_an_expectation`, `test_wrapper_and_template_problems_are_reported_together`, and the `IndexedStepSchema`, `ParameterSet` imports; fix any test that iterates `STEP_SCHEMAS`/`STEP_TYPE_NAMES` expecting `indexed`)

**Interfaces:**
- Consumes: `indexed_step.INDEXED_KEY`, `indexed_step.indexed_list`, `indexed_step.run_count`
- Produces: `INPUT_TYPES["local"] = ("local_name",)`; `SequenceSchema.parameters: list[str]`; `SequenceStepSchema.inputs`; `EqualsOutput.indexed`; `STEP_TYPE_REQUIRED`/`STEP_TYPE_NAMES`/`STEP_TYPE_DEFAULTS`/`STEP_SCHEMAS` without `"indexed"`; `EXPANDED_STEP_TYPES` removed; `RENAMED_STEP_TYPES["indexedstep"]` and `["indexed"]` explain the new form

- [ ] **Step 1: Write the failing tests** (append to `test_recipe_schema.py`, reusing its existing helpers; check the top of the file for how a step is validated — the existing tests call `PythonModuleStepSchema.model_validate(...)` / `validate_document`)

```python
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
```

Also edit the existing `REMOVED_SEQUENCE_KEYS` assertions if any test expects `"parameters"` in it (grep `REMOVED_SEQUENCE_KEYS\[.parameters` in tests).

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/Scripts/python -m pytest tests/unit_tests/test_recipe_schema.py -v`
Expected: the new tests FAIL; collection errors for the removed `IndexedStepSchema` import go away once you delete those imports.

- [ ] **Step 3: Implement in `recipe_schema.py`**

1. Import: `from pypts.step.indexed_step import INDEXED_KEY, indexed_list, run_count` (beside the `sequence_step` import).

2. Constants:
   - `SEQUENCE_DEFAULTS` gains `"parameters": []`; rewrite the comment above it: `setup_steps` and `locals`/`outputs` stay explained as removed; `parameters` is now a key: "the names a Sequence step calling this sequence must supply through its `inputs`; steps read them with `{type: local, local_name: <name>}`. No defaults: a call that leaves one out is refused at load."
   - Delete `EXPANDED_STEP_TYPES` and its comment.
   - Remove `"indexed"` from `STEP_TYPE_REQUIRED`, `STEP_TYPE_NAMES`, `STEP_TYPE_DEFAULTS` (and its comment), `STEP_SCHEMAS`, `AnyStepSchema`.
   - `STEP_TYPE_DEFAULTS["sequence"]` becomes `{"inputs": {}}`; comment: "A Sequence step's `inputs` are the called sequence's parameters; it owns no `outputs`: its verdict is its steps'."
   - `INPUT_TYPES` becomes:
     ```python
     INPUT_TYPES: dict[str, tuple[str, ...]] = {
         "global": ("global_name",),
         "local": ("local_name",),
     }
     ```
     Rewrite its comment: a non-mapping entry is the literal; `global` reads the run's globals; `local` reads a parameter of the sequence the step is in (read-only, supplied by the call); `{indexed: [...]}` (no `type`) runs the step once per value — see `pypts.step.indexed_step`.
   - `RENAMED_STEP_TYPES["indexedstep"]` and a new `["indexed"]`: `"(gone: write {indexed: [...]} on the step's inputs and outputs instead)"`.
   - `REMOVED_SEQUENCE_KEYS`: delete the `"parameters"` entry. The `"locals"` sentence becomes: "'locals' was removed. A value for the whole run is a global, declared under 'globals'; a value a caller passes in is a parameter, declared under 'parameters' and read with {type: local, local_name: <name>}."

3. Indexed values — add below `_refuse`:
   ```python
   def _indexed_entry(value: dict[str, Any]) -> None:
       """`{indexed: [...]}`: a non-empty list of literals, and nothing beside it."""
       if set(value) != {INDEXED_KEY}:
           _refuse("an indexed value is written {indexed: [...]} with nothing beside it")
       values = value[INDEXED_KEY]
       if not isinstance(values, list):
           _refuse("'indexed' takes a list: {indexed: [1, 2, 3]}")
       if not values:
           _refuse("an indexed list is empty; it needs one value per run")
       for item in values:
           if isinstance(item, dict):
               _refuse("an indexed list holds plain values; a mapping cannot be one of them")
   ```
   In `_input_entry`, before the `declared = value.get("type")` lines:
   ```python
   if INDEXED_KEY in value and "type" not in value:
       _indexed_entry(value)
       return value
   ```
   and change the missing-type sentence to: `f"a mapping names its 'type' ({known}) or is {{indexed: [...]}}; a literal value is written as itself"`. A mapping with both `type` and `indexed` falls through to the type check and is refused by the `extra`-key check below — add, after the required-keys loop:
   ```python
   if INDEXED_KEY in value:
       _refuse(f"a '{declared}' value cannot be indexed: the list must be known when the recipe loads")
   ```

4. Outputs:
   ```python
   class EqualsOutput(_RecipeModel):
       type: Literal["equals"] = Field(
           description="Passes if the returned value equals 'value' exactly."
       )
       value: Any = Field(
           default=None, description="The value the step must return to pass.", examples=[5]
       )
       indexed: list[Any] | None = Field(
           default=None,
           description=(
               "Instead of 'value': one expected value per run of an indexed step, "
               "in the order of its indexed inputs."
           ),
           examples=[[6, 8, 10]],
       )

       @model_validator(mode="after")
       def _value_or_indexed(self) -> Self:
           has_value = "value" in self.model_fields_set
           has_indexed = "indexed" in self.model_fields_set
           if has_value and has_indexed:
               _refuse("an equals entry takes 'value' or 'indexed', not both")
           if not has_value and not has_indexed:
               _refuse("an equals entry needs 'value' (or 'indexed' on an indexed step)")
           if has_indexed and not self.indexed:
               _refuse("an indexed list is empty; it needs one value per run")
           return self
   ```
   `OUTPUT_TYPES["equals"]` stays `("value",)`.
   For `RangeOutput`:
   ```python
   def _range_bound(value: Any) -> Any:
       """A bound is a number, or {indexed: [...]} on an indexed step."""
       if isinstance(value, dict):
           if INDEXED_KEY not in value:
               _refuse("a bound is a number, or {indexed: [...]} on an indexed step")
           _indexed_entry(value)
       return value

   RangeBound = Annotated[Any, AfterValidator(_range_bound)]
   ```
   and type `min: RangeBound`, `max: RangeBound` (keep their `Field(...)` descriptions; extend each with ", or {indexed: [...]}").

5. The step-level check, shared:
   (Import `is_indexed_step` at the top too, with the other three names.)
   ```python
   def _check_indexed_step(step: BaseModel) -> None:
       """All indexed lists of one step share one length; such a step carries no id."""
       data = step.model_dump(exclude_unset=True)
       if not is_indexed_step(data):
           return
       try:
           run_count(data)
       except ValueError as error:
           _refuse(str(error))
       if "id" in step.model_fields_set:
           _refuse("an indexed step becomes several steps and cannot carry an 'id'")
   ```
   Add to `_OrdinaryStep`:
   ```python
   @model_validator(mode="after")
   def _indexed_lists_agree(self) -> Self:
       _check_indexed_step(self)
       return self
   ```
   Note `model_dump()` turns `EqualsOutput` back into `{"type": "equals", "indexed": [...]}` — exactly what `indexed_lists()` reads. Empty-list messages from `run_count` say "empty", which the parametrized test expects.

6. `SequenceStepSchema`: replace `inputs: None = None` with
   ```python
   inputs: dict[Any, InputEntry] = Field(
       default_factory=dict,
       description=(
           "The called sequence's parameters, by name - every one it declares, and "
           "nothing else. {indexed: [...]} runs the sequence once per value."
       ),
       examples=[{"slot": {"indexed": [1, 2, 4]}, "mode": "fast"}],
   )
   ```
   and add the same `_indexed_lists_agree` validator (an `id` is already refused by `REFUSED_KEYS`). Update its `steptype` description: "...; it shares the run's globals and takes its parameters from `inputs`."

7. `SequenceSchema` gains, after `image_path`:
   ```python
   parameters: Annotated[
       list[Annotated[StrictStr, AfterValidator(_parameter_name)]],
       AfterValidator(_parameter_names),
   ] = Field(
       default_factory=list,
       description=(
           "The values a Sequence step calling this sequence must give it through its "
           "'inputs'. A step inside reads one with {type: local, local_name: <name>}."
       ),
       examples=[["slot", "mode"]],
   )
   ```
   with two helpers modelled on `_report_name` / `_report_names` ("a parameter must be a name", "parameters names '<x>' twice").

8. Delete `INDEXED_STEP_REFUSED_KEYS`, `ParameterSet`, `IndexedStepSchema`, and `IndexedStepSchema.model_rebuild()`.

- [ ] **Step 4: Run to verify they pass**

Run: `.venv/Scripts/python -m pytest tests/unit_tests/test_recipe_schema.py -v`
Expected: PASS.

---

### Task 3: Runtime parameters and the Sequence step

**Files:**
- Modify: `src/pypts/step/runtime.py`, `src/pypts/step/step.py:448-478`, `src/pypts/step/sequence_step.py`
- Test: `tests/unit_tests/test_step.py`

**Interfaces:**
- Produces:
  - `Runtime.parameter_stack: list[dict[str, Any]]`
  - `Runtime.with_parameters(values: dict[str, Any]) -> ContextManager[None]`
  - `Runtime.get_parameter(name: str) -> Any` — raises `ValueError` when the running sequence has no value for `name`
  - `SequenceStep(sequence_name, sequence, step_name="", description="", inputs=None, skip=False, continue_on_error=True, image_path=None, graph=None)`
  - `sequence_step.REFUSED_KEYS` without `"inputs"`

- [ ] **Step 1: Write the failing tests** (append to `test_step.py`; it already imports `Runtime`, `ResultType`; import `Sequence` from `pypts.recipe.recipe` and `SequenceStep` where needed, as the existing sequence tests there do)

```python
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
    step = WaitStep(step_name="W", wait_time=0, inputs={"slot": {"type": "local", "local_name": "slot"}})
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
    step = WaitStep(step_name="W", wait_time=0, inputs={"slot": {"type": "local", "local_name": "slot"}})

    result = step.run(Runtime())

    assert result.result is ResultType.ERROR
```

(`WaitStep(wait_time, **kwargs)` passes `inputs` through to `Step`; only the *schema* refuses `inputs` on a Wait, so a direct construction is fine for these unit tests.)

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/Scripts/python -m pytest tests/unit_tests/test_step.py -k "parameter or local_input or hands_its_inputs" -v`
Expected: FAIL (`with_parameters` does not exist).

- [ ] **Step 3: Implement**

`runtime.py` — in `__init__`, after `excluded_step_ids`:
```python
        #: The parameters of the sequences being run, innermost last: one dict
        #: per Sequence call, pushed by with_parameters() for exactly as long as
        #: the called sequence runs. Read-only to the steps - a `local` input
        #: reads the top one; nothing writes it.
        self.parameter_stack: list[dict[str, Any]] = []
```
After the globals methods:
```python
    # --- parameters: what the running sequence was called with ----------------

    def get_parameter(self, name: str) -> Any:
        """
        The value the running sequence was called with for `name`.

        Raises:
            ValueError: the running sequence has no value for it - it was
                started on its own, not called, so nothing supplied one.
        """
        if not self.parameter_stack or name not in self.parameter_stack[-1]:
            raise ValueError(
                f"the parameter '{name}' has no value: the sequence was not called with "
                f"it (a sequence with parameters gets them from the Sequence step that "
                f"calls it)"
            )
        return self.parameter_stack[-1][name]

    @contextmanager
    def with_parameters(self, values: dict[str, Any]) -> Iterator[None]:
        """Run the block with `values` as the running sequence's parameters."""
        self.parameter_stack.append(dict(values))
        try:
            yield
        finally:
            self.parameter_stack.pop()
```
Rewrite the module docstring paragraph "What is left is exactly what steps communicate through..." to: `globals` is the one *writable* scope; a called sequence's `parameters` are read-only values its call supplies, held in `parameter_stack` (reinstated 2026-12-15, read-only this time — the old `locals` frame was writable and is still gone). Update the class docstring line to "The run's globals, the parameters of the running calls, the five seams...".

`step.py` `process_inputs()` — add before `case _:`:
```python
                case "local":
                    resolved[input_name] = runtime.get_parameter(input_config["local_name"])
```
and extend the docstring: "`local` reads a parameter of the sequence the step is in - what the Sequence step calling it supplied (Runtime.get_parameter())."

`sequence_step.py`:
- `REFUSED_KEYS`: delete the `"inputs"` entry.
- Constructor: add `step_name: str = ""` after `sequence`, and `inputs: dict[str, Any] | None = None` after `description`. Body:
  ```python
        if not description:
            description = sequence.description
        # A call is named after the sequence it calls; an indexed call is
        # given its row's name by the expansion ("AIO_Tests [slot=2]").
        if not step_name:
            step_name = sequence.name
        super().__init__(
            step_name=step_name,
            description=description,
            inputs=inputs,
            ...
  ```
- `_step()`:
  ```python
        with runtime.with_parameters(step_input):
            _result, self.child_results = run_sequence(
                runtime, self.sequence, skip_reason=skip_reason
            )
  ```
- Docstrings: the module docstring's "a called sequence shares the run's globals, so it carries no `inputs`" becomes "a called sequence shares the run's globals, and its `inputs` are the called sequence's `parameters` - read-only inside it with `{type: local}`". The `REFUSED_KEYS` `step_name` sentence stays (an author still may not write one).

- [ ] **Step 4: Run to verify they pass**

Run: `.venv/Scripts/python -m pytest tests/unit_tests/test_step.py -v`
Expected: PASS except tests that still use the old Indexed or the "Sequence refuses inputs" rule — those are fixed in Task 4.

---

### Task 4: The parser

**Files:**
- Modify: `src/pypts/recipe/recipe_parser.py`
- Test: `tests/unit_tests/test_recipe.py`

**Interfaces:**
- Consumes: Task 1 (`is_indexed_step`, `expand_indexed_step`), Task 2 (schema), Task 3 (`SequenceStep(step_name=, inputs=)`)

- [ ] **Step 1: Write the failing tests** (`test_recipe.py`). Delete the old Indexed tests listed below and their `INDEXED` fixture; add:

Old tests to delete (by name): `test_a_template_problem_reads_as_the_template_s`, `test_a_parameter_set_that_is_not_a_mapping_names_no_python_class`, `test_a_parameter_set_is_counted_from_one`, `test_a_bare_skip_on_an_indexed_step_leaves_the_template_s_own`, `test_an_indexed_step_is_expanded_into_real_steps_at_load_time`, `test_continue_on_error_on_the_wrapper_reaches_every_generated_step`, `test_generated_steps_have_ids_of_their_own` (rewrite below), `test_an_indexed_step_pre_fills_one_table_row_per_set` (rewrite below), `test_an_indexed_step_without_its_own_keys_is_refused_with_context`, `test_a_broken_template_is_reported_before_anything_is_built`, `test_the_indexed_keys_are_case_insensitive_but_parameter_names_are_not`, `test_a_sequence_step_cannot_be_the_template_of_an_indexed_step`, `test_an_indexed_step_inside_a_called_sequence_is_expanded_as_usual` (rewrite below), `test_an_indexed_template_picture_wins_over_the_wrapper`. `test_the_indexed_demo_recipe_expands_every_parameter_set` and `test_every_expanded_indexed_row_highlights_its_authored_block` are rewritten in Tasks 5 and 8. In `test_a_sequence_step_may_not_carry_a_step_name_inputs_outputs_or_id`, drop the `("inputs", ...)` case and rename it `..._step_name_outputs_or_id`.

```python
INDEXED = f"""\
name: Indexed
version: {CURRENT_VERSION}
---
sequence_name: Main
steps:
  - steptype: PythonModule
    step_name: Add numbers
    module: example_tests.py
    method_name: add
    inputs:
      a: {{Indexed: [2, 2, 4]}}
      b: {{indexed: [4, 6, 6]}}
    outputs:
      sum: {{type: equals, Indexed: [6, 8, 10]}}
"""


def test_an_indexed_step_is_expanded_into_real_steps_at_load_time():
    steps = Recipe.from_yaml_text(INDEXED).sequences["Main"].steps

    assert [step.name for step in steps] == [
        "Add numbers [a=2, b=4]",
        "Add numbers [a=2, b=6]",
        "Add numbers [a=4, b=6]",
    ]
    assert [step.inputs for step in steps] == [{"a": 2, "b": 4}, {"a": 2, "b": 6}, {"a": 4, "b": 6}]
    assert [step.outputs["sum"]["value"] for step in steps] == [6, 8, 10]


def test_generated_steps_have_ids_of_their_own():
    steps = Recipe.from_yaml_text(INDEXED).sequences["Main"].steps
    assert len({step.id for step in steps}) == 3


def test_an_indexed_step_pre_fills_one_table_row_per_run():
    summary = Recipe.from_yaml_text(INDEXED).to_summary()
    names = [row.step_name for row in summary[0].steps]
    assert names == ["Add numbers [a=2, b=4]", "Add numbers [a=2, b=6]", "Add numbers [a=4, b=6]"]


def test_unequal_indexed_lists_are_refused_with_the_step():
    text = INDEXED.replace("[4, 6, 6]", "[4, 6]")
    with pytest.raises(RecipeError) as error:
        Recipe.from_yaml_text(text)
    assert "Add numbers" in str(error.value)
    assert "same length" in str(error.value)


PARAMETERS = f"""\
name: Parameters
version: {CURRENT_VERSION}
globals:
  seen: []
---
sequence_name: Main
steps:
  - steptype: Sequence
    sequence_name: Slot
    inputs:
      slot: {{indexed: [1, 2, 4]}}
      mode: fast
---
sequence_name: Slot
parameters: [slot, mode]
steps:
  - steptype: PythonModule
    step_name: Even check
    module: example_tests.py
    method_name: is_even
    inputs:
      number: {{type: local, local_name: slot}}
    outputs:
      even: {{type: pass}}
"""


def test_an_indexed_call_runs_the_sequence_once_per_value():
    recipe = Recipe.from_yaml_text(PARAMETERS)
    recipe.base_dir = str(DEMOS / "common")
    main = recipe.sequences["Main"]

    assert [step.name for step in main.steps] == ["Slot [slot=1]", "Slot [slot=2]", "Slot [slot=4]"]
    _result, results = run_sequence(Runtime(base_dir=recipe.base_dir), main)

    inner = real_step_results(results)
    assert [r.inputs["number"] for r in inner] == [1, 2, 4]


@pytest.mark.parametrize(
    ("old", "new", "words"),
    [
        ("      mode: fast\n", "", "mode"),  # declared, not supplied
        ("      mode: fast\n", "      mode: fast\n      solt: 3\n", "solt"),  # supplied, not declared
    ],
)
def test_a_call_must_supply_exactly_the_declared_parameters(old, new, words):
    with pytest.raises(RecipeError) as error:
        Recipe.from_yaml_text(PARAMETERS.replace(old, new))
    assert words in str(error.value)
    assert "Slot" in str(error.value)


def test_a_local_the_sequence_does_not_declare_is_refused():
    text = PARAMETERS.replace("local_name: slot", "local_name: slto")
    with pytest.raises(RecipeError) as error:
        Recipe.from_yaml_text(text)
    assert "slto" in str(error.value)
    assert "Even check" in str(error.value)


PASSED_DOWN = f"""\
name: Passed down
version: {CURRENT_VERSION}
---
sequence_name: Main
steps:
  - steptype: Sequence
    sequence_name: Board
    inputs:
      slot: {{indexed: [1, 2, 4]}}
---
sequence_name: Board
parameters: [slot]
steps:
  - steptype: Sequence
    sequence_name: Slot
    inputs:
      slot: {{type: local, local_name: slot}}
      mode: fast
---
sequence_name: Slot
parameters: [slot, mode]
steps:
  - steptype: PythonModule
    step_name: Even check
    module: example_tests.py
    method_name: is_even
    inputs:
      number: {{type: local, local_name: slot}}
    outputs:
      even: {{type: pass}}
"""


def test_a_call_passes_its_own_parameter_down():
    recipe = Recipe.from_yaml_text(PASSED_DOWN)
    recipe.base_dir = str(DEMOS / "common")

    _result, results = run_sequence(Runtime(base_dir=recipe.base_dir), recipe.sequences["Main"])

    assert [r.inputs["number"] for r in real_step_results(results)] == [1, 2, 4]


def test_a_sequence_with_parameters_started_on_its_own_errors_where_it_reads_one():
    recipe = Recipe.from_yaml_text(PARAMETERS)
    recipe.base_dir = str(DEMOS / "common")

    result, results = run_sequence(Runtime(base_dir=recipe.base_dir), recipe.sequences["Slot"])

    assert result is ResultType.ERROR
    assert "slot" in results[0].error_summary


def test_an_indexed_step_inside_a_called_sequence_is_expanded_as_usual():
    text = PARAMETERS.replace(
        "      number: {type: local, local_name: slot}\n",
        "      number: {indexed: [6, 8]}\n",
    )
    recipe = Recipe.from_yaml_text(text)
    first_call = recipe.sequences["Main"].steps[0]
    assert [s.name for s in first_call.sequence.steps] == [
        "Even check [number=6]",
        "Even check [number=8]",
    ]
```
(`StepResult.error_summary` is set by `set_error()` from the exception's headline. `run_sequence` returns the worst verdict of its steps via `evaluate_multiple_step_results` — confirm ERROR ranks above DONE there.)

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/Scripts/python -m pytest tests/unit_tests/test_recipe.py -v`
Expected: the new tests FAIL.

- [ ] **Step 3: Implement in `recipe_parser.py`**

1. Module docstring (lines 22-27): "each sequence's indexed steps expand as it is built, one ordinary step mapping per position of their `{indexed: [...]}` lists (pypts.step.indexed_step), and a Sequence step gets a fresh copy of the sequence it calls, built the same way, after its `inputs` are checked against the called sequence's `parameters`".
2. Line 240-242 comment: drop "and an Indexed step must still see that its wrapper said nothing about `skip`"; keep "A sequence keeps only what the recipe wrote - the step constructors own their defaults."
3. Lines 278-279: replace with "Every document is built, each as the root of its own call tree, so any sequence can be started."
4. `_normalize_step`: delete the `if indexed_step.is_indexed_step(...)` branch; delete `_normalize_indexed_step`. In `_normalize_entry`, after lowercasing `type`:
   ```python
    # A range bound may be {indexed: [...]}; `indexed` is the recipe's own word.
    for bound in ("min", "max"):
        if isinstance(config.get(bound), dict):
            config[bound] = _lowercase_keys(config[bound])
   ```
   Inputs entries are already lowercased by `_normalize_entry` (`{Indexed: [...]}` → `{indexed: [...]}`) — the `Indexed:` spelling in the `INDEXED` fixture pins that.
5. `_build_sequence`: `parameters = tuple(str(name) for name in document["parameters"])` and pass it to both `_build_steps(...)` calls as a new last argument.
6. `_build_steps(..., parameters: tuple[str, ...])`:
   ```python
    for position, step_data in enumerate(expanded, start=1):
        _check_locals(sequence_name, position, step_data, parameters)
        if sequence_step.is_sequence_step(step_data):
            ...
   ```
7. New:
   ```python
def _check_locals(
    sequence_name: str, position: int, step_data: dict[str, Any], parameters: tuple[str, ...]
) -> None:
    """Every `local` input names a parameter its own sequence declares - else a typo."""
    inputs = step_data.get("inputs")
    if not isinstance(inputs, dict):
        return
    for input_name, entry in inputs.items():
        if not isinstance(entry, dict) or entry.get("type") != "local":
            continue
        local_name = entry.get("local_name")
        if local_name in parameters:
            continue
        declared = ", ".join(parameters)
        if not declared:
            declared = "none"
        raise RecipeError(
            f"Sequence '{sequence_name}', step {position} ('{_step_label(step_data)}'): "
            f"input '{input_name}' reads the parameter '{local_name}', which '{sequence_name}' "
            f"does not declare. Its parameters: {declared}"
        )
   ```
8. `_called_sequence`, after the main-sequence check and before the cycle check:
   ```python
    declared = [str(name) for name in document.get("parameters") or []]
    supplied = [str(name) for name in step_data.get("inputs") or {}]
    missing = [name for name in declared if name not in supplied]
    if missing:
        raise RecipeError(
            f"{where}: '{called_name}' needs a value for {', '.join(missing)}. "
            f"Give every parameter it declares under 'inputs': {', '.join(declared)}"
        )
    unknown = [name for name in supplied if name not in declared]
    if unknown:
        listed = ", ".join(declared)
        if not listed:
            listed = "none"
        raise RecipeError(
            f"{where}: '{called_name}' has no parameter {', '.join(unknown)}. "
            f"Its parameters: {listed}"
        )
   ```
   (`called_name` is assigned just above the cycle check today — move that line up.)
9. `_expand_indexed_steps`: docstring "Replace every indexed step with the ordinary steps it stands for"; the body keeps working unchanged with the new `is_indexed_step`/`expand_indexed_step`. The `step_name` fallback becomes `_step_label(step_data) or "<unnamed>"`.
10. `_build_step_or_refuse` already uses `step_name or sequence_name` — unchanged.

- [ ] **Step 4: Run to verify they pass**

Run: `.venv/Scripts/python -m pytest tests/unit_tests/test_recipe.py tests/unit_tests/test_step.py tests/unit_tests/test_recipe_schema.py -v`
Expected: PASS, except demo-recipe tests (Task 8) and step-source tests (Task 5).

- [ ] **Step 5: Leftover check**

Run: `grep -rn "TEMPLATE_KEY\|SETS_KEY\|INDEXED_STEPTYPE\|parameter_sets\|IndexedStepSchema\|EXPANDED_STEP_TYPES" src tests`
Expected: only hits in files Tasks 5-7 still change (`step_source.py`, `verificator.py`, `schema_form.py` and their tests). The `test_step.py` registry-pinning tests at ~148-160 that import `EXPANDED_STEP_TYPES` become: `assert set(STEP_TYPE_REQUIRED) == set(STEP_TYPES)`; delete the second one.

---

### Task 5: Step sources (the click panel and the Editor's row origin)

**Files:**
- Modify: `src/pypts/recipe/step_source.py:228-298` and its module docstring
- Test: `tests/unit_tests/test_recipe.py` (`test_every_expanded_indexed_row_highlights_its_authored_block`, plus one new)

- [ ] **Step 1: Rewrite the highlight test and add an indexed-call test**

Rewrite `test_every_expanded_indexed_row_highlights_its_authored_block` to write `INDEXED` to `tmp_path / "r.yml"`, call `step_source.step_sources_by_sequence(str(path))`, and assert the three `Main` rows all have the same `first_line`/`last_line` as the authored `- steptype: PythonModule` block (keep the original test's assertions style — read it before rewriting). New:

```python
def test_an_indexed_call_gives_each_run_its_call_row_and_the_called_rows(tmp_path):
    path = tmp_path / "r.yml"
    path.write_text(PARAMETERS, encoding="utf-8")
    recipe = Recipe.from_file(str(path))

    sources = step_source.step_sources_by_sequence(str(path))

    # Same order as the step table: call, its step, call, its step, ...
    rows = recipe.sequences["Main"].to_summary().steps
    assert len(sources["Main"]) == len(rows) == 6
```
(Check the existing step-source tests for the exact return shape of `step_sources_by_sequence` and how they compare it with `to_summary()`; mirror them.)

- [ ] **Step 2: Run to verify the new one fails**

Run: `.venv/Scripts/python -m pytest tests/unit_tests/test_recipe.py -k "step_source or highlights or indexed_call" -v`
Expected: FAIL (an indexed call yields 3 rows, not 6).

- [ ] **Step 3: Restructure `_rows()`**

Replace the `if indexed_step.is_indexed_step(step_data): ... continue` block and the code after it with one loop over the generated mappings:

```python
            generated_steps = [step_data]
            if indexed_step.is_indexed_step(step_data):
                # Every generated row points at the authored block it came from.
                generated_steps = indexed_step.expand_indexed_step(step_data)
            for generated in generated_steps:
                rows.extend(
                    _rows_of_one(generated, document, documents, chain, base_dir, first, last, origin)
                )
```
and move the existing per-step body (plain step row, or call row + called rows) into
```python
def _rows_of_one(
    step_data: dict[str, Any],
    document: _Document,
    documents: dict[str, _Document],
    chain: tuple[str, ...],
    base_dir: str,
    first: int,
    last: int,
    origin: StepOrigin,
) -> list[StepSource]:
    """The rows of one (generated) step: its own, and for a call those of what it calls."""
```
unchanged in behaviour. Update the module docstring: "The rows an indexed step expands into exist in no file, so each of them highlights the authored block they came from"; "an indexed step counted once per position" in the ordering contract; the origin paragraph's "The rows of an Indexed step all have the Indexed step as their origin" → "The rows of an indexed step all have that step as their origin".

- [ ] **Step 4: Run to verify they pass**

Run: `.venv/Scripts/python -m pytest tests/unit_tests/test_recipe.py -v`
Expected: PASS except the demo tests (Task 8).

---

### Task 6: Verificator

**Files:**
- Modify: `src/pypts/helper_applications/recipe_creator/verificator.py`
- Test: `tests/unit_tests/test_verificator.py`

- [ ] **Step 1: Tests.** Delete `test_a_template_field_points_into_the_template`, `test_a_parameter_set_problem_gets_the_parameter_set_hint`, `test_a_missing_template_gets_the_template_hint`, `test_a_template_with_an_unknown_steptype_gets_the_steptype_hint`, `test_a_missing_template_field_gets_the_template_steptype_s_hint`. Add (mirroring the file's existing helpers — read how other tests build a recipe text and call the verificator):

```python
def test_the_old_indexed_steptype_is_answered_with_the_new_form():
    issue = ...  # verify a recipe whose step has `steptype: Indexed`
    assert "{indexed: [...]}" in issue.hint


def test_unequal_indexed_lists_are_an_issue_on_their_step():
    issue = ...  # a PythonModule step with a: {indexed: [1, 2]}, b: {indexed: [1]}
    assert "same length" in issue.message
```
Fix the `locals` assertion at line ~340 if `REMOVED_SEQUENCE_KEYS['locals']`'s text changed (it reads the constant, so it follows automatically).

- [ ] **Step 2: Run, expect FAIL** — `.venv/Scripts/python -m pytest tests/unit_tests/test_verificator.py -v`

- [ ] **Step 3: Implement.** Remove the `INDEXED_STEP_REFUSED_KEYS` and `IndexedStepSchema` imports; in `_step_hint` delete the `steptype == "indexed"` template branch, the `INDEXED_STEP_REFUSED_KEYS` branch and the `parameter_sets` branch; delete `_template_hint`. In `_check_full_load` change the hint's last words to "counted from 1 with every indexed step already expanded." The unknown-steptype hint already appends `RENAMED_STEP_TYPES` (Task 2 set the sentence).

- [ ] **Step 4: Run, expect PASS.**

---

### Task 7: Recipe Editor form

**Files:**
- Modify: `src/pypts/helper_applications/recipe_editor/schema_form.py`
- Test: `tests/unit_tests/test_recipe_editor_form.py`, `tests/unit_tests/test_recipe_editor_window.py`

Why this is in scope: today `_inputs_group` shows every mapping as `global`; editing any input of a step that carries `{indexed: ...}` or `{type: local, ...}` would rewrite it to `{type: global, global_name: ...}` — silent corruption.

**Interfaces:**
- Produces (module-level, testable without Qt): `input_kind(entry: Any) -> str`, `input_entry(kind: str, text: str) -> Any`, `input_text(entry: Any) -> str`; kinds `"value"`, `"global"`, `"local"`, `"indexed"`.

- [ ] **Step 1: Tests** in `test_recipe_editor_form.py`. Delete `test_the_template_is_a_nested_form` and `test_parameter_sets_are_a_table_of_inputs_and_expectations`; replace the `Indexed` step in the file's fixture recipe (line ~49) with an inline indexed PythonModule step. Add:

```python
from pypts.helper_applications.recipe_editor.schema_form import input_entry, input_kind, input_text


@pytest.mark.parametrize(
    ("entry", "kind", "text"),
    [
        (2, "value", "2"),
        ({"type": "global", "global_name": "v"}, "global", "v"),
        ({"type": "local", "local_name": "slot"}, "local", "slot"),
        ({"indexed": [1, 2, 4]}, "indexed", "[1, 2, 4]"),
    ],
)
def test_every_input_form_round_trips(entry, kind, text):
    assert input_kind(entry) == kind
    assert input_text(entry) == text
    assert input_entry(kind, text) == entry
```
plus one form-level test in the style of the existing ones: load a recipe with `a: {indexed: [1, 2]}`, edit the *other* input's value, and assert `a` is still `{"indexed": [1, 2]}` in the model.

In `test_recipe_editor_window.py`, rewrite `test_expanded_indexed_rows_map_to_their_indexed_step` and its fixture (lines ~43-49) for the inline form: clicking any generated row selects the authored step.

- [ ] **Step 2: Run, expect FAIL** — `.venv/Scripts/python -m pytest tests/unit_tests/test_recipe_editor_form.py tests/unit_tests/test_recipe_editor_window.py -v`

- [ ] **Step 3: Implement**
  - Replace `_LITERAL_KIND`/`_GLOBAL_KIND` with explicit constants and the three helpers:
    ```python
#: An input entry's four kinds, as the inputs editor names them.
_LITERAL_KIND = "value"
_GLOBAL_KIND = "global"
_LOCAL_KIND = "local"
_INDEXED_KIND = INDEXED_KEY  # "indexed"
_INPUT_KINDS = (_LITERAL_KIND, _GLOBAL_KIND, _LOCAL_KIND, _INDEXED_KIND)


def input_kind(entry: Any) -> str:
    """Which of the four forms an inputs entry is written in."""
    if not isinstance(entry, dict):
        return _LITERAL_KIND
    if indexed_list(entry) is not None:
        return _INDEXED_KIND
    if entry.get("type") == _LOCAL_KIND:
        return _LOCAL_KIND
    return _GLOBAL_KIND


def input_text(entry: Any) -> str:
    """What the value box shows for an entry: the value, the name it reads, or the list."""
    kind = input_kind(entry)
    if kind == _GLOBAL_KIND:
        return value_text(entry.get("global_name"))
    if kind == _LOCAL_KIND:
        return value_text(entry.get("local_name"))
    if kind == _INDEXED_KIND:
        return value_text(entry[INDEXED_KEY])
    return value_text(entry)


def input_entry(kind: str, text: str) -> Any:
    """The entry the inputs editor writes for a kind and the text in its value box."""
    if kind == _GLOBAL_KIND:
        return {"type": _GLOBAL_KIND, "global_name": text.strip()}
    if kind == _LOCAL_KIND:
        return {"type": _LOCAL_KIND, "local_name": text.strip()}
    if kind == _INDEXED_KIND:
        return {INDEXED_KEY: read_value(text)}
    if text:
        return read_value(text)
    return ""
    ```
    (import `INDEXED_KEY, indexed_list` from `pypts.step.indexed_step`; drop the `INPUT_TYPES` import if nothing else uses it.)
  - `_inputs_group`: `commit()` writes `input_entry(kind_combo.currentText(), value_edit.text())`; each row uses `kind_combo.addItems(list(_INPUT_KINDS))`, `kind_combo.setCurrentText(input_kind(entry))`, `value_edit.setText(input_text(entry))`, placeholder per kind (`value`, `global_name`, `local_name`, `[1, 2, 3]`); `show_inputs()` uses `input_text(entry)`.
  - `_step_shape`: `input_shape = tuple((str(key), input_kind(entry)) for key, entry in inputs.items())`; delete `set_shape`, `template_shape` and `_keys_shape` if unused; return `(steptype, input_shape, output_shape)`. Docstring: "the type and the entries".
  - Delete `TEMPLATE`, `PARAMETER_SETS`, their `field_kind` branches, their `elif kind == ...` branches (~476-479), their entry in the `(SKIP, INPUTS, OUTPUTS, TEMPLATE, PARAMETER_SETS)` tuple (~497), and `_template_group` / `_parameter_sets_group`.
  - Outputs need nothing: `EqualsOutput.indexed` appears as its own box beside `value` because the row is built from `model_fields`; a range bound `{indexed: [1, 2]}` shows and reads back through `value_text`/`read_value`.

- [ ] **Step 4: Run, expect PASS.** Also run the "no recipe model field lands in YAML_BOX" test — `SequenceSchema.parameters` must be `NAME_LIST`, `SequenceStepSchema.inputs` must be `INPUTS`.

---

### Task 8: The recipes

**Files:**
- Modify: `resources/recipes/indexedstep_recipes/indexedstep_demo.yml`, `resources/recipes/sequencestep_recipes/sequencestep_demo.yml`, `resources/recipes/showcase_recipes/showcase_full.yml`, `resources/recipes/showcase_recipes/showcase_automated.yml`
- Test: `tests/unit_tests/test_recipe.py` (`test_the_indexed_demo_recipe_expands_every_parameter_set` → `..._expands_every_position`, the sequence demo tests at ~764/785, and every showcase test that pins row names or counts — find them with `grep -n "SHOWCASE\|SEQUENCE_DEMO\|INDEXED_DEMO" tests/unit_tests/*.py`)

- [ ] **Step 1: Convert each `Indexed` block mechanically.** Rule: the template's keys move up onto the step; `step_name` and `description` stay; each input name gets `{indexed: [<its value in set 1>, <set 2>, ...]}` in set order; each `expect` name becomes `{type: equals, indexed: [...]}` in set order. Example (`showcase_full.yml` "Indexed steps"):

```yaml
  - steptype: PythonModule
    step_name: Add numbers
    description: Ten additions, each checked against its own expected sum.
    module: ../common/example_tests.py
    method_name: add
    inputs:
      a: {indexed: [1, 2, 10, 0, -4, 100, 7, -6, 1.5, 6]}
      b: {indexed: [1, 3, 5, 0, 4, 250, 8, -9, 2.5, 7]}
    outputs:
      sum: {type: equals, indexed: [2, 5, 15, 0, 0, 350, 15, -15, 4.0, 13]}
  - steptype: PythonModule
    step_name: Even check
    description: The same passfail check over three numbers.
    module: ../common/example_tests.py
    method_name: is_even
    inputs:
      number: {indexed: [2, 4, 6]}
    outputs:
      even: {type: passfail}
```
Check each file's own values — `indexedstep_demo.yml` expects `12` for `6 + 7` (its deliberate FAIL) and checks `7` in Even check (its deliberate FAIL); `sequencestep_demo.yml`'s Calibrate expects `12` (deliberate FAIL); the showcases' copies may differ. Preserve every value exactly. Rewrite each file's comments that explain `Indexed`/`template`/`parameter_sets`/"row-wise sets" for the new form (run i takes the i-th value of each list; lists of one length; the old shortest-list truncation is refused instead). `sequencestep_demo.yml` line ~106-108's "(An Indexed step cannot *repeat* a group ...)" becomes a pointer to the new parameterized group below.

- [ ] **Step 2: Add a parameterized group to `sequencestep_demo.yml`** and mirror it in both showcases' Sequence section:

```yaml
  # A group called once per value: the call's inputs are the group's
  # parameters, read inside with {type: local}. Three calls, three rows each.
  - steptype: Sequence
    sequence_name: Parity
    inputs:
      number: {indexed: [2, 4, 6]}
```
appended to Main's `steps` before the teardown, and a new document:
```yaml
---
sequence_name: Parity
description: One number, checked - called once per value from Main.
parameters: [number]
steps:
  - steptype: PythonModule
    step_name: Even check
    module: ../common/example_tests.py
    method_name: is_even
    inputs:
      number: {type: local, local_name: number}
    outputs:
      even: {type: passfail}
```

- [ ] **Step 3: Update the demo tests** to the new names and counts. Run each recipe, read the actual rows, and pin them — e.g. the sequence demo run test gains `("Parity [number=2]", ResultType.PASS)`, `("Parity [number=4]", ResultType.PASS)`, `("Parity [number=6]", ResultType.PASS)` before `Shutdown`. Then:

Run: `.venv/Scripts/python -m pytest tests/unit_tests/test_recipe.py -v`
Expected: PASS.

- [ ] **Step 4: Run the headless runner on each converted recipe** and check the verdicts match the comments:

```bash
.venv/Scripts/python -m pypts --mode headless --recipe resources/recipes/indexedstep_recipes/indexedstep_demo.yml
.venv/Scripts/python -m pypts --mode headless --recipe resources/recipes/sequencestep_recipes/sequencestep_demo.yml
.venv/Scripts/python -m pypts --mode headless --recipe resources/recipes/showcase_recipes/showcase_automated.yml
```
Expected: FAIL exit code with exactly the deliberate FAIL rows (see `api/api.md` for the exit codes). `showcase_full.yml` needs an operator — load it in the GUI (`python -m pypts`) and check the step table pre-fills the generated rows.

---

### Task 9: Documentation

Re-read every file against the final code. Delete what is no longer true; no stale sentence beside a corrected one. Every identifier named must exist.

- [ ] `src/pypts/step/step.md`:
  - §1 table row 10: `IndexedStep` → "indexed values (`{indexed: [...]}`)", status "✅ done, reshaped", "replaced by load-time expansion of inline lists — §2.9". Sentence under the table about `Indexed` being "in the rules but never in the registry" — delete.
  - §2.8: refusals now `step_name`, `outputs`, `id`; new paragraph **Parameters** (the `parameters:` key, `inputs` on the call, missing/unknown refused at load, `local` read-only via `Runtime.get_parameter()` / `with_parameters()`, an undeclared `local` refused at load, a parameterized sequence started on its own: the reading step is ERROR); **indexed calls** (`{indexed: [...]}` on a call's inputs → one call per value, named `Seq [x=1]`); delete "An `Indexed` step whose `template` is a Sequence step is refused too…"; in "Stage 1 is transitional", delete only-main-runs (and say every sequence stays startable).
  - §2.9 rewritten for the inline form (syntax, equal-length rule, naming, `id` refused, fields copied, outputs: `equals indexed`, `range` bounds; where the rules live: `recipe_schema._input_entry` / `_indexed_entry` / `_check_indexed_step`, `EqualsOutput`, `RangeBound`; expansion `indexed_step.expand_indexed_step` via `recipe_parser._expand_indexed_steps`). Keep the "N fixed at load" cost. Say that per-position expectations replace the old `expect` sets, and that `Indexed`/`template`/`parameter_sets` were removed 2026-12-15.
  - §3.1 lines ~584-585, §3.3 (`indexed: true` bullet), §3.4 (the Indexed exception and "Indexed generates the short form"), §3.5 (one writable scope + read-only parameters), §3.8/§3.9 Indexed bullets: update.
- [ ] `src/pypts/recipe/recipe.md`: the Indexed mentions (6) and line 298 (remove only-main-runs).
- [ ] `src/pypts/helper_applications/recipe_editor/recipe_editor.md`: the form's input kinds (value/global/local/indexed); template and parameter-sets groups removed.
- [ ] `src/pypts/helper_applications/recipe_creator/recipe_creator.md`: grep for Indexed; update if named.
- [ ] `src/pypts/hmi/gui/gui.md`: its one Indexed mention.
- [ ] `docs/Usage_manuals/recipe_guide.html`: the five Indexed places, the inputs/outputs vocabulary (`local`, `{indexed}`, `equals indexed`, range bounds), the sequence keys (`parameters`), the Sequence step (`inputs`), line 450 (remove "every sequence can still be started, not only main" from the open list), §11 old-type status table (IndexedStep → indexed values).
- [ ] `docs/Usage_manuals/migration_instructions.html`: old `indexed: true` + `type: direct` → `{indexed: [...]}`; old `SequenceStep` with `parameters`/`locals`/`type: local` → `parameters` + call `inputs` + `{type: local, local_name}`.
- [ ] `docs/Usage_manuals/pypts_implementation_status.html`: a new dated section for this change (what, where, tests); mark §1.23 superseded by it in one line; remove "only main runs" from every roadmap list (grep `main` near "runnable"/"started"/"stage 2"); add the roadmap TODO "Recipe Creator: offer `parameters`, call `inputs` and indexed values in the add-step form".
- [ ] `CLAUDE.md` architecture block: `step/ ... Indexed — expanded at load time` → "indexed values expanded at load time".
- [ ] `src/pypts/step/__init__.py` (done in Task 1 — re-read).

Run: `grep -rn -i "parameter_sets\|steptype: Indexed\|IndexedStepSchema\|only.main.runs\|only-main" src docs CLAUDE.md resources/recipes --include=*.md --include=*.html --include=*.py --include=*.yml | grep -v Old_`
Expected: no hits except historical sentences in the status page that are explicitly marked superseded.

---

### Task 10: Quality gates

- [ ] **Step 1:** `.venv/Scripts/python -m pytest tests` in the background (~19 min). Expected: all pass, including `tests/quality_tests/` (ruff, mypy, pyhal independence).
- [ ] **Step 2:** Fix whatever fails; re-run the failing files, then the full suite once more.
- [ ] **Step 3:** Report: what was built, test results with counts, which documents were updated, anything skipped or untested (e.g. `showcase_full.yml` checked only by load + table in the GUI), and the drift noticed but not fixed.
- [ ] **Step 4:** Propose the commit(s) to the user, naming the files; commit only on their OK, with `git add <files>` (never `-A`).
