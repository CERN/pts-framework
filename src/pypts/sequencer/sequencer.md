<!--
SPDX-FileCopyrightText: 2026 CERN <home.cern>

SPDX-License-Identifier: CC-BY-SA-4.0
-->

# sequencer — executes recipes

`sequencer.py` is the only file. Runs as a **thread of the Core process**.

## Runs and passes

A **run** is one folder, one run log, one CSV and HTML report, one globals dict, one stream
session and one HAL `run_scope()` - everything from `RunStarted` to `RunFinished`. It lives
in an `OpenRun` (a dataclass in `sequencer.py`), held as `self.open_run` while the run is open.
A **pass** is one execution of the run's sequence: one `RunSequence`.

- An **ordinary run** (`keep_open` False - the CLI, the API, the GUI outside engineering mode)
  is exactly one pass: the run opens, the pass runs every step and the teardown, the run
  closes. No pass events are sent; the message traffic is as it always was.
- An **engineering run** (`keep_open` True - the GUI's engineering mode, Start or Space) stays
  open after its pass. Every later `RunSequence` with `keep_open` for the same recipe object
  and sequence is its next pass, on the same folder, log, globals, streams and devices. The
  run ends only when something ends it: `EndRun` (the End run button), `ForgetRecipe` (an
  unload), `StopSequencer` (the application closing), or a step that halts a pass
  (`continue_on_error: false`). Then the **whole** teardown list runs once more, the devices
  and streams close, and `RunFinished` goes out.

## What it owns

- **Event loop** — `sequencer_main()` builds the Sequencer and calls `start()`;
  `main_loop()` polls `from_core` (`poll_core()`), dispatches (`handle_core_message()`) and
  sends heartbeats (`do_periodic_tasks()`, which also starts an engineering run's close and
  ends a pending unload or stop once the sequence thread is free - see *Ending a run*). Six
  methods carry `@catch_and_report_errors()` and no others:
  `poll_core()`, `handle_core_message()` (one bad message fails alone), `do_periodic_tasks()`
  and the three thread entry points `start()`, `execute_sequence()` and `end_open_run()`.
  The handlers below them — `run_sequence()`, `end_run()`, `forget_recipe()`,
  `stop_sequence()`, `pause_sequence()`, `resume_sequence()`, `stop()` —
  are deliberately **undecorated**: their failures unwind to the per-message boundary instead
  of being swallowed a frame deeper, where the caller would carry on as if the call had
  worked. `start()` rather than `main_loop()` because the `while` is inside main_loop. The
  rule, and why, is in `utilities/utilities.md`.
- **Starting a pass** — `run_sequence()` starts a worker thread for `execute_sequence()`.
  The event loop keeps turning while the sequence thread runs; this is what lets
  heartbeats keep flowing and `StopSequence` be processed mid-run. Refused with
  `report_problem()`: a `RunSequence` while a sequence thread is alive ("Cannot start '…': a
  test is already running. Stop the running test first."); with an engineering run open, a
  `RunSequence` that is not its next pass - not `keep_open`, another recipe object, another
  sequence ("Cannot start '…': an engineering run is open. End the run first.") - and any
  `RunSequence` while the open run is waiting to end ("Cannot start '…': the open engineering
  run is ending.").
- **`execute_sequence()`** — the pass thread's entry point. With no run open it opens one
  (`open_new_run()`), then runs the pass (`run_pass()`), and closes an ordinary run straight
  after (`close_run(run, teardown=False)`) in a `finally`.
- **`open_new_run()`** — resolves the sequence (a refusal - no recipe, no such sequence - is a
  `report_problem()`, no `RunStarted`, and returns None), makes the run folder and starts the run log in it
  (`start_run_folder()`), builds the stream session, the globals (`dict(recipe.globals)`) and
  the metadata watcher, stores the `OpenRun` and emits `RunStarted` (`keep_open` copied). Then
  it enters the stream session and `pyhal.run_scope()` into the run's `ExitStack`
  (`OpenRun.resources`); if either raises, the error is reported and the run closed at once
  (`RunStarted`, then `RunFinished(ERROR)`).
- **`run_pass()`** — one pass: `pass_number` up by one; for an engineering run
  `session.begin_pass()`, INFO `Pass N of the engineering run started.` and `PassStarted`.
  `log_engineering_run()`, a fresh `Runtime` on the run's globals and emit seam with this
  pass's `excluded_step_ids`, the first metadata look, then `run_sequence_body()` from the step
  layer - the sequence's steps and its teardown list, less the left-out rows. An exception out
  of the step layer is reported and makes the pass `ERROR`; with `stop_requested` set the
  pass's verdict is `STOP` whatever the steps gave (a halt never sets it - `step/step.md`
  §3.1). The pass's real
  results (`real_step_results()`) go into the run in a `finally` (`OpenRun.record()`), so
  whatever happens after, `RunFinished` carries what ran. An engineering pass then ends in
  `finish_pass()`: INFO `Pass N finished: RESULT - counts, T s.`, `PassFinished` (the pass's
  verdict and its outcomes), and - when the pass halted (`runtime.halt_reason`) - INFO `The
  run ends here: a step that must not fail did.` and `end_run_requested`.
- **`close_run(run, teardown)`** — the run's end. With `teardown` (an engineering run, from
  `end_open_run()` on the sequence thread): `run_final_teardown()` sends `RunEnding`, logs INFO
  `The engineering run is ending: its teardown steps run now.` and runs `step.run_teardown()` -
  every teardown step, whatever the passes left out, straight through - and records its
  results (an exception out of `run_teardown()` is reported with `report_error()` and nothing
  of the teardown is recorded). Then, always, the `ExitStack` closes (the devices, then the streams), the run
  summary is logged, `open_run` is cleared, the run log ends, and `RunFinished` goes out.
  **Once `RunStarted` is out, `RunFinished` always follows**: the end - run log closed, then
  `RunFinished` - is in a `finally`, and the run is `ERROR` until the summary has returned; an
  `Exception` or `SystemExit` on the way is reported with `report_error()` and the run is sent
  as `ERROR` with the results it has.
- **What a run reports** (`OpenRun`) — an ordinary run's `RunFinished` carries its pass's
  verdict and its real steps in execution order, as it always did. An engineering run keeps
  `latest`: each step's result by step id, replaced by every later result **except a SKIP**
  (a step a stop or halt kept from running keeps its earlier result; a SKIP counts only while
  the step has nothing else), each step keeping the place it first finished in.
  `RunFinished.outcomes` are those, and `RunFinished.result` (`verdict()`) aggregates them.
  An engineering run in which no pass ended is `ERROR`.
- **The run's streams** — `open_new_run()` builds a `stream_handler.StreamSession(run_dir)`
  (`StreamSession(None)` when the folder could not be made - streams then register but record
  nothing) and enters it for the run. It is closed in `close_run()` *before* `end_run_log()`
  and `RunFinished`, so the streams are closed and the process-wide slot cleared by then, on
  success and on failure (`close()` never raises); a thread of test code that kept a handle can
  no longer write into the next run (`stream_handler/stream_handler.md`). Each engineering pass
  calls `session.begin_pass()`, so a stream the pass records again starts its file afresh.
  `make_metadata_watcher()` also gets `graph_by_step` (step id -> `graph:` name, from the
  `graph` of `sequence.to_summary()` rows): when a `StepFinished` arrives for such a step that
  ran (a SKIP outcome never ran, so it is not checked) and the session records streams but has
  no stream of that name, it logs WARNING `Step '<name>' shows graph '<graph>', but no stream
  of that name was registered.` - a typo in the recipe. A run with no folder cannot tell and
  does not warn (the session warns once, `no run folder`, on first registration).
- **Engineering mode** — `RunSequence.excluded_step_ids` and `.keep_open` reach
  `execute_sequence()` through `run_sequence()` (as thread arguments). The exclusions go on the
  pass's `Runtime` (`excluded_step_ids`, `step/step.md` §3); the step layer passes each over
  without a trace - no events, no result - so its row keeps what an earlier pass gave it.
  Ticked teardown rows run in the pass; the whole teardown runs again at the run's end.
  `log_engineering_run()` writes INFO `Engineering run: N of M steps left out.` (M counts the
  sequence's table rows, called sequences' steps and teardown included) when anything is left
  out of the pass; nothing otherwise.
- **The run folder and run log** — `start_run_folder()` calls
  `utilities.local_storage.make_run_folder(self.reports_dir(), recipe name)`; a folder that
  cannot be made is a WARNING `ModuleError` ("The results folder could not be created: …")
  and the run goes on with `run_dir=""`. The run log is `get_log_file_path(run folder)`,
  started with `log.start_run_log()`; its first line is `Run log of recipe '…', sequence '…'.`
  An engineering run's log stays open across its passes and the time between them. With no
  Logger process (unit tests) there is no run log and `run_log_path` is `""`. After the run
  the session log gets `The run's log is <path>`. `reports_dir` defaults to
  `reports_dir_from_config()` (`paths.reports_dir`); tests replace it.
  `RunFinished.outcomes` and the run summary (`log_run_summary()`: three INFO lines, the
  counts from `count_verdicts()` / `describe_counts()`) count **real steps** at every depth
  (`real_step_results()`): the row of a called sequence is not counted, the steps inside it
  are (`step/step.md` §2.8). Also watches `report_metadata` globals
  (`send_changed_metadata()`): each that appeared or changed is logged at INFO and forwarded
  to CORE as `RunMetadata`.
- **The run's devices** — `open_new_run()` enters `pyhal.run_scope()` for the run
  (`src/pyhal/src/pyhal/pyhal.md` → *The client*, *Lifetime*): the devices are on the HAL server, which
  CORE connected to at startup (`core/core.md` → *The HAL link*). On entry every run - also one
  that uses no device - waits for CORE's startup connect if that is still running: normally
  seconds (a start with the window, about 6 s), at most `CONNECT_WAIT_S`; a Stop is not acted on
  during that wait, only once the run's steps begin. Test code opens a device on the HAL with
  its first `get_device()`; every device the run asked for is closed in `close_run()` — after
  the teardown steps, before `RunFinished`; for an engineering run that is at its end, so the
  devices stay open between passes. A close that fails is a WARNING, never raised. The scope is
  process-wide, not tied to a thread, which is what lets a later pass and the close run on
  threads of their own. With no HAL (the connect failed, bench.ini was discarded,
  `PYPTS_HAL=off`) `get_device()` raises the reason; a run that uses no device is not affected
  by that (only by the wait above). The Sequencer reads neither bench.ini nor the device
  sections.
- **Forgetting the recipe** — `self.recipe` is written only by `RunSequence` and keeps the
  last run's recipe afterwards. `ForgetRecipe` (CORE sends it when the operator unloads the
  recipe) runs `forget_recipe()`; `forget_now()` does the work: `self.recipe = None`, and
  `forget_loaded_modules()` from `step/python_module_step.py` drops the cached test modules, so
  an edited test file is read afresh next time. Refused with `report_problem()` (ERROR,
  "Cannot unload the recipe: a test is running…") while a sequence thread is alive — that
  thread is the module cache's only, lockless, reader. With an engineering run open and idle,
  INFO `The open engineering run ends before the recipe is unloaded.`, `forget_requested`, and
  the recipe is forgotten once the run has ended.
