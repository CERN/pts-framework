<!--
SPDX-FileCopyrightText: 2026 CERN <home.cern>

SPDX-License-Identifier: CC-BY-SA-4.0
-->

# api — driving pypts from another Python program

`pypts.api` is the embedding door (migration finding M-2): the old `run_pts` /
`PtsApi` came back as a small, stable surface. Showcase of every case:
`showcase.py` in this package (`python -m pypts.api.showcase <case>`).

## Files

| File | Owns |
|------|------|
| `__init__.py` | The public names. Callers import from `pypts.api` only. |
| `embedding.py` | `Pts`, `open_gui()`, `ApiClient`, the result dataclasses, `PtsError` |
| `headless.py` | `--mode headless`: `headless_main()`, exit codes (below) |
| `showcase.py` | The worked example of every case: `python -m pypts.api.showcase <case>`. Needs the repository's `resources/recipes` |

## The two doors

```python
from pypts.api import Pts, open_gui

if __name__ == "__main__":
    with Pts() as pts:                          # Logger + CORE, no window
        pts.load_recipe("bench.yml")            # -> LoadedRecipe, or PtsError
        result = pts.run(answer=my_answers)     # -> RunResult when the run ends

    open_gui()                                  # the ordinary window
    open_gui("bench.yml")                       # ...with the recipe loaded
    open_gui("bench.yml", start=True)           # ...and its main sequence started
    open_gui("bench.yml", start=True, sequence="Cal")
```

| Call | Blocks until | Raises |
|------|--------------|--------|
| `Pts(log_level=None)` | Logger and CORE are started | whatever `start_engine()` raises |
| `load_recipe(path)` | `RecipeLoaded`, or CORE's refusal | `PtsError` with CORE's reason, on a timeout (30 s, `LOAD_TIMEOUT_S`), or when the engine stops while loading |
| `run(sequence=None, answer=None, on_step=None)` | `RunFinished`, then `ReportReady` (15 s budget) | `PtsError` if no recipe is loaded ("No recipe is loaded. Call load_recipe() first."), the start is refused or the engine stops; whatever `answer` or `on_step` raises (below) |
| `stop()` | — (sends `StopSequence`; thread-safe) | — |
| `close()` / `with` | the shutdown handshake (CORE closes its HAL link), CORE, then the Logger | — |
| `open_gui(..., log_level=None)` | the window is closed | `ValueError` on bad arguments; `PtsError` for a missing file or no PySide6, before any process starts |

`open_gui()`'s `log_level=None` overrides `[logging] level`, like `Pts(log_level=...)`.
`Pts.loaded_recipe` — the `LoadedRecipe` CORE holds, or `None` before the first
successful load.

What comes back (`embedding.py`, frozen dataclasses):

| Class | Fields |
|-------|--------|
| `LoadedRecipe` | `name`, `version`, `main_sequence`, `sequences` (names), `warnings` (notices that did not stop the load) |
| `RunResult` | `sequence`, `result` (`ResultType`), `steps` (`StepVerdict`s, in finishing order), `report_dir` (`None` if no report arrived), `errors`, `report_errors`; property `passed` - PASS or DONE |
| `StepVerdict` | `name`, `result`, `info` (why it did not pass or did not run; `""` otherwise), `inputs`, `outputs`, `expectations` (below) |

**`open_gui()` is the ordinary window, started in mode `"gui"`** (`start_engine("gui", …)`):
the run log names it GUI, and a configuration notice is a popup, as in `python -m pypts`. It
differs in two ways: it does not check for a window already open (only the launcher calls
`show_running_instance()`, `hmi/gui/gui.md` §21), so a second window opens beside a running
one; and nothing restarts - File → Restart and an accepted Restore default settings just close
the window, because `open_gui()` ignores what `startup.run_gui()` returns.

## How it is built

- **A third frontend.** `ApiClient(HmiClient)` is the GUI and the CLI's protocol half with no
  presentation. It adds nothing to the message catalogue.
- **The same engine as the launcher.** `startup.start_engine()` / `stop_engine()` /
  `run_gui()` were split out of `main()` so `Pts` and `open_gui()` start exactly what
  `python -m pypts` starts - one copy of the startup, not two.
- **Two threads, on purpose.** A background thread polls CORE and heartbeats, like the CLI's.
  Everything that waits - and the `answer` function - runs on the caller's thread, so a slow
  answer never stops the heartbeats and CORE never takes the frontend for dead.
- **Refusals are told apart from run errors by `operation`.** A `ModuleErrorReported` under
  `Core.load_recipe` refuses a load; under `Core.start_sequence` / `Sequencer.run_sequence` /
  `Sequencer.execute_sequence` *before* `RunStarted` it refuses a start. Any other error is a
  load warning (a version notice) or goes into `RunResult.errors`. A new refusal path in CORE
  or the Sequencer has to be added to `LOAD_REFUSAL` / `START_REFUSALS`.
