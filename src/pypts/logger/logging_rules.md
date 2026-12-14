<!--
SPDX-FileCopyrightText: 2026 CERN <home.cern>

SPDX-License-Identifier: CC-BY-SA-4.0
-->

# Logging — the convention

The module context file for `src/pypts/logger/`. §10 says how the module *works* (one
process, single writer, the shared queue, the control messages); the rest of this file says
**what a log line is allowed to say and at which level**, for every module in the framework.

It is the authority on wording. A line anywhere in `src/pypts/` that disagrees with this file
is a defect in the line, not in the file. The roadmap stays the authority on status and plan
and wins where they overlap.

Agreed 2026-09-02; the sweep that applied it across the code is roadmap §1.35.

---

## 1. The one rule everything follows

**The GUI shows the operator everything at INFO and above.**

`hmi/gui/log_tail.py` tails the log file into the LOG OUTPUT panel with
`PANEL_LOG_LEVEL = logging.DEBUG`, and it drops every column except the level, the clock and
the message. `hmi/gui/log_follower.py` (`LogFollower`) decides which file: the session log,
then each run's own log while the run lasts (§6.0a), then the session log again. The panel hides DEBUG unless its DEBUG button is on (shipped off, `hmi/gui/gui.md`
§8a), so what the operator sees by default is INFO and above. So:

- **INFO, WARNING, ERROR and CRITICAL are written for the technician.** All four. They are
  read by someone who knows the device under test very well and the test software not at all.
- **DEBUG is written for the developer.** Everything else goes there.

If a line needs the words *queue*, *thread*, *message*, *handler*, *callback*, `None`, a class
name or a `repr()` of anything internal, it is a DEBUG line. There is no third option and no
borderline case: the question "would a technician act on this?" answers it every time.

---

## 2. The levels

| Level | Audience | What belongs there |
|---|---|---|
| `TRACE` | developer | the message trace and nothing else: every message on every link, sent and received (`QueueWrapper`). Custom level 5, `logger/levels.py` |
| `DEBUG` | developer | near-trace: call arguments and return values, branch decisions with the value that chose them, state transitions, message hops, tracebacks, heartbeat and liveness internals, internal paths, object reprs |
| `INFO` | technician | the run's story, in plain sentences — and nothing else |
| `WARNING` | technician | degraded, but the run continues: a retry, a discarded settings file, a module that stopped responding |
| `ERROR` | technician | an operation failed. A plain sentence naming *what was being done*, with the raw text appended |
| `CRITICAL` | technician | the run or the bench is in an unknown state; the operator has to fetch someone |

### 2.1 A FAIL is not an error

A step that returns `ResultType.FAIL` logs at **INFO**. A failing measurement is the normal,
expected output of testing a device — making it a WARNING or an ERROR would mean a perfectly
ordinary production unit fills the log with alarms and a real software fault stops standing
out. Only `ResultType.ERROR` — the step itself blew up — produces an `ERROR` line.

---

## 3. How a message is written

- **Sentence case, ending in a full stop.** `Recipe 'x.yml' loaded.` — not `recipe loaded: x.yml`.
  This holds at DEBUG too, so the whole file reads the same way.
- **Names in single quotes**: `'warmup'`, `'thermal_cycle.yml'`, `'read_voltage'`. A name with a
  space in it stays unambiguous, and a step can be grepped for by name.
- **ASCII only in the message text.** Write `+/-` and `->`; no `±`, no arrows, no emoji. The
  Logger pins UTF-8 when it writes precisely because a Windows console is not guaranteed to
  cope, and a `UnicodeEncodeError` inside logging is a bad way to lose a run.
- **Verdicts bare and uppercase**: `PASS`, `FAIL`, `SKIP`, `ERROR`, `DONE`, `STOP` — the
  `ResultType` members, so the log, the CSV and the HTML report all say the same word.