- **Operator interaction** — `ask_operator()` puts a `UserPromptRequest`,
  `UserTextRequest` or `UserPathRequest` on the CORE link and blocks in `PendingRequests.wait()` until the
  response arrives. The event loop must keep turning; `ask_operator` runs on the sequence
  thread, not the event loop thread. `deliver_response()` hands the answer over on the event
  loop; one nobody waits for any more (late, or answered twice) is a DEBUG line.
- **Stop** (`StopSequence`, the Stop button) — `stop_sequence()` logs INFO, sets
  `stop_requested` and returns; it never waits. The step layer sees it at the next step
  boundary and records the remaining steps SKIP; the teardown runs.
- **Ending a run** — everything that ends an engineering run sets a flag and returns;
  `do_periodic_tasks()` acts once no sequence thread is alive. With a run open and
  `end_run_requested`, `forget_requested` or `stopping` set, `start_closing_run()` clears the
  end and pause flags - and `stop_requested`, unless the application is closing, so the
  teardown's questions to the operator are waited for - and starts `end_open_run()` on the
  sequence thread. With no run open it carries out a pending unload (`forget_now()`) and a
  pending stop (`finish_stopping()`). `end_run()` (`EndRun`) logs INFO `The operator asked to
  end the run.` and sets `end_run_requested`; asked during a pass, the run ends after that
  pass. With no engineering run open it does nothing (DEBUG).
