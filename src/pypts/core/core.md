<!--
SPDX-FileCopyrightText: 2026 CERN <home.cern>

SPDX-License-Identifier: CC-BY-SA-4.0
-->

# core — the mediator

| File | Holds |
|---|---|
| `core.py` | `Core`, the mediator, and `core_main()`, the Core process's entry point |
| `hal_link.py` | `HalLink`, the connection to the HAL server: the startup connect, the HAL's log lines, the close (*The HAL link* below) |

`core_main()` is the Core process's entry point: it ignores
Ctrl+C (`ignore_keyboard_interrupt()` — the launcher decides when pypts stops), routes log
records to the Logger (`init_logging()`, the only call in this process — the threads inherit
it) and runs `Core(to_hmi, from_hmi, log_level=log_level, from_logger=from_logger).start()`.
It reads no configuration itself; CORE opens a fresh `ConfigHandler()` wherever it needs one.
`Core.start()` starts the HAL link (*The HAL link*) before `start_submodules()`.

The Sequencer and the Report run as **daemon threads of this process**, started by
`start_submodules()` and joined by `join_submodules()`. Across a process boundary are the
HMI and the Logger. CORE builds the four in-process links itself (plain `queue.Queue`, named
from `messages/links.py`) and receives the HMI link and the Logger's heartbeat link
(`from_logger`) from the launcher.

## What it owns

- **Three message handlers** — `handle_hmi_message`, `handle_sequencer_message`,
  `handle_report_message`, one per link. Each ends with `unhandled()` so no message is
  silently dropped. `poll()` wraps each inbox: CORE cannot use `@catch_and_report_errors()`
  (it is the module errors are reported *to*), so a failure while handling a message is
  logged at ERROR (details at DEBUG, naming the link) — not sent to the HMI as
  `ModuleErrorReported` — and the rest of that batch stays queued for the next tick. The two periodic calls
  (`do_periodic_tasks()`, `check_stop_status()`) are guarded in `main_loop()` too, but a
  failure there is not carried past: it is reported through `report_own_error()` and starts
  the ordinary shutdown, because a broken periodic task repeats every tick. If it strikes
  again while already shutting down — the shutdown checker itself is what is broken, so
  nothing would ever clear `running` — CORE just leaves the loop.
- **Routing** — CORE never interprets recipe content; it forwards the same object. See
  *Routing table* below.
- **Recipe loading** — `load_recipe()` handles `LoadRecipe` with `Recipe.from_file()`. On
  success CORE **keeps the `Recipe`** (`self.recipe`, the only copy) and sends the HMI
  `RecipeLoaded` (the recipe and its sequences are logged at INFO); the Sequencer is told
  nothing. Each entry of `recipe.load_notices` (a version mismatch, missing pictures, a
  `PythonModule` step whose test file or function was not found) is shown to the operator as a `ModuleError`
  (severity ERROR, source `pypts.recipe.recipe_parser`) — the recipe still loads. On failure
  (`RecipeError`, or any other exception out of the parser) nothing is kept and the error
  goes out through `report_own_error()`.
- **Recipe unloading** — `unload_recipe()` handles `UnloadRecipe`: it sets `self.recipe` to
  None (INFO `Recipe "<name>" unloaded.`; DEBUG only when nothing was loaded), sends the
  Sequencer `ForgetRecipe`, and answers the HMI `RecipeUnloaded` either way. It does not check
  for a run in progress — the frontend does not offer it then, as for `LoadRecipe`. An
  engineering run open between passes is ended by the Sequencer before it forgets the recipe
  (`sequencer/sequencer.md`); the GUI ends it itself first anyway (`hmi/gui/gui.md` §17).
- **Starting a run** — `start_sequence()` answers `StartSequence` by sending
  `RunSequence(self.recipe, sequence_name, excluded_step_ids, keep_open)`. That is the
  **only** way the recipe reaches the Sequencer, which keeps only the last run's until
  `ForgetRecipe`. The two engineering-mode fields are copied unread. With no recipe loaded —
  before the first load or after an unload — CORE refuses it itself and tells the operator.
- **An engineering run** (`RunStarted.keep_open`) — routed like any run, plus its pass events:
  `PassStarted` and `RunEnding` go to the Report and the HMI (`relay_run_event()`), so the
  Report knows which pass a row belongs to; `PassFinished` goes to the HMI, followed by a
  `GenerateReport` to the Report - a preview of the run so far after every pass. `EndRun` from
  the HMI is relayed to the Sequencer unchanged. `run_open` stays True from `RunStarted` to
  `RunFinished`, the time between passes included.
