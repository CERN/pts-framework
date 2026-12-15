<!--
SPDX-FileCopyrightText: 2026 CERN <home.cern>

SPDX-License-Identifier: CC-BY-SA-4.0
-->

# recipe — the data layer

Data only. No execution, no queues, no imports of the Sequencer. A `Sequence` holds `Step`
objects, but the step classes and the steptype registry belong to `pypts.step`
(`step/step.md`). The user-facing format reference is `docs/Usage_manuals/recipe_guide.html`.

## Files

| File | Owns |
|------|------|
| `recipe.py` | `Recipe`, `Sequence`, `RecipeError` — the data objects, plus the `from_file` / `from_yaml_text` facades |
| `recipe_schema.py` | The format rules: the constants (same names as the old `rules.py`, read by the Recipe Creator and `step_source.py`) and the Pydantic models every document is validated with — `HeaderSchema`, `SequenceSchema`, `AnyStepSchema` and one model per steptype. `recipe_parser.py` validates with the models; the Recipe Creator's verificator and the Recipe Editor's form read them too (`STEP_SCHEMAS`, `OUTPUT_SCHEMAS`) |
| `recipe_parser.py` | The whole load pipeline (below), `normalize_*`, `apply_defaults`, `current_recipe_version()` |
| `step_source.py` | `step_sources_by_sequence(path)` / `step_sources_from_text(text, base_dir)` — for each step-table row, the sequence document it belongs to as written and the step's lines in it, for the GUI's click panel, and the `.py` a PythonModule row runs, for its right-click *Open Python file* |

## Public entry points

```python
Recipe.from_file(path)                       # load from disk; sets base_dir
Recipe.from_yaml_text(text, file_name="")    # load from a string (tests, tools)
```

Both delegate to `recipe_parser.load_recipe()` / `parse_recipe()` (imported inside the
methods — the module-level dependency is parser → data) and raise `RecipeError` on any load
failure — one exception type for CORE to catch.

`recipe_parser.current_recipe_version()` is the `major.minor` a recipe should declare to match
the running pypts (empty when there is no package metadata). Templates, generators and tests
ask it rather than rebuilding the rule.

For a tool that checks a recipe rather than loads it — the Recipe Creator's verificator
(`helper_applications/recipe_creator/recipe_creator.md`):

- `parse_recipe(text, file_name, check_version=False)` — the whole load, without the version
  check (no log line, empty `load_notices`).
