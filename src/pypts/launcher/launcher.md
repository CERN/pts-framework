<!--
SPDX-FileCopyrightText: 2026 CERN <home.cern>

SPDX-License-Identifier: CC-BY-SA-4.0
-->

# launcher — the thin supervisor

`startup.py` is the only file. Entry point: `startup.main()`, reached as `python -m pypts`
or as the `pypts` command (`[project.scripts]` in `pyproject.toml`, created by pip on install).
Either way `restart_pypts()` replays the same command line: for the `pypts` command,
`sys.orig_argv[1:]` begins with the script itself.

## What it owns

- **Process tree** — starts the Logger, CORE, and (in GUI mode) the GUI as separate
  processes. In CLI mode the CLI runs in the launcher's own process. The HAL server is not
  the launcher's: CORE connects to it or starts it, detached (`core/core.md` → *The HAL
  link*). A CORE the launcher has to terminate sends the HAL nothing, so a HAL it started
  keeps running, its devices as they are (`python -m pyhal --stop` stops it).
- **Queue construction** — builds the HMI↔CORE link, the Logger queue, and the Logger's
  heartbeat link to CORE (`from_logger`, `LoggerToCore`, kept on the `Engine`) — the three
  that cross a process boundary. Passes them into child processes as constructor arguments:
  `logger_main(..., from_logger)` sends on it, `core_main(..., from_logger)` watches it.
- **Logging set-up** — `start_engine()` decides the run log's path once, starts the Logger
  with console echo **off** in every mode (the CLI and headless modes print their own
  console output), calls `init_logging()`, then `config.replay_bootstrap_log()` and
  `log_run_log_header(mode, log_file_path)`, the run log's first lines. The level is
  `--log-level` if given, else `[logging] level`; a configured name it does not know falls
  back to the default level with a WARNING.
- **Config bootstrap** — runs `ConfigHandler.bootstrap()` before spawning anything.
  Shows a notice when the config was created (information) or discarded (warning): a popup in GUI mode — falling back to a
  console banner when the message box cannot open — and a console banner in every other
  mode (cli, api, headless).
- **Bench notice** — after logging is up, `start_engine()` calls `show_bench_notice(mode)`:
  a popup (GUI) or console banner titled "pypts bench file discarded" when `bench_config()`
  returned `BenchOutcome.DISCARDED`. A created or loaded bench file shows nothing.
- **Spawn pinning** — pins `multiprocessing.set_start_method("spawn")` as the first
  statement of `start_engine()`, before the first `Queue()` — every path, headless included
  (via `Pts`), goes through it. This makes Linux behave like Windows and avoids the Qt fork
  hazard (plan 005).