- **Error reporting** — `handle_module_error()` writes two or three records per
  `ModuleError` (`logger/logging_rules.md` §7): one operator line at the level in
  `LOG_LEVEL_FOR_SEVERITY`, naming the part of the software through `describe_source()` /
  `FRIENDLY_SOURCE_NAME` (unknown sources read "the software"), one DEBUG line with
  operation, exception type and severity, and a separate DEBUG traceback record only when a
  traceback is present. Anything that is not a WARNING is also sent to the HMI as
  `ModuleErrorReported`. CORE's own failures go through `report_own_error()`, which builds the
  same `ModuleError` by hand — CORE has no outbox to itself, so `report_error()` cannot be used.
- **Heartbeats, both directions.**
  - *Outgoing*: `hmi_heartbeat` (a `HeartbeatManager` with source `CORE`) beats towards the
    HMI only, first thing in `do_periodic_tasks()`, and keeps beating during shutdown so the
    HMI does not read the silence as a dead engine. The threads get none — they die with CORE.
  - *Watchdog*: `self.modules` holds one `_ModuleState` per module CORE stops (HMI, Sequencer,
    Report): `running`, `last_heartbeat` (None until first heard from), `heartbeat_lost`,
    `start_reported`. `self.watched` is what the watchdog walks: the same three state objects
    plus, when CORE was given `from_logger`, one for the **Logger** (`LOGGER`). The Logger
    beats on its own link, `LoggerToCore` (`handle_logger_message()`), and is watched and
    acted on exactly like the others, but it is never in `modules`: CORE does not stop it
    (the launcher does, after CORE has left), so neither close waits for it and its state
    stays `running` for CORE's whole life. When the Logger is what went silent, the WARNING
    and the CRITICAL go into a queue nobody reads; the operator still gets the
    `ModuleErrorReported` (the GUI's status bar, until the window closes; the CLI's console).
    A CORE built without `from_logger` (tests) does not watch the Logger. A `Heartbeat`
    whose `source` is not in `watched` is ignored (DEBUG). For modules still running: never heard from past `HEARTBEAT_TIMEOUT_S`
    → one DEBUG "has not started yet" (does not end the run; DEBUG because a slow GUI
    start is routine); silent past
    `HEARTBEAT_TIMEOUT_S` → one WARNING per outage, cleared when it answers again (INFO
    "responding again"); silent past `HEARTBEAT_FATAL_S` → `end_run_for_silent_module()`
    reports a CRITICAL `ModuleError` (source from `MODULE_SOURCE`; with a run open it adds
    `BENCH_MAY_BE_ENERGISED`) **then** takes the crash close, `close_at_once()`. There is no
    setting to turn this off. The watchdog stays on through an orderly close, which has no
    deadline, and stops once `closing_at_once` is set.
  - Operator lines use `FRIENDLY_MODULE_NAME`. The developer's DEBUG lines name the module
    alone, measurements on a line of their own: `Heartbeat timeout for module: <name>`,
    `Heartbeat fatal for module: <name>`, `Module is responding again: <name>`.
- **Shutdown choreography** — two closes, no deadline in either. `send_stop()` tells each
  module to stop exactly once (`stop_sent`), whichever close sends it.
  - *Orderly* (`ShutdownRequested()`): `stop_all_modules()`, idempotent (a frontend may ask
    more than once), logs `Shutting down.` and sends `StopSequencer`. The Sequencer lets a
    running test finish its step and its teardown steps (`sequencer/sequencer.md`, *Stop*),
    however long that takes. `SequencerStopped` → `hal_link.close()` (the run, its devices
    closed by its `run_scope()`, is over), then `StopReport`, so the stopped run's CSV tail
    and `report.html` are written first; `ReportStopped` → `StopHmi`, so the frontend has
    shown everything the other two said. `check_stop_status()` ends the loop once all three
    have stopped, and `join_submodules()` then joins both threads with no timeout.
  - *After either close*, once the loop has ended and `join_submodules()` returned,
    `Core.start()` calls `hal_link.finish()`: a startup connect still running (a slow window
    start) is joined for at most `FINISH_WAIT_S`, so it closes what it connected to before the
    process - and with it that daemon thread - ends.
  - *Crash* (`ShutdownRequested(immediate=True)` — the CLI's Ctrl+C, the launcher's
    `stop_core()` — and the watchdog): `close_at_once()` closes the HAL link (which may wait
    up to `CLOSE_WAIT_S` for a startup connect still running), then sends the stop to every
    module still running, waits for no module, and leaves; `join_submodules()` does
    not join (the threads are daemons, a Sequencer thread may be stuck in a step). The HAL
    link's close runs on CORE's own thread, before the Stops (a send handed to a
    daemon thread could die unsent). Overtaking an orderly close, it stops whatever is left.
    With nothing left running (the launcher after an orderly close) it only closes the HAL
    link — idempotent, so after an orderly close it does nothing — and lets CORE leave, DEBUG
    only. Otherwise it logs `pypts is closing at once.` (INFO), or, with a run open
    (`run_open`, RunStarted to RunFinished), a CRITICAL ending in `BENCH_MAY_BE_ENERGISED`,
    before the HAL link's close: the run's teardown never runs, and the HAL is sent
    `close_all` (or `shutdown`) but not waited for. The watchdog's own CRITICAL says it
    instead (`warn=False`).
  - A module that dies during an orderly close stops beating, and the watchdog turns the wait
    into a crash close. Nothing is killed — the threads are daemons and the HMI process
    belongs to the launcher.
