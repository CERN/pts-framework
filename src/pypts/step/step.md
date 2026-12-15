<!--
SPDX-FileCopyrightText: 2026 CERN <home.cern>

SPDX-License-Identifier: CC-BY-SA-4.0
-->

# The step layer — the type catalogue and the port status

The module context file for `src/pypts/step/`. `__init__.py` says how the layer *works*
(the lifecycle, the Runtime seams, the emission model); this file says **which step types
the old engine had, which of them exist here, and which are never coming** — with the
decision behind each, so the state of the port can be read off one table instead of
re-derived from the old engine's `steps.py` (removed with `old_code/` in 827ec19) every time.

The roadmap stays the authority on status and phase and wins where they overlap.
`docs/Usage_manuals/recipe_guide.html` §10 covers the current types; its §11 is the short status
table of the old ones.

---

## 1. The catalogue

Ten classes existed in the old engine's `steps.py` (removed in 827ec19). Seven are ported;
the other three are not wanted.

| # | Old class | YAML today | Status | Decision |
|---|---|---|---|---|
| 1 | `WaitStep` | `Wait` | ✅ **done** | — |
| 2 | `PythonModuleStep` | `PythonModule` | ✅ **done** | methods only; the attribute actions are dropped |
| 3 | `UserInteractionStep` | `UserInteraction` | ✅ **done** | the first type that blocks on a person |
| 4 | `UserWriteStep` | `UserWrite` | ✅ **done, one mode of two** | the `wrt` text dialog; the `ID` serial-port mode is dropped — §2.4 |
| 5 | `UserLoadingStep` | `UserLoading` | ✅ **done, redesigned** | pick a file or a folder; one request, one response — §2.5 |
| 6 | `UserRunMethodStep` | — | ❌ missing | **deprecated — to be dropped** |
| 7 | `SSHConnectStep` | — | ❌ missing | **not a step type — moves into the framework** |
| 8 | `SSHCloseStep` | — | ❌ missing | **not a step type — moves into the framework** |
| 9 | `SequenceStep` | `Sequence` | ✅ **done** | dropped 2026-09-01, **reversed 2026-09-16** — §2.8 |
| 10 | `IndexedStep` | indexed values (`{indexed: [...]}`) | ✅ **done, reshaped** | replaced by load-time expansion of inline lists — §2.9 |

Decisions recorded 2026-09-01; `UserWrite` landed 2026-09-02, `UserLoading` 2026-09-15,
`Sequence` (engine) 2026-09-17. Nothing left to port; three types will never appear in
`STEP_TYPES`.

---

## 2. What each one is, and what its port needs

### 2.1 `WaitStep` → `Wait` — done

`wait_step.py`. Sleeps. The one deliberate change from the old type: `wait_time` is a
**direct field on the step**, not an `inputs` entry — a fixed wait has no inputs to
resolve and no outputs to judge, so it carries neither mapping, and writing one is
refused when the recipe loads (`recipe_schema.WAIT_STEP_REFUSED_KEYS`, each key with
its reason). Returns `{}`, so the verdict is `DONE` — but a negative or non-numeric
`wait_time` raises in `_step()`, ending the step `ERROR`; the schema accepts any value,
so this is found at run time, not at load.

Known gap: the sleep is one `time.sleep()`, so it does not honour `runtime.should_stop()`.
The framework contract only promises a stop at the next *step* boundary, so this is a
courtesy, not a defect — but a 60 s wait delays an abort by up to 60 s.

### 2.2 `PythonModuleStep` → `PythonModule` — done

`python_module_step.py`. The workhorse: load a module, call into it, `inputs`
passed as keyword arguments.

- **Calling a method is the whole type.** `read_attribute` and `write_attribute` are
  **dropped** (decision 2026-09-01), not deferred: a recipe that needs an attribute writes
  a one-line getter or setter beside it and calls that, which keeps one way of reaching
  Python code instead of three.
- **`action_type` is gone** (2026-09-02). It selected between the three actions and two of
  them no longer exist, so the key selected nothing. It was kept for a while as a tolerated
  no-op so the unported example recipes would still load; that is not a reason to carry a
  key. A recipe that still writes it now gets a `RecipeError` naming it, like any unknown
  key.
- **Also dropped:** the old project-wide `rglob` search for the module file — a heuristic
  with a bare `except` at its heart. Here the recipe says where its code is: a path
  resolved against the recipe's own folder, or a dotted import name.
- **A module file is loaded once per process** (2026-09-15), as the old engine's
  `import_module` did. `load_python_module()` remembers each file in `_loaded_modules`,
  keyed by its resolved path, so module-level state - a handle a `connect()` step keeps
  for `measure()` - survives from one step to the next and from one run to the next. It
  used to run the file again for every step, which silently reset that state. Two recipes
  with an `example_tests.py` in different folders stay separate; a file that fails to load
  is not remembered, so fixing it takes effect on the next step. The cost: an edit to a test
  module takes effect only after the operator unloads the recipe or restarts pypts —
  `forget_loaded_modules()` empties `_loaded_modules`, and the Sequencer calls it on
  `ForgetRecipe`, never during a run. A dotted name goes through `importlib.import_module`,
  which `sys.modules` already caches; an unload leaves those alone, so an edit to one still
  needs a restart.
- **`find_module_file(module_ref, base_dir)`** (2026-10-12) answers "which `.py` would this
  run?" without running it, for the GUI's right-click *Open Python file* (through
  `recipe/step_source.py`). It shares `_module_file_beside()` with `load_python_module()`, so
  the two resolve a file beside the recipe identically; a dotted name goes through
  `importlib.util.find_spec` (which imports `pkg` to find `pkg.sub`, but never the module
  itself). None for no such module, or one without a `.py` source (a built-in, an extension);
  it never raises.
- **`module_method_problem(module_ref, method_name, base_dir)`** (2026-10-15) answers "is
  there anything visibly wrong with this pair?" without running the module, for the recipe
  parser's load-time check (`recipe/recipe.md`, pipeline step 9). A file beside the recipe is
  resolved with `_module_file_beside()` and AST-scanned for a top-level binding of
  `method_name` — a `def`/`async def`, a class, an import or an assignment, inside top-level
  `if`/`try`/`with` branches too; a `from x import *` mutes the check. Returns one problem
  sentence (file not found, file does not parse, name not bound) or None. A dotted name is
  never checked — `find_spec` would import the parent package. Advisory by design: the parser
  warns, never refuses.

