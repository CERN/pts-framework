<!--
SPDX-FileCopyrightText: 2026 CERN <home.cern>

SPDX-License-Identifier: CC-BY-SA-4.0
-->

# hmi — the operator frontend

Two concrete frontends (GUI and CLI) share one protocol base class.

## Files

| File | Owns |
|------|------|
| `hmi_client.py` | `HmiClient` — the protocol base class shared by GUI and CLI |
| `cli/cli.py` | `CLI` — text-based frontend, runs in the launcher process |
| `gui/` | PySide6 GUI — runs in its own process; see `gui/gui.md` |

A third subclass lives outside this folder: `pypts.api.embedding.ApiClient`, the frontend with
no presentation that `pypts.api.Pts` drives from code (`api/api.md`).

## `HmiClient` (the protocol half)

Owns:
- **Polling** — `poll_core()` drains `from_core` and dispatches to the `show_*` hooks;
  each frontend drives it on its own tick (CLI: a background thread; GUI: a `QTimer`;
  `ApiClient`: `start_polling()`).
- **Sending** — each command method (`load_recipe()`, `start_sequence()`,
  `stop_sequence()`, …) sends its message through `self.core.send(...)`; there is no
  shared `send()` wrapper.
- **Handshake** — `request_shutdown(immediate=False)` sends `ShutdownRequested`; `True`
  asks CORE for the crash close (`core/core.md`, *Shutdown choreography*).
  `wait_until_stopped()` spins until `self.running` is `False` (set by `stop()` when `StopHmi`
  is handled), with no deadline: an orderly close lets a running test finish. The one
  fallback is the CORE watch: a CORE that has gone silent makes `check_core_is_alive()`, on
  the polling thread, call `stop()`. `stop()` sends `HmiStopped` from a `finally`, because it
  swallows what `on_stop()` raises — the GUI closes its window in there — and a CORE that
  never hears the goodbye never leaves its loop. Same rule as
  `Report.stop()` and the `finally` in `Sequencer.start()`; roadmap §1.48.
- **Pause / Resume** — `pause_sequence()` / `resume_sequence()` send `PauseSequence` /
  `ResumeSequence`; the confirmations arrive at `show_run_paused(event)` (passed whole) and
  `show_run_resumed()`. Only the GUI uses them (`gui/gui.md` §13); the CLI and the API
  inherit the DEBUG defaults. A pause that lapses gets no `RunPaused`, only `RunFinished`.
- **Default hooks** — every `show_*` method has a default that logs. A frontend that
  has not yet implemented a hook cannot crash when a new message arrives.

Subclass contract:
- Override `show_*` hooks for messages you can render.
- Never call `init_logging()` — the root logger belongs to the parent process (CLI) or
  its own process (GUI).

## CLI (`cli/cli.py`)

Minimal shell. Sends `LoadRecipe`, `StartSequence`, `StopSequence`, `ShutdownRequested`
in response to typed commands, and prints run events. Three threads: the main thread
dispatches commands, a background thread polls CORE and heartbeats, and a daemon reader
thread owns `input()` and hands each line over through a queue. The main thread only
waits `INPUT_POLL_S` (0.1 s) for a line before checking `running`, so a `StopHmi` from
CORE ends the shell at once, without waiting for the operator's next Enter (2026-09-15).
The reader asks for a line only when the shell is ready for one, so nothing is read after
`exit`. `exit`, `quit` and Ctrl+D (end of input) ask for the orderly close and wait for
`StopHmi`; **Ctrl+C** asks for the crash close (`request_shutdown(immediate=True)`), prints
`Exiting pypts at once...`, calls `stop()` and leaves without waiting.

## GUI (`hmi/gui/`)

PySide6 application. Full context in `hmi/gui/gui.md`. Key points:

- Runs in a dedicated process (spawned by the launcher).
- Polls `from_core` on a `QTimer` on the Qt main thread, so the hooks update widgets
  directly.
- All CORE communication uses typed message objects — the GUI never imports `recipe` or
  `step` modules.
- The pickle-safe boundary means no live queues, no Qt objects in messages.

## Key messages (HMI → CORE)

`LoadRecipe`, `UnloadRecipe` (sent by `unload_recipe()`; GUI only), `StartSequence` (sent by
`start_sequence(sequence_name, excluded_step_ids=(), keep_open=False)`; only the GUI's
engineering mode passes the last two), `EndRun` (sent by `end_run()`; GUI only - closes the
open engineering run),
`StopSequence`, `PauseSequence` / `ResumeSequence` (GUI only),
`ShutdownRequested`, `UserPromptResponse`, `UserTextResponse`,
`UserPathResponse` (sent by `answer_user_path()`), `HmiStopped`, `SetConfigParameter` (sent by `set_config_parameter()`; only the GUI's
Settings dialog calls it — the CLI has no command for it), `RestoreDefaultConfig` (sent by
`restore_default_config()`; only the GUI's Restore default settings calls it).

## Key messages (CORE → HMI)

`RecipeLoaded`, `RecipeUnloaded` (hook `show_recipe_unloaded()`; the default logs at DEBUG),
`RunStarted` (hook `show_run_started(event)`, passed the whole message — the GUI's Summary
tab needs its version, its folder and `keep_open`; also hook `follow_run_log(path)` when
it names a run log; the defaults log at DEBUG), `PassStarted` / `PassFinished` / `RunEnding`
(an engineering run's passes and its end - hooks `show_pass_started(event)`,
`show_pass_finished(event)`, `show_run_ending()`; the defaults log at DEBUG, and only the
GUI ever opens such a run), `RunPaused` / `RunResumed` (hooks `show_run_paused()` /
`show_run_resumed()`; the defaults log at DEBUG), `SequenceStarted`, `StepStarted`, `StepFinished`,
`SequenceFinished`, `RunFinished` (also hook `run_log_finished()`; the default does
nothing), `ReportReady`, `UserPromptRequest`, `UserTextRequest`,
`UserPathRequest` (hook `ask_user_path()`; the default declines with a WARNING, like
`ask_user_text()`), `ModuleErrorReported`, `StatusChanged`, `StopHmi`, `ConfigParameterResult` (hook
`show_config_parameter_result()`; the default logs at DEBUG), `DefaultConfigRestored` (hook
`show_default_config_restored()`; the default logs at DEBUG; the GUI restarts on an accepted one), `RunMetadata` (hook
`show_run_metadata(values)`, passed the `(name, value)` tuples; the default logs at DEBUG).

Full catalogue: `messages/messages.md`.