- **Configuration changes** — CORE is pypts' runtime writer of `config.ini`, by rule: the
  Config Handler is stateless and has no roles (the Recipe Editor v2, a process of its own,
  writes its own `[recipe_editor]` lines — `config_handler.md`). `set_config_parameter()` refuses `READ_ONLY_SECTIONS`, writes through
  `ConfigHandler().set_parameter()` (which parses against the schema and refuses a discarded
  file), and answers every request with `ConfigParameterResult` — refusals are logged at
  WARNING and answered (`refuse_config_parameter()`), never only logged.
  `restore_default_config()` carries out `RestoreDefaultConfig` (Settings → Restore default
  settings) through `ConfigHandler.restore_default()` and answers `DefaultConfigRestored`,
  a refusal logged at WARNING and answered the same way; no frontend writes or deletes the
  file itself. The next read of the file sees a change; a value read once at start (the log
  level, the window, `hal.show_window`) applies from the next start, since nothing is
  propagated to running modules. See `config_handler/config_handler.md`
  → *Writing*.

## The HAL link

`hal_link.py`'s `HalLink(log_level, *, show_window, port=DEFAULT_PORT)` is the connection to
the HAL server. It reads no configuration itself: the level and `show_window` are given to it.

CORE makes it in `Core.__init__` as `self.hal_link`, with `log_level` (from `core_main()`,
default `DEFAULT_LOG_LEVEL`) and `hal.show_window` (`hal_show_window_from_config()`; with no
configuration to read — a CORE built by a test — `True`, a DEBUG line saying so). It starts it
at startup (`Core.start()`, before the submodules) and closes it on both closes (*Shutdown
choreography*). The Sequencer's run is the scope: `pyhal.run_scope()` waits for the startup
connect (`sequencer/sequencer.md`).