- **`%`-style lazy formatting, never f-strings**: `log.info("Recipe '%s' loaded.", name)`. This
  is what makes the heavy DEBUG and TRACE lines cost nothing at INFO level. `ruff`'s `G004` enforces it.
- **No jargon at INFO and above** — see §1.

---

## 4. Which module is speaking

`LOG_FORMAT` is deliberately **not** changed by this convention. It stays

```
%(asctime)s.%(msecs)03d;%(levelname)s;%(processName)s;%(filename)s:%(funcName)s;%(message)s
```

so `test_logger.py`'s `LOG_LINE` regex keeps working, and the
`%(processName)s` column keeps reading `Core` for the Sequencer and the Report threads — the
open TODO in roadmap §1.5, untouched here.

Identity is carried in the **message text instead**, and only where the line is *about* a
module:

```
DEBUG  CORE module started.            DEBUG  CORE module stopped.
DEBUG  CORE module starting.           DEBUG  CORE entered its main event loop.
DEBUG  CORE module stopping.           DEBUG  CORE left its main event loop.
```

The names are `LAUNCHER`, `LOGGER`, `CORE`, `SEQUENCER`, `REPORT`, `GUI`, `CLI` — uppercase,
exactly these spellings.

`LOGGER` is in the list but its lifecycle lines do not appear in the run log: the Logger
process is the file's only writer and does not log through the queue it reads. The launcher
logs only its end, `Stopping the Logger.` at DEBUG; the Logger's start is not logged. Every
diagnostic of its own goes to
stderr, prefixed `[logger]` — the one place in the framework where a message bypasses all of
this. The two failures the operator should know about are **also** written into the log, at
ERROR, through `Logger.own_log` (the logger `pypts.logger.own`, whose one handler writes
straight through `write_record()`), so the source column reads `log.py:<function>`:

| Line | When |
|---|---|
| `The log could not be continued in '<new>'; it carries on in '<old>': <error>` | a `SwitchLogFile`, `StartRunLog` or `EndRunLog` whose file could not be opened; written into the file it stayed in |
| `An entry could not be written to the log and was skipped: <Type>: <error>` | handling one queue item raised; the Logger carries on with the next |

A record that could not be written to the file at all is reported on stderr only — there is
nowhere else it could go.

**Ordinary event lines carry no prefix** (one exception: the HAL server's own lines, re-logged
as `HAL: <message>`, §6). `Recipe 'x.yml' loaded.` already says what happened;
a `SEQUENCER:` in front of it is noise to the person the line was written for.

### 4.1 The lifecycle phrases are fixed

These six, and no variations on them:

| Phrase | Level | When |
|---|---|---|
| `<NAME> module starting.` | DEBUG | first statement of `start()` |
| `<NAME> module started.` | DEBUG | once the module is up, before the event loop |
| `<NAME> entered its main event loop.` | DEBUG | first statement of the loop method |
| `<NAME> left its main event loop.` | DEBUG | after the loop method returns |
| `<NAME> module stopping.` | DEBUG | first statement of `stop()` |
| `<NAME> module stopped.` | DEBUG | last statement of the module's life |

All six are DEBUG (since 2026-11-03; `started` and `stopped` were INFO before). The operator
sees the application start and stop through the launcher's header and shutdown lines (§5);
which module came up when is developer detail.