- **Stopping the module** (`StopSequencer`, the application closing) — `stop()` never waits. With no
  sequence running and no run open it calls `finish_stopping()` at once: `running = False`
  and `send_goodbye()`. Otherwise it logs INFO `Waiting for the running test to stop.`, sets
  `stop_requested` - exactly what the Stop button sets - and `stopping`, and returns. A
  running pass ends the ordinary way, with **no deadline**: the step in progress finishes, the
  teardown steps run; an open engineering run is then closed (its whole teardown, its
  devices) and `RunFinished` goes out. The event loop keeps turning meanwhile, so the
  heartbeat goes on; a question to the operator is not waited for once `stop_requested` is set
  (`ask_operator()`'s `should_abort`). `do_periodic_tasks()` sees `stopping` with the sequence
  thread gone and no run open, and calls `finish_stopping()`. `SequencerStopped` is sent from
  the event loop after the sequence thread has ended, so it always arrives after that run's
  `RunFinished` on the same queue. `start()` has a `finally` that sends the goodbye for a
  loop that dies instead of ending; `send_goodbye()` is guarded so only one
  `SequencerStopped` ever goes out.
- **Pause / Resume** (GUI only) — `PauseSequence` sets `pause_requested`; `ResumeSequence`
  clears it. Both are logged at INFO, and both are ignored (a DEBUG line) with no sequence
  running. The step layer calls the Runtime seam
  `hold_if_paused(step_name, position, total)` before every main step - including a step
  inside a called sequence, where `position`/`total` count within that sequence, but never
  before the row of the call itself; `Sequencer.hold_if_paused()`
  returns at once unless a pause is pending, otherwise sends `RunPaused`, polls every
  `HOLD_POLL_S` until Resume or Stop, then sends `RunResumed` (whichever ended it). So the
  running step always finishes first, and a Stop during a hold ends the hold and then skips
  the remaining steps as usual. `drop_pending_pause()` runs once after the pass's main steps
  (the first sequence's, never a called sequence's) and before teardown: a pause that found no step to hold before lapses there, with the INFO
  line "The run was not paused: no steps were left." (not logged if the run was stopped).
  Teardown is never held, nor is an engineering run's end. A Resume before the hold began
  sends nothing. The Report never sees either event.

## Threading rules

- The event loop runs on its own thread (started by `Core.start_submodules()`).
- Each pass (`execute_sequence()`) and an engineering run's close (`end_open_run()`) runs on
  a **separate worker thread**, `self.sequence_thread`; at most one at a time. An engineering
  run's `OpenRun` outlives the threads: one pass opens it, later passes and the close use it.
- `ask_operator()` blocks on the worker thread while the event loop delivers the response.
- `stop_requested` is a plain `bool` (not an `Event`) — the step layer checks it
  **between** steps; within a step, behaviour is step-specific.
- `pause_requested` is a plain `bool` too. It is set and cleared on the event loop and
  cleared by the sequence thread in `drop_pending_pause()`; each write is a whole
  assignment, and a late read only moves the hold by one boundary or one poll. The hold
  blocks the **sequence thread** — the event loop keeps turning, so heartbeats continue
  and Resume/Stop are read.
- Both flags are cleared when a pass starts (`run_sequence()`) and when a run's close starts
  (`start_closing_run()`, `stop_requested` only when not stopping); `pause_requested` is also
  cleared by `drop_pending_pause()` after the main steps.
- `end_run_requested` is set on the event loop (`end_run()`) or by the pass thread
  (`finish_pass()`, a halt) and read by the event loop only once that thread has ended.

## Key constants

| Name | Value | Meaning |
|------|-------|---------|
| `HOLD_POLL_S` | 0.05 s | How often a held run looks at the pause and stop flags |

## Known gaps

- `WaitStep` does not honour `stop_requested` mid-sleep (step layer issue, not sequencer).
- A step that never returns holds the orderly close for good; there is no deadline on
  purpose. The way out is the crash close (CLI Ctrl+C, or the frontend ending, after which
  the launcher asks for it), which runs no teardown and leaves the devices as they are.
- A crash close with an engineering run open between passes runs no teardown either: the
  hardware stays as the last pass left it, and CORE warns that the bench may still be
  energised (`run_open`).