### 2.3 `UserInteractionStep` → `UserInteraction` — done

`user_interaction_step.py`. Prompt the operator with a message, an optional image and a
list of buttons; the chosen key comes back as the step's output. Demo:
`resources/recipes/userinteractionstep_recipes/userinteractionstep_demo.yml` (GUI mode — the CLI declines every
question).

**The question sits directly on the step**, the way a Wait's `wait_time` does and not the
way a PythonModule's `inputs` entries do. Only the *answer* goes through a mapping:

```yaml
- steptype: UserInteraction
  step_name: Check the LED
  message: Is the red LED lit?
  options: ['Yes', 'No']     # quoted: bare Yes/No are YAML booleans (guide §12.1)
  image_path: led.png        # optional, any step may have one (§3.8)
  outputs:
    output: {type: equals, value: 'Yes'}
```

The step returns the chosen string, which `Step.run()` wraps as `{"output": choice}` — so
`equals` judges it, `global` stores it, and no output type was added for it.

**The `ask` seam.** The step layer reached CORE through `Runtime.emit` alone, which is
one-way. `Runtime` now carries a third seam, `ask`, which the Sequencer fills with
`ask_operator()` — the one place that knows the ordering:

```python
def ask_operator(self, request):            # sequencer.py
    self.pending.start(request.request_id)  # register BEFORE sending
    self.core.send(request)
    return self.pending.wait(request.request_id, should_abort=lambda: self.stop_requested)
```

A step just calls `runtime.ask(request)` and cannot get it wrong. The rule that stays
load-bearing: **`ask` may only be called from the sequence thread.** The answer is
delivered by `deliver_response()` on the *event loop* thread, so a caller on the event
loop would block the very loop that has to wake it. `UserWriteStep` and `UserLoadingStep`
use the same seam.

**Waiting is a poll, not one long sleep.** `PendingRequests.wait()` surfaces every
`POLL_INTERVAL_S` (100 ms) to look at `should_abort`. Without it, pressing Stop with a
question on screen would hang for the whole 300 s timeout: `should_stop` is only read
*between* steps, and the GUI's own escape hatch — cancelling open prompts on
`RunFinished` — cannot fire until the blocked step returns. The loop lives inside
`wait()` because the slot is registered once and cancelled once; a caller looping on short
waits of its own would cancel its own request on the first empty turn.

**Not answering is an ERROR.** One rule, no special cases: the timeout ran out, the
operator pressed Cancel, or the run was stopped. `ask_or_raise()` raises
`runtime.PromptUnanswered` (it belongs to the `ask` seam, not to one type); its text says
whether the run was stopped, and otherwise names Cancel and timeout together - `ask` returns
None for both and cannot tell them apart. The verdict does not change. `Step.run_steps` carries on to
the next step (§3.1), so one unanswered question does not throw the rest of the sequence
away.

**The step refuses `options: []` at load time**, rather than letting it fail quietly: with
no buttons the operator cannot answer, so the step could only ever time out. Options that
are not text are turned into text by the constructor (`options: [1, 2]` works), so the
answer compares with what the recipe wrote.

**A missing `image_path` is not refused** (changed 2026-10-12). The picture rule is every
step's now (§3.8): the recipe parser warns at load, the request carries the path anyway —
made **absolute** with `resolve_image_path()`, because the HMI is another process and
resolves nothing — and the GUI shows "No image available" in its place. The question is
asked as usual.

**The Cancel button is the GUI's, not the recipe's.** Every prompt grows one beyond the
recipe's own options (`interaction_panel.CANCEL_LABEL`), so an operator is never stuck in
front of a question they cannot answer. It emits `cancelled`, not `response_given`, so a
recipe that happens to offer its own "Cancel" option stays distinct from it; the signal
lands on `CenterContent.cancel_pending()`, which is the same decline path `RunFinished`
and a superseding prompt already used.

Not carried over from the old type: `trigger_response` / `module` / `action_type` /
`method_name` (that was `UserRunMethodStep` behaviour — §2.6), and the `cancel_key`
global convention.

### 2.4 `UserWriteStep` → `UserWrite` — done

`user_write_step.py`. Ask the operator to type a line of text; what they typed is the
step's output. The free-text half of the pair whose other half is `UserInteraction`,
and it shares that type's shape exactly — `message` and `image_path` directly on the
step, only the answer through a mapping. Demo:
`resources/recipes/userwritestep_recipes/userwritestep_demo.yml` (GUI mode — the CLI
declines every question).

```yaml
- steptype: UserWrite
  step_name: get_serial_number
  message: Scan or type the serial number of the unit under test.
  image_path: label_location.png     # optional, any step may have one (§3.8)
  outputs:
    output: {type: global, global_name: serial_number}
```

**What the prompting types share lives in `operator_prompt.py`**, as two plain
functions rather than a base class, so §4's rule still holds — a step type subclasses
`Step`, overrides `_step()` and nothing else. `resolve_image_path(image_path, base_dir)` is
the absolute-path rule of §3.8 (it never raises; the recipe parser uses it too);
`ask_or_raise()` is §2.3's "not answering is an ERROR" rule. All three types
(`UserInteraction`, `UserWrite`, `UserLoading`) call both, so none can drift.

**There is no `allow_empty` field.** The GUI keeps OK disabled while the field is empty
(`interaction_panel.set_text_prompt`), so the only answers that exist are some text and
Cancel. One less key in every recipe that wants the obvious behaviour.

**The old type's two modes, and what became of them:**

- **`wrt`** — the text dialog. This is the port. The old engine's defect (the typed
  text immediately overwritten by the literal string `"wrt"` when `process_outputs`
  ran — the historical defect F14) cannot recur: there is no button whose label competes
  with the answer, because there are no buttons.
- **`ID`** — the serial-port dialog (port, baudrate, `*IDN?`). **Dropped**
  (decision 2026-09-02). It is instrument identification over RS-232, not a person
  typing, and it belongs where the rest of the instrument access is going: a
  `PythonModule` step calling a driver that returns the IDN string, which the recipe
  stores in a global exactly as it stores the serial number. The old type also
  required the globals `cancel_key`, `wrt_key` and `ID_key` to name its own buttons —
  a convention that goes with it.