Accepted deviations, verified in the code: CORE has no `stop()` and never logs
`CORE module stopping.`; the CLI has no event loop of its own, so it logs neither loop line
nor `CLI module stopping.`; the frontends' shared `HmiClient.stop()` logs
`The frontend is stopping.` at DEBUG (the GUI logs `GUI module stopping.` beside it, in
`on_stop()`); the GUI logs `GUI module starting.` in `GUI.__init__()`, having no `start()`;
the GUI's Qt loop is `app.exec()`, outside its own code, so it logs `GUI entered its main
event loop.` at the end of `__init__()`, before `app.exec()` runs, and `GUI left its main
event loop.` and `GUI module stopped.` in `on_stop()`, before `QApplication.quit` ends the
loop; CORE, the Sequencer and the Report log `left its main event loop.` as the last line
inside their loop method rather than after it returns; `Report.stop()` clears `running` one
line before its `stopping` line; and `LAUNCHER` logs no lifecycle lines at all.

---

## 5. One fact, one INFO line

The module that **owns** a fact logs it at INFO. Every module that merely **receives** the
event afterwards logs one `DEBUG` line instead, so a message's hops through the system are
still traceable at DEBUG without the operator's panel saying the same thing three times.

| Fact | INFO owner | DEBUG hop |
|---|---|---|
| application start, operator and host, run log path | `launcher/startup.py`, through `log.log_run_log_header()` | — |
| shutdown: `Shutting down.`, `pypts is closing at once.` (CRITICAL with the bench warning when a run was open) | `core/core.py` | — |
| shutdown: `Waiting for the running test to stop.` | `sequencer/sequencer.py` | — |
| shutdown: `pypts is restarting.`, `PyPTS has finished.` | `launcher/startup.py` | — |
| why the GUI restarts: `pypts is restarting at the operator's request.`, `pypts is restarting, so the default settings apply.` (`GUI.restart()`; the launcher's `pypts is restarting.` follows) | `gui` | — |
| a second start of PyPTS: `PyPTS is already running: its window was brought to the front.` | `gui` | — |
| a helper program started from the GUI: `The <title> was opened.` (Recipe Creator, Recipe Editor v2, HAL Monitor) | `gui` | — |
| no bench file: `No bench file was found; one was created from the template at <path>.` | `config_handler/bench_config.py` | — |
| recipe unloaded | `core/core.py` | `hmi_client`, `gui` |
| the run log carrying on in a new file (an unload): `Run log continues in <file>`, the header again, `Run log continues from <file>` | `gui` | — |
| a run logged in its own folder: `Run log of recipe '<name>', sequence '<name>'.` first in the run log; `The run's log is <path>` in the session log after it | `sequencer/sequencer.py` | — |
| recipe loaded, sequences available | `core/core.py` | `hmi_client`, `gui` |
| sequence started / finished, each step started / finished | `step/step.py` — the execution layer the Sequencer drives | `core`, `hmi_client`, `gui` |
| the run summary, the unit under test, the operator's stop, pause and resume, the hold beginning / ending / lapsing | `sequencer/sequencer.py` | `core`, `hmi_client`, `gui` |
| an engineering run: `Engineering run: N of M steps left out.`, `Pass N of the engineering run started.`, `Pass N finished: RESULT - counts, T s.`, `The operator asked to end the run.`, `The engineering run is ending: its teardown steps run now.`, `The run ends here: a step that must not fail did.`, `The open engineering run ends before the recipe is unloaded.` | `sequencer/sequencer.py` | `core`, `gui` |
| an engineering run's final teardown: `Sequence '<name>' teardown started: N steps.`, `Sequence '<name>' teardown finished: RESULT - counts, T s.` | `step/step.py` | `core`, `hmi_client`, `gui` |
| engineering mode switched on / off; it stays on while the run is open; the run ends before a recipe is opened or unloaded | `gui` | — |
| operator prompted, operator answered | the `User*` step types | `core`, `hmi_client`, `gui` |
| run folder, report generated | `report/report.py` | `core`, `hmi_client`, `gui`, `cli` |
| operator housekeeping (clearing recents, a settings write, Restore default settings) | `gui`, `config_handler` | — |
| status-bar text (`StatusChanged`) | nobody — it is a UI channel | `hmi_client` only |
| the HAL server: `Started the HAL server.` / `Connected to the HAL server.` (INFO), `The HAL server could not be reached: <reason>` (WARNING); pid, port, bench path, window at DEBUG | `core/hal_link.py` | — |
| a module lost / responding again | `core/core.py` (Sequencer, Report, HMI, Logger); `hmi/hmi_client.py` (CORE: lost only, it has no "responding again" line) | `core`, `hmi_client` (the raw liveness detail) |