- **Shutdown** — once the frontend has ended, `stop_core()` sends `HmiStopped` +
  `ShutdownRequested(immediate=True)` to CORE: the crash close, since whatever CORE is still
  doing has lost its frontend (GUI crashed or killed, Ctrl+C in the launcher's console). After
  an orderly close every module has already stopped and the request changes nothing. Then it
  joins up to `CORE_SHUTDOWN_TIMEOUT_S` (30.0 s) and terminates a CORE still alive, with a
  WARNING. `stop_engine()` then logs that PyPTS has finished, sends `StopLogger`, joins the
  Logger up to `LOGGER_SHUTDOWN_TIMEOUT_S` and terminates it if it is still alive.

- **PySide6 check** — in GUI mode, before anything is created, `main()` imports
  `pypts.hmi.gui.gui`; if that raises `ImportError` it prints why on stderr (suggesting
  `--mode cli`) and exits 1. The launcher itself never imports Qt otherwise (`run_gui()`
  imports `gui_main` inside the function).
- **One GUI per user** — in GUI mode, after the PySide6 check and before `start_engine()`,
  `main()` calls `pypts.hmi.gui.single_instance.show_running_instance()`. A PyPTS GUI already
  running for this user is asked to bring its window forward, the launcher prints
  "PyPTS is already running: its window was brought to the front." and exits 0 with nothing
  started. CLI, headless and `pypts.api` are not checked (`hmi/gui/gui.md` §21).

## The engine half, shared with `pypts.api`

`main()` is argument parsing plus three functions, which `pypts.api` calls too - so the API
starts exactly what `python -m pypts` starts:

| Function | Does |
|----------|------|
| `start_engine(mode, log_level_name=None)` | pins spawn, bootstraps config, starts the Logger, `init_logging()`, starts CORE; returns an `Engine`. Stops what it started if it fails once the Logger is up. `mode` is `gui` / `cli` / `api` / `headless`. |
| `run_gui(engine, recipe_path=None, start=False, sequence_name=None)` | spawns the GUI process and joins it. The last three are for `pypts.api.open_gui()`. Returns True if the GUI exited with `RESTART_EXIT_CODE`; `main()` acts on it, the API ignores it. |
| `stop_engine(engine)` | `stop_core()`, then `StopLogger` and the Logger join (terminated after `LOGGER_SHUTDOWN_TIMEOUT_S`). |

`Engine` (a dataclass) is one running session without its frontend: `mode`, `log_queue`,
`log_level`, `log_file_path`, `logger_process`, `logger_control` (the Logger queue as
`QueueWrapper[LoggerControl]`), `from_logger`, `to_core` and `to_hmi` (the two HMI links), and
`core_process` (None until CORE is started).

## Process topology

```
launcher (main process)
  ├── Logger process    (logger_main)
  ├── CORE process      (core_main)
  │     ├── Sequencer thread
  │     └── Report thread
  └── GUI process       (gui_main)     — GUI mode only
      (CLI runs in launcher process)   — CLI mode
```

## Key constants

| Name | Value | Meaning |
|------|-------|---------|
| `CORE_SHUTDOWN_TIMEOUT_S` | 30.0 s | Join timeout after the crash-close request before CORE is terminated; the last resort for a wedged CORE, which has no deadline of its own |
| `LOGGER_SHUTDOWN_TIMEOUT_S` | 5.0 s | Logger drain budget |

## Rules

- Must stay **the simplest component**. If something can be done in a child, do it there.
- `stop_core()` works only on its two arguments — no global state.

## Arguments

`--mode gui|cli|headless` (default `gui`), `--log-level TRACE|DEBUG|INFO|WARNING|ERROR|CRITICAL`
(overrides `[logging] level` for this start), and for headless mode only `--recipe`
(required) and `--sequence` (default: the recipe's main sequence). `--recipe` or `--sequence`
with any other mode is a usage error. The parser is `ArgumentParser`,
which exits with `USAGE_EXIT_CODE` (3) on a bad command line instead of argparse's 2, because
headless mode uses 2 for a run that ended in ERROR/STOP.

## Restart

The GUI can ask for pypts to be started again: from File → Restart, so a hand-edited
`config.ini` takes effect, and after Settings → Advanced → Restore default settings had CORE
rewrite `config.ini` with the template defaults, so they take effect (`hmi/gui/gui.md` §10a). It asks by
shutting down the ordinary way and exiting with `RESTART_EXIT_CODE` (75, in
`utilities/common.py` - the launcher must not import Qt, the GUI must not import the launcher).

`run_gui()` returns True for that exit code. `main()` logs "pypts is restarting.", lets
`stop_engine()` finish - CORE, the Logger, the run log all closed - and only then calls
`restart_pypts()` (which prints, not logs, that it restarts — the Logger has stopped):
`subprocess.call([sys.executable, *sys.orig_argv[1:]])`, the same command
line in a fresh process, so everything read once at start (the log level, the window, the
logging set-up) is read again from the file. A HAL the old CORE started was sent `shutdown` by its close, so the new CORE starts a
fresh one, which reads `bench.ini` again; a HAL that was already running is kept. It **waits** for the new pypts and exits with its code, because a console window that was
opened just for this process closes when it ends and would take the new one with it; each
restart therefore leaves one idle launcher underneath. The same command line means the same
flags.

## Headless mode

`main()` hands over to `pypts.api.headless.headless_main()` and exits with its return code.
The launcher starts no engine itself in this mode - `Pts` does. The import is inside the
branch because `pypts.api` imports this module. Context: `api/api.md`.

## CLI mode

The CLI (`hmi/cli/cli.py`) runs in the launcher process, not as a subprocess. It calls
`wait_until_stopped()` after the user types `exit`, which polls until CORE's `StopHmi`
arrives, with no deadline. Ctrl+C is the crash close and does not wait (`hmi/hmi.md`, *CLI*).