**The framework asks for nothing in particular.** `SerialNumberRequest` /
`SerialNumberResponse` and the GUI's serial page are **deleted** (2026-09-02). They
meant the engine itself believed every unit under test has a serial number and went
and fetched it. Asking is the recipe's job; the framework supplies the prompt and the
global scope. What is left of the coupling is one recipe-header field —
`report_metadata`, defaulting to `("serial_number",)` — which names the globals the
Report stamps on every row of the CSV, shows in the HTML report's header and puts in the
GUI's top bar; the first one's value names the report files (`report/report.md`). The convention itself lives in
`docs/Usage_manuals/recipe_guide.html` §3: a step named `get_serial_number` writing the
`serial_number` global.

### 2.5 `UserLoadingStep` → `UserLoading` — done, redesigned

`user_loading_step.py`. Ask the operator to pick a file or a folder; the chosen path is
the step's output. The third prompting type, shaped exactly like `UserWrite` — the
question on the step, only the answer through a mapping, `resolve_image_path()` and
`ask_or_raise()` from `operator_prompt.py`. Landed 2026-09-15 (engine side). The GUI's
chooser exists (`GUI.ask_user_path()` → the interaction panel's path prompt); only
`HmiClient`'s *default* `ask_user_path()` still declines, so the CLI — or a frontend that
does not override it — ends the step ERROR.

```yaml
- steptype: UserLoading
  step_name: pick_calibration_file
  message: Select the calibration file for this unit.
  select: file          # optional: file (default) or folder
  image_path: cal.png   # optional, any step may have one (§3.8)
  outputs:
    output: {type: global, global_name: calibration_file}
```

**The design problem, and how it was solved.** The old dialog pushed a *second* value
onto the same response queue — the button first, the chosen path after it — which the new
message layer cannot model: a request has exactly one response, joined by `request_id`.
The answer is that the path *is* the response. The step sends one
`UserPathRequest(request_id, message, select, image_path)` and gets one
`UserPathResponse(request_id, path)` back; `path` is None when the operator declined.
No button value exists to compete with it, as with `UserWrite` (§2.4).

**`select` is `file` or `folder`** (`SELECT_FILE`, `SELECT_FOLDER`, `SELECT_VALUES` in
`user_loading_step.py`), default `file`, lowercased like a steptype or an
outputs `type` — `select: Folder` works, and the message always carries the lowercase
word. Anything else is a `ValueError` from the constructor, which the parser turns into a
`RecipeError` naming the sequence and the step, so a typo is refused at load time.
Deliberately **no** file filter, start folder or "must exist" option.

**The answer is checked again on the engine side** (`UserLoadingStep.check_answer()`). The frontend is expected to offer OK
only for an existing path of the right kind, but the step does not trust that: an empty
answer, a path that does not exist, a folder where a file was asked for or a file where a
folder was asked for is an ERROR whose text names the path. What the step returns — and
what an `outputs` `global` stores — is the **absolute, resolved path as a string**. A
relative answer would be resolved against the Core process's working directory; no
frontend is expected to send one.

**Not answering is an ERROR**, the one rule of §2.3: cancelled, timed out and stopped all
end the step ERROR through `ask_or_raise()`.

**Not carried over:** the old `file_save_location` key (the path goes through the ordinary
`outputs` mapping instead) and its F15 defect, `type: local` still writing a global — moot
anyway, since there is one scope (§3.5).

### 2.6 `UserRunMethodStep` — deprecated, to be dropped

Prompt the operator, then call a method on a module when a chosen button matched
`trigger_response`. **Dropped: a `UserInteractionStep` followed by a `PythonModuleStep`
says the same thing in a recipe, in two lines instead of one type.**

Consequence: the `method` **input type** (identical to `direct`, used only to carry
`method_name` here) is dropped with it and stays out of `process_inputs()`.

### 2.7 `SSHConnectStep` / `SSHCloseStep` — not step types; move into the framework

Open a paramiko session and close it. Both read **globals only** — `host`, `user`,
`password`, `private_key`, `port` — never the step's own arguments — and `SSHConnectStep` published
the live client as the global `ssh_client` for later steps to take as an input.

**Decision: SSH belongs to the framework, not to the recipe.** A connection is
infrastructure the framework owns and manages; making the operator write a connect step
and remember a matching close step in `teardown_steps` is the old design's workaround for
not having anywhere else to put it. So: no `SSHConnect` / `SSHClose` entries in
`STEP_TYPES`.

**Landed 2026-10-08 (roadmap §1.54).** SSH is the hardware layer's `SshDriver`
(`pyhal.drivers.ssh`), reached from test code with `pyhal.get_device("<name>")`.
Credentials live in the device's bare `[<name>]` section of `bench.ini`, shown as written in the
connect/recover trace. The device lives in the HAL server (`core/core.md` → *The HAL link*);
the run's `pyhal.run_scope()` (`sequencer/sequencer.md`) closes it after the teardown steps on
every outcome, abort included — what the old `teardown_steps` rule stood in for. The live
client stays in the driver's own process. **What crosses is plain data only** (the HAL
protocol's value domain): `None`, `bool`, `int`, `float`, `str`, `bytes`, `list` and `dict`
with `str` keys; a tuple a driver returns reaches test code as a list, and a numpy value is
refused with a `DriverError`. Details: `src/pyhal/src/pyhal/pyhal.md` → *The protocol*.

### 2.8 `SequenceStep` → `Sequence` — reversed 2026-09-16, done

Call another sequence of the same recipe as a group. **Dropped on 2026-09-01, brought back
on 2026-09-16**: a recipe needs one executable sequence (`main_sequence`) and a way to group
tests below it, in other sequence documents, run as nested groups inside main — to any depth.
This section is the design record and says how the engine does it. `sequence_step.py`.

```yaml
- steptype: Sequence
  sequence_name: PowerCycle     # required, matched case-insensitively
  description: optional         # else the called sequence's own description
  skip: false                   # optional
  continue_on_error: true       # optional
  inputs: {slot: 2}             # the called sequence's parameters, if it declares any
```

**The call.** Named after the sequence it calls, so a Sequence step **refuses** `step_name` in
a recipe (`recipe_schema.UNNAMED_STEP_TYPES` exempts it from the common requirement); it also
refuses `outputs` (its verdict is its steps') and `id` (every call gets ids of its own).
`sequence_step.REFUSED_KEYS` holds those sentences; `recipe_schema.SequenceStepSchema` refuses
the keys with them. `inputs` is accepted: the call's resolved values become the called
sequence's **parameters** for as long as it runs (§3.5), read inside it with
`{type: local, local_name: <name>}`. The constructor takes an optional `step_name`, which an
indexed call's expansion sets (`AIO_Tests [slot=2]`); a call without one is named after the
sequence.
`is_sequence_step(step_data)` (the steptype against `SEQUENCE_STEPTYPE`, case-insensitive) is
how the parser and `recipe/step_source.py` recognise a call mapping. Indexed values (§2.9)
*inside* a called sequence are expanded as anywhere else.

**Parameters (2026-12-15).** A sequence document may declare `parameters: [slot, mode]` —
names only, no defaults (`recipe_schema.SequenceSchema`: each a non-empty name, none twice).
A Sequence step calling it supplies every one of them in its `inputs`, each a literal, a
`global`, a `local` (a parameter of the *calling* sequence) or `{indexed: [...]}`:

```yaml
- steptype: Sequence
  sequence_name: Parity
  inputs:
    number: {indexed: [2, 4, 6]}
---
sequence_name: Parity
parameters: [number]
steps:
  - steptype: PythonModule
    step_name: Is it even
    module: ../common/example_tests.py
    method_name: is_even
    inputs:
      number: {type: local, local_name: number}
    outputs:
      even: {type: passfail}
```

Refused at load (`RecipeError`, with the sequence and the position):
a declared parameter the call does not supply, and a supplied name the called sequence does
not declare (`recipe_parser._called_sequence()`); a `local` input naming a parameter its own
sequence does not declare — a typo otherwise found only at run time
(`recipe_parser._check_locals()`). At run time `SequenceStep._step()` wraps the called
sequence in `Runtime.with_parameters()` with the call's resolved inputs, and a `local` input
reads the innermost values through `Runtime.get_parameter()`. Parameters are read-only (§3.5).
A sequence with parameters started on its own (no call supplied them) still runs; a step
reading a parameter then ends in ERROR, with the reason `get_parameter()` gives. A call whose
own `inputs` cannot be resolved (such a `local`, or a `global` no step set) is ERROR with that
reason, `skip: true` or not; `SequenceStep.process_inputs()` first settles every row inside it
SKIP through `_skip_contents()` — nothing runs, teardown included, as for a group the run never
reaches. `child_results` is reset at the start of every run of a call.

**Indexed calls.** `{indexed: [...]}` on a call's `inputs` makes one call per value, each a
group row named after its values — `Parity [number=2]`, `Parity [number=4]`, … — built by
the same expansion as any indexed step (§2.9), base name the `sequence_name`.

**Built at load, a fresh copy per call.** `recipe_parser._build_steps()` gives every Sequence
step its own `Sequence`, built from the called document exactly as any sequence is — new
`Step` objects, new UUIDs. A sequence may be called any number of times, from `steps` or
`teardown_steps`, and no two calls share a row. Refused with the sequence, the position and
the chain: a `sequence_name` no document has; the main sequence; and recursion — a sequence
reaching itself directly or indirectly (`Main -> PowerCycle -> Settle -> PowerCycle`). Calling
one sequence many times one after another is not recursion. There is no `repeat` key.

**At run time it is an ordinary step.** `SequenceStep` sets `contains_steps = True` and
replaces three things (§4) and wraps `process_inputs()` (above): `_step()` runs its copy through `run_sequence()`, `_verdict()`
returns the worst of everything it ran (`StepResult.evaluate_multiple_step_results()`: the
highest `ResultType`, SKIP for an empty list) — teardown included, the rule a sequence already
aggregates by — and names each failing step inside for the FAIL reason, and
`_skip_contents()` settles its rows when the run never reaches it. `run()` copies
`child_results` to `StepResult.subresults`, which is its one writer. So a call has a real row:
`StepStarted` before its steps' events, `StepFinished` after them.

- **`skip: true`** records the group's steps SKIP and **still runs its teardown**.
- **A group the run never reaches** (a Stop or a halt came first): every row inside it,
  teardown rows included, is SKIP with the run's reason, and nothing runs — nothing was set up.
- **A halt anywhere ends the run** (§3.1): teardowns run innermost first, and the run ends with
  its real ERROR or FAIL, never STOP. `continue_on_error: false` on the call halts on the
  group's verdict.
- **Stop** is checked before every step at every depth; all teardowns run.
- **Pause** holds before any step at any depth, never before a group row (§3.7).
- **Teardown** is inherited: a sequence called from a teardown list runs to the end.
- **Totals count real steps** — `real_step_results()` replaces a group by its contents — in
  the `Sequence '…' finished` line, the run summary and `RunFinished.outcomes`.
- **Log lines** keep their wording and are indented two spaces per level (`runtime.depth`).

**The `Runtime` nesting state** (plain attributes, not seams): `group_path` and `depth`, set
by `entering()`, which `run_sequence()` wraps itself in — the run's first sequence is depth 0
and starts the path; `in_teardown`; and `halt_reason`. `StepExecuted.group_path` carries the
path (`Main/PowerCycle`) for the Report.

**Every sequence is startable.** Every sequence document is built, each as the root of its own
tree, so any sequence can be started, not only main (decided 2026-12-15). Done since: the step table indents group rows and the verificator checks
`Sequence` steps. Still open (roadmap): the report's `group_path` column, and the Creator's
add-step form, which offers `Sequence` but writes a `step_name` the parser refuses
(`rc_model._default_step`) and offers neither `parameters`, a call's `inputs` nor indexed
values.

### 2.9 `IndexedStep` → indexed values — done, in a different shape

The requirement was kept, the mechanism replaced: **run the same step N times with
different parameters**, and parameterize the *expected result* with them.

`indexed_step.py`. There is no indexed steptype: on any step, an `inputs` value, an
`equals` output's expected value and a `range` bound may be written as a list to run
through. The parser expands such a step **at load** into one ordinary step mapping per
position, and everything downstream deals with plain steps:

```yaml
- steptype: PythonModule
  step_name: Add numbers
  module: example_tests.py
  method_name: add
  inputs:
    a: {indexed: [2, 2, 4]}
    b: {indexed: [4, 6, 6]}
  outputs:
    sum: {type: equals, indexed: [6, 8, 10]}    # `indexed` in place of `value`
    # a range bound may be indexed too, either or both (on a function that returns v):
    #   v: {type: range, min: {indexed: [1, 2, 3]}, max: 5}
```

- **One length, no combinations, no truncation.** Run i takes the i-th value of every list
  on the step, so every list on one step has the same length and none is empty — refused at
  load otherwise. The old engine's `indexed: true` lists iterated to the length of the
  shortest list, silently dropping the rest; that cannot happen.
- **Plain literals.** An indexed input or range bound holds values, not mappings
  (`_indexed_entry()`; an `equals` output's `indexed` list does not check its items), and a
  `global` or a `local` cannot be indexed: the list must be known when the recipe loads.
- **Per-position expectations** replace the `expect` entries of the first reshaping
  (below): `{type: equals, indexed: [...]}` and an indexed `range` bound judge each row
  against its own value. A check that is the same on every row stays an ordinary output.
- Generated steps are named after their indexed **inputs** — `Add numbers [a=2, b=4]` — so a
  failed row explains itself without opening the recipe. A step that indexes only its
  outputs falls back to the position, `Add numbers 1/3`. The base name is the `step_name`;
  for a Sequence call (§2.8), its `sequence_name`.
- Each generated step gets **its own UUID**, so the step table pre-fills with N rows, the
  CSV gets N rows, and **no new message type was needed** — nothing in the message layer,
  the Sequencer or either frontend knows an indexed step exists. An indexed step therefore
  **may not carry `id`** (refused at load).
- Every other field — `description`, `image_path`, `graph`, `skip`, `continue_on_error` — is
  copied to every generated step (`indexed_step._build_one()` copies the whole mapping and
  replaces only the indexed values).

**The cost, and it is the real one:** N is fixed when the recipe loads. "Run once per
device the previous step found" is not expressible and would need a runtime construct.
Also gone with the old wrapper: the group-level aggregate verdict (`max()` over
iterations) — each generated step now stands on its own, and the sequence verdict
aggregates them like any other steps. F25 (the wrapper's `outputs` discarded) cannot
recur, because there is no wrapper.

Where the rules live: `recipe/recipe_schema.py` — `_input_entry()` accepts
`{indexed: [...]}` among the inputs and `_indexed_entry()` checks its shape (a non-empty list
of non-mapping values, nothing beside it); `EqualsOutput` takes `indexed` in place of
`value`; `RangeBound` lets either bound be indexed; `_check_indexed_step()` (run by every
step schema that takes `inputs`, `SequenceStepSchema` included) refuses unequal lengths and an
`id`. The expansion: `indexed_step.expand_indexed_step()`, called by
`recipe_parser._expand_indexed_steps()` first thing inside `recipe_parser._build_steps()`, so
steps inside called sequences expand too. `run_count()` keeps the length guard of its own
(`ValueError`) for a caller that skipped validation.

The first reshaping (an `Indexed` step type with a `template` and row-wise parameter sets)
was removed on 2026-12-15 in favour of these inline lists; `RENAMED_STEP_TYPES` answers
`indexed` and `indexedstep` with the new spelling.

---

## 3. Cross-cutting machinery

### 3.1 `continue_on_error` — done

**Written on a step, and nowhere else. Default `True`. A recipe need not mention it.**

```yaml
- steptype: PythonModule
  step_name: Power up the DUT
  module: bench.py
  method_name: power_on
  continue_on_error: false     # if this errors or fails, the run ends here
```

Two halves, landed in two changes:

**The default** (2026-09-01, with the `UserInteraction` port that needed it):
`Step.run_steps()` does not end the sequence on `ResultType.ERROR`. A failing step is
recorded and the sequence carries on, and the run still ends ERROR through the ordinary
aggregate rather than by abandoning what was left. One bad step does not decide for the
other nineteen — which is exactly what an unanswered prompt in the middle of a long recipe
must not do.

**The flag** (2026-09-01). `continue_on_error: false` on a step means: when *that* step
comes back `ERROR` **or** `FAIL`, the run ends there. Four things about it are decisions,
not details:

- **A `FAIL` halts too, not only an `ERROR`.** This is the answer to the old open question
  **F7** — *"should a FAIL stop a sequence? Today only ERROR does"* — which the old engine
  left open and undocumented. The default is unchanged by it: a failing measurement still never halts
  anything on its own, because a failing DUT should still be fully characterised. The flag
  is the only thing that makes a FAIL matter to control flow.
- **The operator's step lines are written here**, in `run_steps()` and `log_step_outcome()`,
  because this is the only place that knows a step's position in its list, its verdict and
  how long it took: `Step 4/12 'read_voltage' PASS (1.1 s).` The `phase` argument is only the
  word those lines start with, so a teardown step reads `Teardown step 1/2 'power_off'`
  rather than as a second step 1; it changes nothing about how a step is run. A `FAIL` logs
  at INFO - a failing DUT is a test result, not a software fault - and only a step that could
  not run at all writes an `ERROR`. `logger/logging_rules.md` is the authority on all of this.
- **A `FAIL` says why.** `process_outputs()` takes an optional `failures` list and appends one
  sentence per check that did not pass (`voltage = 4.2, expected between 4.9 and 5.1`);
  `build_fail_reason()` joins those with the step's inputs and outputs, and `set_result()`
  stores the sentence on `error_info` - the same field `set_skip()` uses, so it reaches the
  step table's tooltip, the CLI and the report's CSV as well as the log. The list is only used
  when the verdict is `FAIL`.

  **Two budgets bound that sentence**, because all four of the places it lands are one line,
  one cell or one tooltip. `MAX_VALUE_CHARS` (80) bounds a single value - a step is free to
  return 40 kB and none of those four readers is improved by it - and `MAX_LISTED_ITEMS` (8)
  bounds the *count*, separately for the failing checks, the inputs and the outputs, each
  group ending `and 192 more` when it was cut. A string is shortened before it is quoted, so
  a value that was cut still ends in its closing quote: `'xxx...'` is a cut string, `4.2...`
  is a cut number, and the reader can tell them apart.
- **Judging failures are this step's `ERROR`, not an escape from `run()`.** The judging block
  - shaping what `_step()` returned, `process_outputs()`, `build_fail_reason()` - sits inside
  a `try` of its own, catching `KeyError`, `ValueError` and `TypeError`. It has to: those are
  raised by a *recipe* mistake, not a framework one - an output the step never returns, a
  `range` over `'n/a'`, an output type nobody defined - and an exception leaving `run()`
  unwinds `run_steps()` and `run_sequence()` all the way to `Sequencer.execute_sequence`.
  `SequenceFinished` would never fire, `RunFinished` would carry no outcomes at all, and
  every later step would be abandoned without even the `SKIP` row the rule below promises it.
  A declared output the step did not return names itself rather than surfacing as
  `KeyError: 'voltage'` - for the output types that read a value (`READS_A_VALUE`:
  `passfail`, `equals`, `range`, `global`); a `pass` output may be declared without the step
  returning it. The `StepResult` keeps the outputs the step *had* produced -
  judging can fail after the measurement was taken, and that measurement is what explains it.
- **A failing `assert` in test code is this step's `FAIL`, not an `ERROR`** (2026-10-16).
  An assert is the author's own pass/fail check, so `AssertionError` gets an `except` of
  its own in `run()`, before the `Exception` net: the verdict is `FAIL` and the assert's
  message - or `an assert in the test function failed` when it has none - goes through
  `build_fail_reason()` like any failing check, inputs included. No traceback, no
  `error_summary`: a bad DUT must not read as a software fault. The rule is written for
  the recipe author in `docs/Usage_manuals/recipe_guide.html` §6.2 ("Writing the test function").
- **`sys.exit()` in test code is this step's `ERROR`.** The body's `except` catches
  `SystemExit` as well as `Exception` - and nothing wider - whatever the exit code, even 0:
  the step never returned, so there is nothing to judge. Let through, it would unwind the
  whole run past every `except Exception`, and the thread's end would swallow it silently.
  The run then halts or carries on as for any other `ERROR`, teardown included.
- **The operator's ERROR line comes from the exception, not from the traceback text.**
  `set_error()` stores both: the whole traceback on `error_info`, which is what the CSV and
  the tooltip read and what the DEBUG line prints, and one line on `error_summary`, built
  with `traceback.format_exception_only()`. Reading the last *line* of a formatted traceback
  instead loses the exception type whenever the message itself spans lines, which a driver's
  often does; a message that does span lines is joined with `; ` so the log line stays one
  line.
- **Per step and nowhere else.** No header field, no `globals.continue_on_error`. Those two
  were F1 (the header form was inert, and four of five example recipes used it) and F8 (the
  global form overrode everything and otherwise leaked forward from whichever step last
  wrote it). One place to write it, one place to read it.
- **Every step that never ran is recorded `SKIP`**, with a reason on its `error_info` —
  `"Not run: the sequence stopped at step 'X'."`. `run_steps()` runs the remainder through
  `Step.run(runtime, skip_reason=…)`, which takes the same branch `skip: true` takes: the
  body is not entered, but the full `StepStarted`/`StepFinished`/`StepExecuted` trio is
  emitted. So the step table settles every pre-filled row and the CSV has a row per step,
  however the run ended. `SKIP` is the lowest `ResultType`, so this cannot change what the
  sequence aggregates to. **The operator's Stop does the same**, for the same reason, with
  its own reason text — before this, both simply dropped the remaining steps and left their
  rows pending forever.
- **Engineering mode leaves steps out by id.** `Runtime.excluded_step_ids` (a frozenset of
  step UUIDs, empty unless the GUI's engineering mode started the pass) is checked first for
  every step in `run_steps()`: a step in it is **passed over without a trace** - no events, no
  result, no operator line (one DEBUG line) - so its row keeps whatever an earlier pass of the
  engineering run gave it (`sequencer/sequencer.md` → *Runs and passes*). It is never held
  before, and it does not end the list: the next step runs. It applies in teardown lists too
  (`run_to_end` does not exempt it) — the engineer may leave out any row — and in a list a
  stop or a halt is skipping: only the steps that were to run come back `SKIP`. A left-out
  Sequence step records nothing of itself or inside it; a Sequence step that is *not* left out
  is entered, and only the steps inside it that are not listed run — which is how picking one
  step inside a called sequence runs that step alone, its group row aggregating only that.
- **`run_teardown(runtime, sequence)`** — an engineering run's end: only the teardown steps of
  the run's first sequence, every one of them whatever the passes left out, inside
  `entering(sequence.name)` with `in_teardown` set and `run_to_end=True` (no hold, no stop, no
  halt), between `SequenceStarted` and `SequenceFinished`; INFO `Sequence '<name>' teardown
  started: N steps.` and `Sequence '<name>' teardown finished: RESULT - counts, T s.`. Returns
  `(verdict, results)` like `run_sequence()`.
- **A halt ends the whole run, at any depth.** Halting sets `runtime.halt_reason`, which every
  step list of the run checks beside the stop flag — so a halt inside a called sequence skips
  the rest of that sequence *and* of every sequence around it (§2.8). The halt is logged at
  WARNING. Teardown lists never look at it.
- **Ignored in teardown.** `run_sequence()` passes `run_to_end=True`, which disables both
  early exits: cleanup runs after an abort *and* after a halt, and one failing cleanup step
  does not skip the rest of the cleanup. That parameter replaced `honour_stop` — one name
  for one concept, rather than two booleans always set together.

**A halt is not a Stop.** It deliberately never touches the Sequencer's `stop_requested`,
so `Sequencer.run_pass()`'s `if self.stop_requested: result = ResultType.STOP` does not fire
and `RunFinished` carries the real aggregate — `ERROR` or `FAIL`. Borrowing that flag would
leave the operator unable to tell "I pressed Stop" from "a critical step failed".
`test_a_step_that_halts_the_run_reports_error_not_stop` pins it.

On an indexed step (§2.9) the flag is copied to every generated row, exactly as `skip` is
(`indexed_step._build_one()`).

**Counting verdicts.** `VERDICT_WORDS` maps each `ResultType` to the word a summary counts it
under, in reading order; `count_verdicts()` counts a list of results (a result never set
counts as ERROR) and `describe_counts()` writes them as `10 passed, 1 failed`, leaving out
the zeros (`no steps` for none). The sequence lines here and the Sequencer's pass line and run
summary all use the pair.

### 3.2 `critical` — dropped

`Step.__init__` took `critical` and kept it; nothing ever read it. It is **gone**
(2026-09-01), removed in the change that implemented `continue_on_error`.

It only made sense in the old engine's shape. There `continue_on_error` lived on the
*runtime* — effectively run-wide — and `critical` was the per-step override of it:

| old `continue_on_error` (run-wide) | old `critical` (per step) | on ERROR |
|---|---|---|
| false | false | stop |
| false | true | stop |
| true | false | continue |
| true | true | **stop** |

Two knobs because one was global and one was local. With `continue_on_error` itself per
step there is no global setting left for `critical` to override, so `critical: true` and
`continue_on_error: false` became one statement spelled two ways.

A recipe that still writes `critical:` is refused at validation by the models
(`Extra inputs are not permitted`, naming the sequence and the step). Loud, and the fix is
a rename.

### 3.3 Dropped with their types

- **`method` input type** — went with `UserRunMethodStep` (§2.6).
- **`indexed: true`** — the old per-input flag is gone; an indexed value,
  `{indexed: [...]}`, replaced it (§2.9).
- **`__result` and the `passthrough` output type** — the structural types' aggregate
  output, propagated as the step's own verdict. Gone: an indexed step no longer aggregates
  anything, and the returned `Sequence` step takes its verdict from `_verdict()`, not
  from an output. `pass` took its place in the vocabulary — same idea of an output that is
  not a measurement, without the propagation (§3.4).

### 3.4 `inputs` and `outputs` — done

The two mappings a step may carry — except `Wait` (§2.1), which refuses them with a reason
each. A Sequence call (§2.8) takes `inputs` only: the called sequence's parameters. They were `input_mapping` and
`output_mapping`; the names are now **`inputs` and `outputs`** (2026-09-02), because the
`_mapping` suffix named the implementation and the shorter word names the thing.

**A bare value under `inputs` is the value.** That is the whole of the second change:

```yaml
inputs:
  a: 2                                  # a literal - the common case
  b: {type: global, global_name: port}  # a run variable
  c: {type: local, local_name: slot}    # a parameter of the sequence (§3.5)
  d: {indexed: [1, 2, 3]}               # one run per value (§2.9)
outputs:
  sum: {type: equals, value: 5}
```

**There is no `direct` type and no `value` key on an input** (dropped 2026-09-02, with
the rest of the second spellings): `{value: 2}` and `{type: direct, value: 2}` said what
`a: 2` says, and one way is enough. So an input entry is a literal or a mapping, and a
mapping can only be `global`, `local` (a parameter of the sequence, §3.5) or `{indexed: [...]}`
(§2.9, the one mapping without a `type`) — which is why a configuration mapping must name its
type: there is no default left to fall back to. `value` is still an `equals` entry's key on the **outputs** side
(or `indexed` in its place, §2.9); that is a different thing and it stays.

The `outputs` vocabulary is `passfail`, `equals`, `range` (they judge), `pass` (record
this value, it is not a measurement) and `global` (store it). The verdict is `PASS` when
every judging entry passed, `FAIL` when any did not, and `DONE` when the step has no
judging entry; `pass` and `global` never touch it.

`passfail` judges a bool only — Python's or `numpy.bool_` (what a numpy comparison
returns). Any other value raises `ValueError` in `process_outputs()`, so the step is
`ERROR`: `bool("FAIL")` is `True`, and truthiness used to judge that PASS. The schema
refuses `passfail` on `UserInteraction` and `UserWrite` (`_refuse_passfail()` in
`recipe_schema.py`), whose output is always text; `UserLoading` is left to the run-time
check.

Two consequences worth knowing:

- **An indexed step generates the short form.** `_build_one()` writes `inputs: {a: 1}`
  rather than a configuration mapping, so a generated step's YAML fragment in the hover
  panel reads exactly like a hand-written one.
- **A mapping is always a configuration**, so an argument whose value is genuinely a dict
  cannot be written directly. Both the validator and `process_inputs()` say so in as many
  words. It is the one thing the short spelling costs, and it is stated rather than
  discovered.

**Checked when the recipe loads** (§3.5's removal is why): every `inputs`/`outputs`
entry names a `type` the engine knows, and carries the keys that type needs. A typo is a
`RecipeError` naming the step and the entry, instead of a run that dies at step nine. The vocabulary is `recipe_schema.INPUT_TYPES` /
`recipe_schema.OUTPUT_TYPES`.

**What is still not checked when a recipe loads:** that the argument names match the
function's signature, and that a `global_name` a step reads was ever written. Both fail as
a `StepResult(ERROR)` on the bench, with tests in `test_step.py` pinning that; moving them
to load time is a roadmap TODO. (A wrong `method_name` is a load-time WARNING —
`check_python_modules()`, §2.2 — and a run-time ERROR.)

### 3.5 One writable scope, read-only parameters — done

**`globals` is the only writable scope, and it lasts the whole run.** The per-sequence
`locals` frame was dropped (2026-09-02) along with the `local` output type, the `locals:`
sequence key, and `Runtime`'s `local_stack` / `push_locals` / `pop_locals` / `get_local` /
`set_local`.

**Parameters are the read-only exception (2026-12-15).** A sequence declares `parameters:`
(names, no defaults); the Sequence call that runs it supplies them through `inputs` (§2.8).
`Sequence` `inputs` are resolved in the caller, then pushed as a dict on
`Runtime.parameter_stack` by `with_parameters()` for exactly as long as the called sequence
runs. A step reads the innermost value with `{type: local, local_name: <name>}` (an `inputs`
entry; `Runtime.get_parameter()`). Nothing writes it: there is no `local` output type. A
sequence with parameters started on its own still runs; a step reading a parameter with no
value ends in ERROR.

The reason it went: a local was **global in reach and merely shorter-lived**. Every step
in the running sequence could read and write it exactly as it could a global; all the
scope bought was that the value vanished when the sequence ended. That is a distinction a
recipe author had to think about on every stored value, for no protection — two names for
one idea. A called sequence (§2.8) shares the same globals; it does not bring a frame back.
Its parameters are not a frame either: they cannot be written.

What a step can write is deliberately two things and not three: **`globals` for anything
that outlives a step**, and a step's own **`inputs`/`outputs`** for everything else; a
sequence's parameters are read, never written. A step
that wants a value from an earlier one names a global; a step that only needs a value for
itself takes it as an input.

The cost, stated plainly: a global written by one sequence is visible to the next, and
nothing clears it between sequences of the same run. Nothing in the old `locals` gave
real isolation either — F16 was exactly a re-run seeing the previous run's writes — but
if isolation is ever wanted it has to be designed, not inherited.

### 3.6 What a frontend sees of a step's values — done (M-3)

`StepResult.to_outcome()` puts the step's values on `StepOutcome` **as text**, on every
verdict, each field a tuple of `(name, text)` pairs (a message may not carry a dict):
`inputs` and `outputs` (each value through `render_value()`, 80 characters at most, strings
quoted) and `expectations` - each declared output's check, from
`describe_expectation()`: `range 11 .. 13`, `equals 5`, `must pass`,
`stored as global serial_number`, `not judged`. Text, because a step may return anything and
only text is sure to cross the HMI boundary. No count cap here: `MAX_LISTED_ITEMS` guards a
one-line reason, not a tree.

Nothing for a recipe or a test module to do: the values are what the step was given and
returned, the checks are the `outputs:` block. An object returned by a step shows as its
`str()`. `build_fail_reason()` and `error_info` are unchanged - the FAIL log line and the CSV
still need the sentence. The Report keeps the real values, from `StepExecuted`.

### 3.7 Pause - two seams, no messages (2026-09-15)

The operator's Pause holds the run **before the next main step**; the step that is running
is never interrupted. The step layer knows only two `Runtime` seams, both no-ops on a bare
`Runtime()`:

- **`hold_if_paused(step_name, position, total)`** - called by `run_steps()` before each
  main step that is about to run for real (`not run_to_end and not skip_reason`, and not
  left out by engineering mode), with the
  same 1-based numbers as the `Step 4/10 'name'` log line. It blocks while the run is held.
  It is called **before** the stop check, so a Stop that ends a hold is seen at once and the
  remaining steps are recorded SKIP as usual. Steps inside a called sequence are held before
  too, at any depth; a group row (`contains_steps`) is not — the hold lands before its first
  step.
- **`drop_pending_pause()`** - called by `run_sequence()` after the main steps and before
  teardown (first thing in the `finally`), **only at depth 0** — the run's first sequence. A
  pause that found no step to hold before - pressed during the last step, or after a
  `continue_on_error: false` halt - lapses here; one pressed during a called sequence's last
  step still holds before the caller's next step.

**Teardown is never held**: `run_to_end=True` skips the hold with the two early exits. What
a hold *is* - the flag, the `RunPaused`/`RunResumed` events, the log lines - belongs to the
Sequencer (`sequencer/sequencer.md`).

### 3.8 `image_path` — a picture on every step (2026-10-12)

Every step type takes `image_path`, a common argument of `Step.__init__` stored as
`step.image_path` (`SequenceStep` passes its own through; a sequence document has one too,
on `recipe.Sequence`). It is the picture the GUI's right column shows while the step runs
(`hmi/gui/gui.md` §18); the step layer does nothing with it except the three prompting
types, which put it on their request.

- **Resolved at load, not at run time.** `recipe_parser.load_recipe()` makes every one
  absolute against the recipe's folder with `operator_prompt.resolve_image_path()`, so
  `step.image_path` is what the recipe wrote until then. The prompting types call the same
  function again when they ask; on an absolute path it is a no-op, and a step built in
  code still gets the recipe-folder rule from `runtime.base_dir`.
- **A missing file is never an error** — not at load, not when a prompt asks. The parser
  logs a WARNING and adds one sentence to `Recipe.load_notices`; the GUI shows "No image
  available". Before 2026-10-12 a prompting step with a missing picture ended ERROR.
- **Indexed:** an indexed step's `image_path` is copied to every generated step (§2.9).

### 3.9 `graph` — a live stream on every step

Every step type takes `graph`, the name of a live data stream, a common argument of
`Step.__init__` stored as `step.graph` (`SequenceStep` passes its own through). It is a
**name**, kept exactly as the recipe wrote it: unlike `image_path` it is not resolved against
the recipe's folder. The step layer does nothing with it; it travels to the frontend as
`StepSummary.graph` (`recipe.Sequence.summary_rows()`), and the GUI draws the stream while
the step runs (`hmi/gui/gui.md` §18). Indexed: an indexed step's `graph` is copied to
every generated step, like `image_path`. A sequence document has
no `graph`.

---

## 4. Adding a step type — the three edits

1. The class in `step/<name>_step.py`: subclass `Step`, override `_step()` and nothing else —
   except a type that contains other steps (`contains_steps = True`), which also replaces
   `_verdict()` and `_skip_contents()`, fills `child_results` and settles its contents when
   its own inputs cannot be resolved (§2.8).
   A type that has to ask the operator something calls `runtime.ask(request)` from inside
   `_step()` — never a queue, never `PendingRequests` directly (§2.3) — and reaches for
   `operator_prompt.ask_or_raise()` and `resolve_image_path()` rather than repeating them
   (§2.4).
   The constructor arguments *are* the type's YAML keys; an unknown key is refused by the
   step's Pydantic model when the recipe loads — the constructors never see it.
2. Its entry in `STEP_TYPES` (`step/registry.py`), keyed **lowercase** — the YAML spelling
   is case-insensitive and drops the class's `Step` suffix (`Wait`, not `WaitStep`).
3. Its required and optional fields in `STEP_TYPE_REQUIRED` / `STEP_TYPE_DEFAULTS`
   (`recipe/recipe_schema.py`), and its Pydantic model in the same file, added to the
   `AnyStepSchema` union (`recipe/recipe.md`, Adding a step type). Unit tests pin those
   keys against the registry's and against the model, so a type registered in only one
   place fails the suite.

**Only what is genuinely the type's own goes in `STEP_TYPE_DEFAULTS`.** The fields every
step accepts whatever its type — `description`, `image_path`, `graph`, `skip`, `continue_on_error` — are the
common arguments of `Step.__init__` and are declared once, in `STEP_COMMON_DEFAULTS`. A new
type gets them for free and must not repeat them; the old format's per-type
`continue_on_error` is why putting it on the wrong one of the ten types was a load-time
`TypeError` (the historical defect F9).

Then document it in `docs/Usage_manuals/recipe_guide.html` §10 and update the table in §1 above.

---

## 5. The two naming changes, when reading an old recipe

- YAML names **drop the `Step` suffix**: `Wait`, `PythonModule`.
- They are **genuinely case-insensitive**. The old factory lower-cased eight names in a
  `match` and forgot the two SSH ones, so those only ever worked in exact CamelCase.

---

## 6. Known gaps

- `StepResult.set_stop()` is never called: a stopped step is recorded `SKIP`, never `STOP`.
  Dead code, kept until someone decides to remove it.
- The `Wait` sleep does not honour a Stop (§2.1).

---

*Update this file the way the roadmap is updated: in the same change that changes the
module.*