This is safe because **the GUI panel reads the log file, not the GUI process's own records**
(`log_tail.py` explains why). A frontend that stops logging an event at INFO does not stop the
operator from seeing it — CORE or the Sequencer already wrote it to the file.

---

## 6. The run's story

What an ordinary run looks like at INFO. This is the target; a line that is not in this shape
is either a bug or a new event that belongs in this table.

```
PyPTS 0.2.2 started in GUI mode.
Started by dzbanan on PCBE12345.
Run log: C:\Users\...\reports\pypts_20260902_141201.log
Recipe 'thermal_cycle.yml' loaded: "Thermal cycle" v1.2, 3 sequences.
Sequences available: 'warmup', 'soak', 'teardown'.
Results will be written to: C:\...\reports\20260902_141233_warmup
Sequence 'warmup' started: 12 steps.
Step 1/12 'power_on' started.
Step 1/12 'power_on' PASS (0.8 s).
Step 3/12 'confirm_led' started.
Waiting for the operator: 'Is the status LED lit?'
The operator answered: 'Yes'.
Step 3/12 'confirm_led' PASS (6.4 s).
Step 4/12 'read_voltage' FAIL (1.1 s).
Step 5/12 'calibrate' SKIP - marked to skip in the recipe.
Sequence 'warmup' finished: FAIL - 10 passed, 1 failed, 1 skipped, 42.3 s.
Run summary: FAIL.
Run summary: 10 passed, 1 failed, 1 skipped of 12 steps in 42.3 s.
Run summary: recipe 'thermal_cycle.yml', sequence 'warmup'.
Report generated: C:\...\20260902_141233_warmup\SN_0042_20260902_141233.html
```

Notes on that shape:

- **Every step gets a `started` line and a result line.** A step that takes thirty seconds
  must not leave the panel silent, and the operator counts progress off `n/total`.
- **Durations** on a step's result line are measured in `Step.run_steps()`, around the
  whole `step.run()` call, and passed to `log_step_outcome()`. That is a separate timing
  from `StepExecuted.duration_s`, measured inside `Step.run()` for the CSV (`StepOutcome`
  carries no duration field), so the two can differ slightly. The sequence duration is wall
  clock, measured in `step.py`'s `run_sequence()`.
- **The run summary is three separate records**, not one multi-line record. Each then carries
  its own timestamp, and `log_tail` does not have to treat the second and third lines as
  traceback continuations.
- **Paths at INFO are only the ones the operator needs**: the run log, the run folder, the
  report. Config directories, cache directories and module search paths are DEBUG.
- **The stream container (`stream_handler/`)** logs through `logging.getLogger(__name__)`,
  because it imports nothing of pypts. Its fixed lines:
  `Stream '<name>' is not recorded: this run has no run folder.` at WARNING, once per run
  (the data is not being saved);
  `Stream '<name>' is closed; samples pushed after close are dropped.` at DEBUG, once per
  stream, not once per push;
  `Stream '<name>' did not close: <error>` at WARNING, when closing a stream failed (the
  other streams are still closed);
  `A new stream session replaces one that was never closed.` at DEBUG, when a session is
  entered while another one was never left; and
  `Stream '<name>' registered after the session closed; not recorded.` at DEBUG, for a
  stream registered after its session was closed (it writes nothing).
- **A step that shows a graph nothing feeds** is logged by the Sequencer (`log`), at WARNING,
  when a step that ran (not SKIP) finishes: `Step '<name>' shows graph '<graph>', but no stream of that name was
  registered.` Once per such step; not logged for a run with no run folder.
- **The HAL server's own log lines** (`pyhal`, a process of its own with its own log file)
  reach this log through `core/hal_link.py`'s log sink: each record is logged on
  `pypts.core.hal_link` **at the level the HAL wrote it at**, as `HAL: <message>` - the one
  prefix this convention allows on an event line, because the line was written by another
  program, and its wording is `pyhal`'s (`src/pyhal/src/pyhal/pyhal.md`), not this file's.
  Since 2026-12-03 the HAL logs at INFO every operation a client calls, every client that
  connects or leaves and what the drivers change (`pyhal.md`, *Logging*), so a run that uses
  devices has one `HAL: Device '<name>': <call> -> <result>` INFO line per device call.