- `validate_document(raw, schema_cls, context)` — one normalized document against
  `HeaderSchema` or `SequenceSchema`: `([], model)` or `(problems, None)`, where each
  `SchemaProblem` carries `where` and `message` (the two halves of the sentence a
  `RecipeError` carries), `path` (the location in the document, as the YAML nests it, union
  tags left out, positions from 0) and `kind` (Pydantic's error type).
- `sequence_context(document, number)` — how a problem names a sequence document.
- `recipe_schema.STEP_SCHEMAS` — each steptype's model, to ask which keys it takes.

## The load pipeline (`recipe_parser.py`)

1. **Read** the file (`load_recipe` only). Unreadable → `RecipeError`.
2. **Parse** the YAML: document 1 is the header, every further document is a sequence. Empty
   file, bad YAML or a non-mapping header → `RecipeError`.
3. **Normalize** — the recipe language is case-insensitive. Keys of the header, sequences,
   steps and input/output entries are lowercased, and so are a step's `steptype` and an
   entry's `type`. Other values keep their case, and so do input/output *entry names*. A
   range bound written `{indexed: [...]}` has its key lowercased too (`_normalize_entry()`).
   The steptype's rule is public as
   `steptype_key(steptype)` (`"Wait"` → `"wait"`, anything not text → `""`), for a tool that
   looks a step up in `STEP_TYPE_REQUIRED` or `STEP_SCHEMAS` — the Recipe Creator's form does.
4. **Validate** (`recipe_schema.py`, via `validate_document()`) —
   `HeaderSchema.model_validate()` on the header, `SequenceSchema.model_validate()` on every
   sequence document, which checks every step through `AnyStepSchema`; a sequence document
   that is not a mapping is the problem `document N is not a mapping`. **All problems are
   collected and raised as one `RecipeError`**, so the author fixes the file in one round.
   Each problem (`SchemaProblem`) is Pydantic's own message at a location
   `_describe_problem()` makes
   findable: `sequence 'Main', steps[1] 'Only wait': wait_time: Field required` — steps
   counted from 1 and named, the union tag Pydantic puts in the path left out, a number key
   shown as a name (`outputs -> 1`), not a position. Three messages are reworded: a missing
   or bare `steptype:` / output `type:` reads `Field required`, an unknown one
   `steptype 'x' is not one of: …`, and a non-mapping where a model is expected
   `Input should be a valid dictionary` (without Pydantic's class name). The header
   then comes back as `model_dump()` with its defaults filled in (`report_metadata` names
   stripped); each sequence as `model_dump(exclude_unset=True)` — only what the recipe
   wrote, with numbers read as text where a name is expected, so the step constructors keep
   their own defaults.
5. **Version check** (unless `check_version=False`) — `_check_framework_version()` compares the header's `version` (the
   pypts version the recipe was written for) with the running pypts, **major.minor only**.
   Warn-only during the refactor: an ERROR in the log and the sentence added to
   `Recipe.load_notices`; the recipe still loads, and CORE shows the notice to the operator.
   Hard refusal is planned for ~v1.0.
6. **Whole-file checks** — duplicate sequence names (case-insensitive), at least one
   sequence, `main_sequence` exists (case-insensitive; empty means the first sequence).
7. **Build** — each sequence, each step through `step.registry.build_step()` (a `KeyError`,
   `ValueError` or `TypeError` from a constructor becomes a `RecipeError` naming sequence,
   position and step). The first thing `_build_steps()` does is expand every step
   carrying an indexed value (`{indexed: [...]}`) into one ordinary step mapping per position
   (`_expand_indexed_steps()` → `step/indexed_step.py`) — so steps inside called sequences
   expand too, and nothing downstream ever sees an indexed value. Then every step's `local`
   inputs are checked against its sequence's `parameters` (`_check_locals()`), and a
   `Sequence` step gets a fresh copy of the sequence it calls (below). `_build_sequence()`
   fills a sequence's absent optional keys from `SEQUENCE_DEFAULTS` with `apply_defaults()`.
8. **Resolve pictures** (`load_recipe` only, once `base_dir` is set) — `resolve_images()`
   makes every `image_path` absolute: each sequence's, each step's (teardown steps and the
   copies inside called sequences included), against the recipe's folder, with
   `step.operator_prompt.resolve_image_path()`. **A file that is not there is not an
   error**: one WARNING per place it is named (a called sequence is built once per call, but
   said once), the path is kept absolute, and one sentence listing them all is added to
   `load_notices` — the GUI shows "No image available" in its place (`hmi/gui/gui.md` §18).
   `parse_recipe()` alone has no folder, so a recipe from text keeps its paths as written.
9. **Check Python modules** (`load_recipe` only) — `check_python_modules()` walks the same
   ground as `resolve_images()` and asks
   `step/python_module_step.py: module_method_problem()` about every `PythonModule` step: the
   file the `module:` would run is resolved (never executed) and AST-scanned for a top-level
   binding of `method_name`. A missing file (only when `module:` ends in `.py` — a suffix-less
   name that resolves to no file is presumed dotted and not checked), a file that does not
   parse, or a missing name is **not an error** — the scan cannot see dynamically built attributes — so each is one
   WARNING, said once per place (a called sequence is built more than once but warned about
   once), and one sentence listing them all goes into `load_notices`. A dotted `module:` is
   not checked: finding it would import its parent package, a side effect the load must not
   have. `parse_recipe()` alone has no folder, so a recipe from text is not checked.

## Key types

**`Recipe`**:
- `name`, `description`, `version`, `globals`, `main_sequence`
- `sequences: dict[str, Sequence]` — in document order
- `report_metadata: tuple[str, ...]` — globals the Report stamps on every CSV row and in
  the HTML header
- `load_notices: tuple[str, ...]` — the sentences the operator sees once it has loaded:
  the version check's, and the missing-pictures and PythonModule-mistakes ones from
  `load_recipe`. Empty when all is well; never a reason not to load
- `file_name` — set by both entry points when given; `base_dir` — the file's folder, set only
  by `from_file` (what a `PythonModule` step's relative `module:` resolves against)
- `to_summary()` — every sequence's `SequenceSummary`, for `RecipeLoaded`

**`Sequence`**:
- `name`, `description`, `steps`, `teardown_steps`
- `image_path` — the picture the GUI shows while the sequence runs, for every step without
  one; absolute after `load_recipe`, None when the recipe names none
- `to_summary()` — pickle-safe `SequenceSummary` (carrying `image_path`): one `StepSummary` per step **including the
  teardown steps**, in run order, depth-first over calls (`summary_rows(depth)`): a `Sequence`
  step's row is followed by its own rows, and every row carries `depth`, `is_group` and the
  step's `image_path` and `graph`

## Sequence steps — the call tree

A `steptype: Sequence` step calls another sequence document by `sequence_name`
(`step/step.md` §2.8). The parser builds a
**fresh copy** of the called sequence for every call (`_build_steps()` →
`_called_sequence()`), so no two calls share a `Step` or a UUID, and a sequence may be called
any number of times. Refused with sequence, position and chain: an unknown `sequence_name`, a
call to the main sequence, recursion (`Main -> A -> B -> A`), a parameter the called sequence
declares and the call's `inputs` leave out, and an `inputs` name it does not declare. The
shape of the call (`sequence_name` required, and not empty or only spaces; `step_name`,
`outputs`, `id` refused with the reasons in `step/sequence_step.REFUSED_KEYS`; `inputs`
entries as any step's, `{indexed: [...]}` included) is checked by `SequenceStepSchema` in
`recipe_schema.py`.

**Parameters.** A sequence document may declare `parameters: [names]` (no defaults;
`SequenceSchema` refuses an empty name and a name given twice). A step inside reads one with
`{type: local, local_name: <name>}`; a `local` naming a parameter its own sequence does not
declare is refused at load (`_check_locals()`). An indexed call (`{indexed: [...]}` in a
call's `inputs`) expands into one call per value, rows named `Parity [number=2]`, … —
`step/step.md` §2.8 has the run-time half.

`step_source.py` walks the same depth-first order to give every step-table row its click-panel text.

Every sequence document is built, each as the root of its own tree, so every sequence can be
started, not only main. A sequence with parameters started on its own
runs; a step reading a parameter then ends in ERROR.

## Format rules (`recipe_schema.py`)

The constants below are plain data, read by the Recipe Creator's verificator and
`step_source.py`. The models in the same file encode the same rules for validation;
`tests/unit_tests/test_recipe_schema.py` pins every model's required fields against
`STEP_REQUIRED` / `STEP_TYPE_REQUIRED`.

| Name | Meaning |
|------|---------|
| `HEADER_REQUIRED` | `name`, `version` |
| `HEADER_DEFAULTS` | `description`, `main_sequence` (empty = first), `globals` (`{}`), `report_metadata` |
| `REPORT_METADATA_DEFAULT` | `("serial_number",)` — a convention, not a constraint; `[]` means none |
| `SEQUENCE_REQUIRED` / `SEQUENCE_DEFAULTS` | `sequence_name`, `steps` (at least one) / `description`, `image_path` (None), `parameters` (`[]`), `teardown_steps` |
| `STEP_REQUIRED` | `steptype`, `step_name` |
| `UNNAMED_STEP_TYPES` | `("sequence",)` — exempt from `step_name`; a Sequence step is named after the sequence it calls |
| `STEP_COMMON_DEFAULTS` | `description`, `image_path` (None), `graph` (None — the name of a live data stream, kept as written, never resolved as a path), `skip`, `continue_on_error` (default `True`) — accepted by every steptype |
| `STEP_TYPE_REQUIRED` | Per lowercase steptype: the extra required keys. **Its keys are the only steptypes a recipe may name** |
| `STEP_TYPE_NAMES` | Per lowercase steptype: its spelling for an author (`PythonModule`, `Wait`, …), as the guide and demos write it. The Recipe Creator's Add Step menus show these |
| `STEP_TYPE_DEFAULTS` | Per steptype: its optional keys and their defaults |
| `INPUT_TYPES` | `global` (needs `global_name`), `local` (needs `local_name`: a parameter of the step's sequence). A non-mapping input is a literal; `{indexed: [...]}` (no `type`) is an indexed value |
| `OUTPUT_TYPES` | `pass`, `passfail`, `equals` (`value`, or `indexed` in its place), `range` (`min`, `max`, either may be `{indexed: [...]}`), `global` (`global_name`). Every output is a mapping naming its type |

Removed sequence keys, on purpose: `setup_steps`, `outputs`, `locals`. There is one writable
variable scope, `globals`, for the whole run; `parameters` (read-only) is a key.

More constants serve a tool that checks or edits a recipe rather than loads it:

| Name | Meaning |
|------|---------|
| `OUTPUT_SCHEMAS` | Each output type's model, keyed as `OUTPUT_TYPES` (as `STEP_SCHEMAS` is for steptypes) |
| `PASSFAIL_REFUSED_STEP_TYPES` | Steptypes that refuse a `passfail` output (`userinteraction`, `userwrite`), each with what the step returns instead — the reason in the refusal |
| `output_types_for(steptype)` | `OUTPUT_SCHEMAS` without what the (lowercased) steptype refuses: the output-type list the Recipe Creator's and Editor v2's forms offer |
| `REMOVED_SEQUENCE_KEYS` | The three removed sequence keys above, each with the sentence telling an author what to do instead: the reason `validate_document()` gives when a sequence carries one |
| `RENAMED_STEP_TYPES` | Old steptype names (lowercased: `waitstep`, `sshconnectstep`, `indexed`, …) with what replaced them |

**The author-facing words live on the fields.** Every field an author can write carries
`Field(description=...)`, and every required one `examples=[...]`; the sentence saying what a
step type or output type *is* sits on its `steptype` / `type` tag field, so the class
docstrings stay for developers. Descriptions are plain sentences for the recipe author (no
YAML, no Python names) and examples are values, not YAML lines - the Recipe Creator's
verificator builds its hints from them, and they are written so its form can show them as
tooltips too. They are metadata only: no verdict depends on them.
`test_recipe_schema.py` fails, naming model and field, when one is missing.

The models, from the base down:

| Model | Is |
|------|---------|
| `_RecipeModel` | The base of every model: unknown keys refused, numbers read as text, a bare key absent |
| `HeaderSchema` / `SequenceSchema` | Document 1 / every further document |
| `_StepFields` | `STEP_COMMON_DEFAULTS`; base of `_NamedStep` and `SequenceStepSchema` |
| `_NamedStep` | `_StepFields` + `step_name`, `id`; base of `WaitStepSchema` |
| `_OrdinaryStep` | `_NamedStep` + `inputs`, `outputs`; base of the `PythonModule`, `UserInteraction`, `UserWrite`, `UserLoading` models |
| `PassOutput`, `PassfailOutput`, `EqualsOutput`, `RangeOutput`, `GlobalOutput` | One `outputs` entry each, picked by `type` (`OutputEntry`); `RangeOutput`'s bounds are `RangeBound` |

What the models add to the constants:

- A bare key (`description:`, read by YAML as `None`) counts as absent: an optional field
  keeps its default, a required one is `Field required` (`_RecipeModel`).
- An unknown key is **refused** in the header, a sequence, a step and an output entry
  (`extra="forbid"` on `_RecipeModel`, inherited by every model). Not in an
  `inputs` entry: that is a plain validator (`_input_entry()`), not a model (Known gaps). A typo
  (`teardown_step`, `main_sequnce`, `mx`) used to load in the header, a sequence or an
  output entry and quietly drop what it meant. A key in `REMOVED_SEQUENCE_KEYS` on a
  sequence is refused with its sentence instead of `Extra inputs are not permitted`
  (`recipe_parser.validate_document`). The old header `continue_on_error` and
  `recipe_version` are refused as plain unknown keys.
- A text field (`name`, `step_name`, `message`, `module`, …) takes text or a number, read
  as its text; a YAML boolean, date or list is refused. Mapping keys (`globals`, `inputs`,
  `outputs`) and global names stay exactly as written - a global is found by plain dict
  lookup. `report_metadata` entries must be strings (a number is refused, not coerced), and
  each name may appear once (`_report_names()`): it is one report column. Any name is
  allowed otherwise - the Report prefixes metadata columns (`report/report.md`).
- Every ordinary step also takes the `Step` constructor's `id`, `inputs` and `outputs` —
  except `Wait`, which refuses `inputs` and `outputs` with the reasons in
  `WAIT_STEP_REFUSED_KEYS`: `wait_time` is written directly on the step, and a wait
  returns nothing to judge or store.
- A `UserInteraction` or `UserWrite` step refuses a `passfail` output: its value is always
  text, never the bool passfail judges (`PASSFAIL_REFUSED_STEP_TYPES`, the one declaration
  both the refusal and `output_types_for()` read). A `UserLoading` also returns text (a
  path) but is left to the run-time check, by choice.
- An indexed value (`step/step.md` §2.9): `_indexed_entry()` takes `{indexed: [...]}` with
  nothing beside it, a non-empty list of plain values (no mapping); a `global` or `local`
  input cannot be indexed. `EqualsOutput` takes `value` or `indexed`, never both;
  `RangeBound` takes any value that is not a mapping, or `{indexed: [...]}`
  (`_range_bound()`). `_check_indexed_step()`, run by every
  step model with `inputs` (`_OrdinaryStep`, `SequenceStepSchema`), refuses lists of unequal
  length on one step and an indexed step carrying an `id`.

## `step_source.py` — the click panel's YAML

The GUI is another process and must not learn the recipe format, so this reads the file for
it: `step_sources_by_sequence(path)` → `{sequence_name: (StepSource per row, ...)}`. A
`StepSource` is **the sequence document the row's step belongs to, exactly as written**
(comments and formatting kept, from just after its `---` to just before the next), plus the
step's `first_line` / `last_line` in it (0-based, inclusive), which the panel highlights.
`StepSource.highlights` is False when nothing is highlighted. A row inside a called sequence
gets that sequence's document; every row an indexed step expands into highlights the
authored block. An indexed call gives, per position, the call row followed by the rows of
the called sequence (`_rows_of_one()`). Line positions come from
`yaml.compose_all` nodes; a list item is bounded by the next item's first line, with the blank
lines and comments in front of it trimmed off. A `Sequence` step's own row shows the *called*
sequence's whole document with nothing highlighted (`first_line = NO_LINE`), followed by that
sequence's rows. A call to a sequence no document has, or one already on the chain (the
parser refuses both), falls back to the call's own lines in the caller and adds no rows. `recipe_file_text(path)` is the whole file as written, for the toolbar's
recipe preview.

A `StepSource` also carries `python_file`, for the step table's right-click *Open Python
file*: the absolute path of the `.py` a PythonModule row runs, resolved against the recipe's
folder by `step/python_module_step.py: find_module_file()` — so it is the file a run would
use. A row of an indexed step gets its generated step's file; every other row, and a module that
cannot be found, gets `""`.

Each `StepSource` also carries its `origin` (`StepOrigin`): the step *as authored* the row
comes from — `sequence_name`, `list_name` (`steps` / `teardown_steps`), `index` in that list,
and its `first_line` / `last_line` in the **whole** text. Every row of an indexed step has that
step, a call row the Sequence step in the caller, a row inside a called sequence that
sequence's step. The Recipe Editor v2 goes from a table row to the step to edit with it.
`step_sources_from_text(text, base_dir, label)` is the same for text not on disk;
`step_sources_by_sequence(path)` reads the file and calls it, so the two always agree.

The row order must match `Sequence.to_summary()` (steps, then teardown, an indexed step once
per position, each call followed by the rows of the sequence it calls);
`tests/unit_tests/test_recipe.py` pins the two together. A failure is a DEBUG line and an
empty result (or a missing sequence), never an exception for the GUI.

## Adding a step type

The authoritative checklist is `step/step.md` §4. On the recipe side:

1. Add its required keys to `STEP_TYPE_REQUIRED` and its optional keys to
   `STEP_TYPE_DEFAULTS`, keyed lowercase, and its spelling to `STEP_TYPE_NAMES`. A unit test pins these keys against
   `step/registry.py`'s `STEP_TYPES`.
2. Add its model to `recipe_schema.py` (subclass `_OrdinaryStep`, `steptype` a `Literal` of
   the lowercase name) and to the `AnyStepSchema` union; `test_recipe_schema.py`'s
   `_ONE_OF_EACH` needs one valid example, and pins the model against the constants.
3. Give the `steptype` tag field a description (what the type does) and every field a
   description, required ones an example too - the Recipe Creator's hints are built from
   them, and `test_recipe_schema.py` fails until they are there. A steptype that replaces an
   old name gets a `RENAMED_STEP_TYPES` entry.
4. Document it in `docs/Usage_manuals/recipe_guide.html`.

## Known gaps

- The version check is warn-only until the compatibility policy (~v1.0).
- An `inputs` entry mapping accepts unknown keys: `_input_entry()` checks only `type` and the
  keys that type needs, so `{type: global, global_name: x, foo: 1}` loads and `foo` is ignored.
- `HEADER_SINGLE_VALUE` in `recipe_schema.py` is read by nothing; `HeaderSchema` enforces the
  rule itself.
