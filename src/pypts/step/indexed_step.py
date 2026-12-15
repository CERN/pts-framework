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