### 6.0a Each run is logged in its own folder

The file the launcher starts - the *session log*, in `paths.reports_dir` - holds startup,
loading, the time between runs and shutdown. Each run is logged in `pypts_<timestamp>.log`
inside its own run folder, next to its CSV and HTML report (`report/report.md`, *File names*): from
`Run log of recipe '…', sequence '…'.` to the three `Run summary:` lines. The session log then
carries on, appended, with `The run's log is <path>`.

### 6.0 Unloading the recipe starts a new file

The operator's Unload (GUI) ends one run log and starts the next, so each file still opens
with the three header lines. The old file ends, and the new one begins:

```
Recipe "Thermal cycle" unloaded.
Run log continues in pypts_20260902_150412.log
--- new file ---
PyPTS 0.2.2 started in GUI mode.
Started by dzbanan on PCBE12345.
Run log: C:\Users\...\reports\pypts_20260902_150412.log
Run log continues from pypts_20260902_141201.log
```

The header is the startup header word for word (`log.log_run_log_header()`), even though
nothing restarted; the `continues from` line right under it says why it is there. Lines
other processes wrote at the moment of the switch land in whichever file the queue order
puts them in — the cut is clean for the GUI's own lines, not across processes.

### 6.1 The reason on a FAIL line

A `FAIL` line says **which check failed, what was measured, what was expected, and the inputs
and outputs around it** — the four things a technician needs to tell a bad unit from a bad test
setup without opening the report:

```
Step 4/12 'read_voltage' FAIL (1.1 s) - voltage = 4.2, expected between 4.9 and 5.1;
    inputs: channel = 1; outputs: voltage = 4.2, temperature = 31.5.
Step 5/12 'check_led'    FAIL (0.3 s) - led_on = False, expected a pass; outputs: led_on = False.
Step 6/12 'check_serial' FAIL (0.1 s) - serial = 'ABC ', expected 'XYZ'; outputs: serial = 'ABC '.
```

Built by `build_fail_reason()` in `step/step.py` from the failing checks
`process_outputs()` collected, and written to `StepResult.error_info` — the field
`set_skip()` already used for the same purpose. So one sentence reaches the log, the step
table's tooltip, the CLI's step line and the report's CSV, rather than four places inventing
four wordings.

Three rules it follows:

- **Strings are quoted, everything else is not.** `'ABC '` and `'ABC'` are a support call
  apart and identical unquoted; `4.2` is what the technician measured and what they should
  read.
- **A value is truncated at `MAX_VALUE_CHARS` (80).** A step may return 40 kB, and neither a
  log line, a tooltip nor a CSV cell is improved by carrying it.
- **A reason appears only on `FAIL`.** One failing check fails the step, so every sentence in
  the list explains the verdict it is printed beside.

An `ERROR` verdict is different: the operator's line carries `error_summary`, built by
`exception_headline()` — the exception type and message on one line,
`TimeoutError: the instrument did not answer` — while `error_info` keeps the full traceback,
which stays at DEBUG.

---

## 7. Errors

`utilities/error_handling.py` writes nothing itself in the normal path: it sends a
`ModuleError` to CORE (the one exception is its no-outbox fallback, which writes the records
itself because there is nobody to send them to). CORE writes the records — two or three for
one failure (`core/core.md` → *Error reporting*):

```
ERROR  A problem occurred in the test engine: [WinError 2] The system cannot find the file specified.
DEBUG  Reported by 'pypts.sequencer.sequencer' in 'Sequencer.run_sequence' (FileNotFoundError), severity ERROR.
DEBUG  Traceback for the failure in 'Sequencer.run_sequence':
       Traceback (most recent call last):
         ...
```

