# SPDX-FileCopyrightText: 2025 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
steptype name -> step class, and the one function that builds a step.

This is the replacement for the old engine's factory, an eval() over the
steptype string - arbitrary code execution driven by a recipe
file, with a NameError as its only diagnostic. Here a recipe can only ever
select from this dict, and an unknown name gets an error that lists what
would have worked.

The dict is the whole mechanism on purpose: roadmap Phase 2 swaps it for
entry-point discovery (pip-installed step plugins) without changing
build_step()'s signature, and built-in types keep registering through the
same table.
"""

from typing import Any

from pypts.step.python_module_step import PythonModuleStep
from pypts.step.sequence_step import SequenceStep
from pypts.step.step import Step
from pypts.step.user_interaction_step import UserInteractionStep
from pypts.step.user_loading_step import UserLoadingStep
from pypts.step.user_write_step import UserWriteStep
from pypts.step.wait_step import WaitStep

#: Every steptype a recipe may name, keyed lowercase - the YAML spelling is
#: case-insensitive (the old factory lower-cased eight of ten types and
#: forgot the SSH two, which therefore only worked in exact case). The YAML
#: names drop the class names' Step suffix: `PythonModule`, `Wait`. The keys
#: must match pypts.recipe.recipe_schema.STEP_TYPE_REQUIRED - a unit test pins that.
STEP_TYPES: dict[str, type[Step]] = {
    "pythonmodule": PythonModuleStep,
    "userinteraction": UserInteractionStep,
    "userwrite": UserWriteStep,
    "userloading": UserLoadingStep,
    "wait": WaitStep,
    "sequence": SequenceStep,
}


def build_step(step_data: dict[str, Any]) -> Step:
    """
    Build one step from its YAML mapping.

    Every key except `steptype` becomes a constructor argument. The recipe
    layer has already refused an unknown key (recipe_schema.py); a constructor
    error here - a TypeError, a ValueError - is wrapped by the recipe layer with
    the sequence and step context. The caller's dict is not touched.
    """
    step_type = step_data["steptype"]
    step_class = STEP_TYPES.get(step_type.lower())
    if step_class is None:
        raise ValueError(
            f"Unknown steptype {step_type!r}. Available: {', '.join(sorted(STEP_TYPES))}"
        )

    constructor_arguments = {}
    for name, value in step_data.items():
        if name != "steptype":
            constructor_arguments[name] = value
    return step_class(**constructor_arguments)