- **A run whose record is not whole says so.** An error whose `source` is in the
  `REPORT_PACKAGE` (`pypts.report`) goes into `RunResult.report_errors` as well as `errors`,
  during the run and while `_wait_for_report()` waits. If `ReportReady` does not arrive within
  `REPORT_TIMEOUT_S` (15 s), a WARNING is logged and its sentence ("No report was produced
  within 15 s of the run finishing.") is added to `report_errors`; `report_dir` stays `None`.
- **Three kinds of question, one `answer` function.** It is called with a `UserPromptRequest`
  (return one of `options`), a `UserTextRequest` (return the text) or a `UserPathRequest`
  (return the path of an existing file or folder - `request.select` says which), and returns
  `None` to decline. `ApiClient` overrides `ask_user` / `ask_user_text` / `ask_user_path` as
  DEBUG no-ops so the poll thread does not decline on `HmiClient`'s behalf; `run()` answers on
  the caller's thread through `_answer`. The UserLoading step checks a returned path itself:
  one that does not exist, or is the wrong kind, is an ERROR.
- **A question is always answered.** No `answer` function declines, as the CLI does. An answer
  function that raises still sends a decline before the exception reaches the caller, so the
  step is not left waiting out its 300 s timeout.
- **An exception from `answer` or `on_step` leaves `run()`, not the run.** Nothing stops the
  sequence: it carries on in CORE, and the caller has to `stop()` it or `close()`. The next
  command drops whatever of it is still queued (`_forget_old_messages()`).
- **Returns dataclasses, not messages.** `LoadedRecipe`, `RunResult`, `StepVerdict` are the
  contract; the message dataclasses stay internal and free to change. `ResultType`,
  `UserPromptRequest`, `UserTextRequest` and `UserPathRequest` are re-exported because the
  caller needs them.
- **`open_gui(start=True)`** passes the recipe and the start to `gui_main()`; the GUI opens it
  through `open_recipe()` and starts the sequence in `show_recipe_loaded()`. A refused recipe
  is never started, and any other open before `RecipeLoaded` cancels the pending start
  (`hmi/gui/gui.md`).

## Step values (M-3)

`StepVerdict.inputs`, `.outputs` and `.expectations` are `dict[str, str]` - the step's values
as text and each output's check (`range 11 .. 13`), copied from `StepOutcome`. Headless mode
prints them under each step line. The real, typed values are in the run's report.

## Headless mode (`headless.py`, M-2b)

`python -m pypts --mode headless --recipe x.yml [--sequence Name]` - the launcher hands over
to `headless_main()` (imported lazily: this package imports the launcher). It is `Pts` with a
console: load, run, print each step, exit.

- **`HeadlessPts(Pts)`** only sets `MODE = "headless"`, so the run log says HEADLESS, not API.
- **Every question is declined** (`decline_question()`: a console line and a WARNING), so the
  step is an ERROR - as in the CLI. No answers file, by decision.
- **Exit codes** (`EXIT_PASSED`, `EXIT_FAILED`, `EXIT_NOT_JUDGED`, `EXIT_NOT_RUN`):
  `0` PASS/DONE · `1` FAIL · `2` ERROR, STOP or SKIP (not judged; also Ctrl+C while loading
  or running), **or any verdict - FAIL included - with a non-empty `report_errors`**: a run
  without its whole record is not judged (`exit_code_for(result, report_errors)`) · `3` no run - missing or refused recipe, unknown sequence, engine failed to start
  or stopped mid-run. A rejected command line is `3` too (`startup.USAGE_EXIT_CODE`, not
  argparse's `2`), in every mode.
- The recipe file and the sequence name are checked before running; a missing file before
  anything is started.
- Known gap: a Ctrl+C while the engine is starting (`HeadlessPts(...)`) is not caught -
  only `Exception` is - so it escapes `headless_main()` without exit code 2.
- Tests: `tests/unit_tests/test_headless.py`; a real-process run is in
  `test_api_processes.py` (opt-in).

## Rules and caveats

- **Spawn.** Callers must create `Pts` / call `open_gui()` under `if __name__ == "__main__":`.
- **Logging.** `start_engine()` calls `init_logging()` in the caller's process, which replaces
  the root logger's handlers, and sets the levels of `QUIET_LIBRARIES` (paramiko, matplotlib,
  PIL) to WARNING. `close()` and `open_gui()` put back the handlers and levels they found.
- **The HAL.** `Pts` starts the same CORE, so it connects to the HAL server at startup, or
  starts one - with its monitor window when `[hal] show_window` is on, also in headless mode -
  and its close sends `shutdown` to a HAL it started, else `close_all` (`core/core.md` → *The
  HAL link*). With `PYPTS_HAL=off` in the environment there is no connect and `get_device()`
  raises; `tests/conftest.py` sets it for the whole suite, the process tests included.
- **Known gap: `open_gui()` cannot restart.** File → Restart and Restore default settings
  close the window instead (above).
- **Importing `pypts.api` must not import Qt** - `open_gui()` imports the GUI only when called.
  Pinned by `test_importing_the_api_does_not_import_qt`.
- **Tests.** `tests/unit_tests/test_api.py` drives `ApiClient` against a fake CORE thread.
  `tests/functional_tests/test_api_processes.py` starts the real processes and is opt-in
  (`PYPTS_PROCESS_TESTS=1`): there is no override for the per-user config, log and report
  folders, and a spawned child cannot be monkeypatched.

## Not here (on purpose)

- The Phase 2 plugin contract (step and driver base classes) - a different door, *extending*
  pypts rather than driving it. It may share the `pypts.api` package later.