A step that could not run gets its ERROR line from `step/step.py` instead:

```
ERROR  Step 4/12 'read_voltage' could not run (1.1 s): FileNotFoundError: [WinError 2] The system cannot find the file specified.
```

The operator's line is a generic frame — *what was being done* — with the failure's own text
appended. The technician always learns **what** failed, even when **why** stays technical.
There is deliberately no table mapping exception types to friendly sentences: it would have to
be maintained forever and would still miss the case in front of you.

The traceback never appears above DEBUG. A Python traceback in the operator's panel tells them
nothing and hides the line that did.

The §1.11 split still holds and is unchanged by any of this: `@catch_and_report_errors()`
reports and continues, `@report_and_reraise()` reports and re-raises, `report_error()` and
`report_problem()` are for a failure the method recognised.

### 7.1 Liveness

The whole heartbeat vocabulary is **DEBUG** — the word "heartbeat" never appears at INFO or
above. It is an internal health mechanism and the operator cannot act on it.

The single exception is a module that is actually lost, because otherwise the application goes
quiet with nothing in the panel to explain it:

```
WARNING  The operator interface has stopped responding.
INFO     The operator interface is responding again.
```

Plain language, no mechanism, no numbers. The source, the age of the last beat and the timeout
value go on the DEBUG line beside it. The HMI says the same of CORE, as
`WARNING  The engine has stopped responding.`

A module that stays silent past `HEARTBEAT_FATAL_S` ends the session, and that is said too:

```
CRITICAL A problem occurred in the operator interface: It stopped responding for 16 seconds, so pypts is closing.
ERROR    The engine has stopped responding, so pypts is closing.
```

The first is CORE's (`Core.end_run_for_silent_module()`, through `handle_module_error()`,
with the bench warning appended when a run is open); the second is the HMI's, when CORE is
the one gone. **Deviation:** CORE's line carries a number, the seconds of silence, against the
"no numbers" rule above. Its DEBUG lines (`Heartbeat fatal for module: <name>`, the silence
and the limit) carry the rest.

---

## 8. DEBUG — heavy near-tracing

DEBUG is meant to be nearly a trace of execution: arguments and return values of every
non-trivial function, per-iteration lines in loops that mean something, every branch decision
together with the value that decided it, every state transition, every caught exception with
its traceback, and the receiver hop lines of §5.

**Except on hot paths, which are excluded.** These are the ones that run on a timer or once per
poll iteration:

- a module's event-loop poll when it found nothing,
- the GUI's 200 ms log-tail timer,
- Qt paint and repaint,
- per-beat heartbeat emission.

The log-tail exclusion is not style, it is a feedback loop: that timer reads the very file the
process is writing to. Everything those paths actually *decide* is still logged; only the empty
ticks are not.

**The cost is real.** A TRACE run produces a six-figure line count, because `QueueWrapper`
traces every message twice — once sent, once received (roadmap §1.2), and `config.ini` ships
TRACE for the duration of the refactor (§1.6). DEBUG leaves the message trace out; heavy
tracing multiplies what is left. That is the accepted price of being able to reconstruct a run from its log.

**Other people's libraries are not traced.** `init_logging()` sets every logger in
`QUIET_LIBRARIES` (`logger/log.py`: paramiko, matplotlib, PIL) to `QUIET_LIBRARY_LEVEL`,
WARNING, whatever level the run has: their DEBUG chatter (matplotlib's font search, paramiko's
transport) says nothing about the run. A library that floods the log goes on that list. In
the HAL's driver processes, `pyhal` does the same for paramiko on its own (`pyhal.md` →
*Logging*).

---

## 9. Where this is enforced

Nothing checks the wording automatically. `ruff`'s `G004` catches an f-string in a log call and
that is the only mechanical guard there is. The rest is this file, and reading it before adding
a log line.

Tests that assert on log text (`test_config_handler.py` does, in about twenty places) pin the
wording of the lines they cover. Changing one of those lines means changing its test in the
same commit — which is the intended friction.