- **`start()`**, on the calling thread, never waits for the HAL:
  1. *The switch*: `PYPTS_HAL` (`HAL_SWITCH_ENV`) set to `off` (any case, read from
     `os.environ` here, not at import) → no connect; `note_unavailable(HAL_OFF)`, so
     `get_device()` raises `The HAL is turned off for this process (PYPTS_HAL=off).`
     `tests/conftest.py` sets it for the whole test suite, spawned processes included.
  2. *The bench*: `bench_config()` DISCARDED → no connect; `get_device()` raises
     `bench.ini was discarded at startup, so this start has no devices: <problem>`.
  3. Otherwise `connect_pending()` (a run's `run_scope()` waits for the connect) and the
     daemon thread `HAL connect`, which calls `pyhal.client.connect(bench.path, port,
     scope=False, log_sink=_sink, log_level=log_level, show_window=show_window)`: a HAL found
     running is connected to; none → one is started, with `show_window` one that opens its
     monitor window itself (`python -m pyhal --window`; the HAL owns the window, and the
     window never starts a HAL - `src/pyhal/src/pyhal/pyhal.md`).
  Every path settles the pending connect: the thread calls `note_unavailable()` with the
  reason whatever its connect raises, and a thread that cannot be started does the same, so
  `run_scope()` never waits out `CONNECT_WAIT_S` for nothing. A second `start()`, or one after
  `close()`, does nothing.
- **Log lines**: INFO `Started the HAL server.` (`started_hal`) or `Connected to the HAL
  server.`; WARNING `The HAL server could not be reached: <reason>` (`DriverError` text as it
  is; any other exception as `<type>: <text>`, its traceback at DEBUG). Port, bench path, pid,
  the HAL's log file and the window at DEBUG. The thread never raises.
- **`_sink(level, message)`** is the `log_sink`: each record of the HAL's log is logged on
  `pypts.core.hal_link` at its own level as `HAL: <message>` (`logger/logging_rules.md` §6).
- **`close()`** — the close, on the calling thread, idempotent, never raises: it
  joins a connect still running at most `CLOSE_WAIT_S` (5 s, under the frontend's 15 s limit
  for a silent CORE); connected → `HalClient.close()`, which ends the scope, closes the long
  connection and, on a short connection, sends `shutdown` to a HAL this link started or else
  `close_all`, without waiting for the answer. A connect still running after the wait finds
  `_closed` set when it returns and closes that client at once itself.
- **`finish()`** — after the loop (`Core.start()`, after `join_submodules()`), idempotent,
  never raises, nothing to do without a running connect thread: it joins that thread for at
  most `FINISH_WAIT_S` (20 s, under the launcher's `CORE_SHUTDOWN_TIMEOUT_S`, 30 s), DEBUG
  lines before and if it is still running after. Without it CORE's process would exit
  straight after `close()` and kill a connect that returns late - a HAL start takes up to
  `HAL_START_TIMEOUT_S` (15 s), window or not - before its `_closed` path closes the client,
  leaving a HAL it started running.

## Routing table

| Message | Goes to |
|---|---|
| `StopSequence`, `PauseSequence`, `ResumeSequence`, `EndRun`, the three `User*Response` | Sequencer |
| `UnloadRecipe` | handled by CORE, which then sends `ForgetRecipe` to the Sequencer and `RecipeUnloaded` to the HMI |
| `RunStarted`, `SequenceStarted`, `PassStarted`, `RunEnding`, `RunMetadata` | Report **and** HMI (`relay_run_event()` for all but the last) |
| `RunFinished` | Report (followed by `GenerateReport` on the same queue) and HMI |
| `PassFinished` | HMI, then `GenerateReport` to the Report (the preview) |
| `SequenceFinished`, `StepStarted`, `StepFinished`, `RunPaused`, `RunResumed`, the three `User*Request` | HMI only |
| `StepExecuted` | Report only — it must never cross the HMI boundary |
| `ReportGenerated` | HMI, as `StatusChanged` **and** `ReportReady(report_path, report_dir)` |
| `ReportExported` (not sent yet) | HMI, as `StatusChanged` |

Handled by CORE itself: `ShutdownRequested` (orderly, or with `immediate=True` the crash close), `HmiStopped` / `SequencerStopped` /
`ReportStopped`, `LoadRecipe`, `UnloadRecipe`, `StartSequence`, `SetConfigParameter`, `RestoreDefaultConfig`, `Heartbeat`
(from the three modules and, on `LoggerToCore`, the Logger), `ModuleError`. `RunPaused` / `RunResumed` skip the Report: a hold changes when steps run, not
what they produce.

## Key constants

| Name | Where | Value | Meaning |
|------|-------|-------|---------|
| `HEARTBEAT_TIMEOUT_S` | `utilities/heartbeat_manager.py` | 5.0 s | Silence before a WARNING |
| `HEARTBEAT_FATAL_S` | `utilities/heartbeat_manager.py` | 15.0 s | Silence that takes the crash close |
| `CLOSE_WAIT_S` | `core/hal_link.py` | 5.0 s | The longest `HalLink.close()` waits for a startup connect still running |
| `FINISH_WAIT_S` | `core/hal_link.py` | 20.0 s | The longest `HalLink.finish()`, after the loop, waits for a connect still running after `close()` |
| `LOOP_SLEEP_S` | `core/core.py` | 0.1 s | The main loop's sleep per tick — the most a hop through CORE waits; inboxes drain in batches, so throughput is unaffected (was 10 ms until 2026-12-01) |

No shutdown deadline: neither close has one. The launcher's `CORE_SHUTDOWN_TIMEOUT_S` (`launcher.md`) is the last resort for a wedged CORE.

## Adding to the routing table

To route a new message through CORE: add a `case` to the handler for the link it arrives on
(`handle_hmi_message`, `handle_sequencer_message`, `handle_report_message`). The handler
must end with `unhandled()` — do not add an unreachable `case _` of your own. Update the
routing table above and `messages/messages.md` in the same change.

A new module whose `ModuleError`s the operator may see belongs in `FRIENDLY_SOURCE_NAME`;
a new watched module needs entries in `self.modules`, `FRIENDLY_MODULE_NAME` and
`MODULE_SOURCE`.

## Known gaps / open TODOs (see roadmap)

- Error-handling policy for CORE (§1.11): today CORE logs, shows the operator and shuts down
  only for a silent module or for a failure of its own periodic machinery. What it *does*
  about other critical failures is an open design question.
- `ExportReport` has no trigger in CORE; only the `ReportExported` receiving branch exists.