---

## 10. The module itself

One process, the **Logger**, holds the only open handle of the log file and is its single
writer. Every other process and thread puts `logging.LogRecord`s on one shared queue (a
`QueueHandler` on the root logger); the Logger drains it.

| File | Holds |
|---|---|
| `levels.py` | `TRACE = 5`, registered with `logging.addLevelName()` on import. Imports nothing of pypts, because `messages/queue_wrapper.py` needs the level and cannot import `log.py` |
| `log.py` | the per-process setup, the helpers below, `logger_main()` and the `Logger` class |

Constants: `DEFAULT_LOG_LEVEL` (`logging.INFO` - the fallback of `init_logging()` and
`parse_log_level()`; the level a run actually uses comes from `[logging] level` or
`--log-level`, shipped `TRACE`), `LOG_FORMAT` (§4), `DATE_FORMAT` (`%Y-%m-%d %H:%M:%S`),
`QUIET_LIBRARIES` / `QUIET_LIBRARY_LEVEL` (§8), `OWN_LOG_NAME` (`pypts.logger.own`, §4),
`CONTROL_MESSAGES` (the members of `LoggerControl`).

Functions every process uses:

- `init_logging(log_queue=None, level=DEFAULT_LOG_LEVEL, log_file_path=None)` — once per
  process entry point (never on a thread). Sets the root level and the quiet libraries,
  replaces the root's handlers: a `QueueHandler` on `log_queue`, or, with no queue
  (standalone tools, tests), a stdout handler. Remembers `log_file_path` for `get_log_path()`.
- `get_log_path()` — the session log this process was given, or `None`. For reading only.
- `switch_log_file(path)` — the GUI's unload (§6.0): queues `SwitchLogFile` and names the
  new file in `get_log_path()` at once.
- `start_run_log(path)` / `end_run_log()` — the Sequencer's run log (§6.0a): queue
  `StartRunLog` / `EndRunLog`; `get_log_path()` keeps naming the session log.
  All three return `False` and change nothing where there is no Logger process.
- `log_run_log_header(mode, path)` — the three header lines (§6), `stacklevel=2` so they name
  the caller; `describe_operator()` gives its user name, or `an unknown user`.
- `set_stdout_logging_enabled(enabled)` — sends `SetStdoutEnabled`, or, standalone, mutes or
  unmutes the console handler. The launcher starts the Logger with the echo **off** in every
  mode (`startup.py`); the CLI and headless modes print their own console output.
- `parse_log_level(name, default)`, `build_formatter()`.

The Logger (`logger_main()` → `Logger.start()`):

- Ignores Ctrl+C (`ignore_keyboard_interrupt()`): only `StopLogger` ends it.
- Each item off the queue is a control message (`CONTROL_MESSAGES`, handled in a `match`
  closed with `unhandled()`) or a record, written to the file and, if the echo is on, to
  stdout. A failure on one item goes to stderr and `own_log` (§4); the next item is served.
- `SwitchLogFile` — carry on in the new file. Opened before the old one is closed: if it
  cannot be opened, the Logger stays where it was and says so (§4). **During a run log** it
  does not switch: it only replaces the remembered session path, so the run ends where it
  began and `EndRunLog` returns to the new session file.
- `StartRunLog` — remember the session log and carry on in the run log. A second one without
  an `EndRunLog` keeps the *first* session path, so the end still returns to the session log.
- `EndRunLog` — back to the remembered session log, appending; nothing if none is remembered.
- `StopLogger` — leave the loop, then `drain()` what is still queued (0.2 s wait per item).
  The drain skips control messages, so a late `StopLogger` or switch cannot cut it short.
- **Heartbeats to CORE** (`LoggerToCore`, built by the launcher): the queue wait is bounded by
  `DEFAULT_INTERVAL_S`, so a quiet queue still beats. CORE watches the Logger like the other
  modules (§7.1) but never stops it: the launcher does, after CORE has gone.
