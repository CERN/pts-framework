# CLAUDE.md

## Prime rule — certainty before action

**Never proceed unless you are ~95% certain.** If you are less certain about anything — the
intent of a request, which module owns a behaviour, which of two designs is wanted, whether a
file may be touched — **stop and ask.** Asking is always cheaper than a wrong implementation.

- Read the relevant code and its context file before proposing or writing anything.
- Never guess an API, a message name, a field, or a behaviour — verify it in the source.
- If a task is underspecified, list the concrete options and ask which one to take.
- Do not silently widen scope. One task at a time, as orchestrated by the user.
- State assumptions explicitly. Report honestly: untested, unfinished or skipped — say so.

## What this project is

**PyPTS / `pts-framework`** — a CERN Python test-automation framework. It runs YAML "recipes"
(sequences of steps) against hardware and produces CSV + HTML reports. Import name `pypts`,
distribution `pts-framework`, Python ≥ 3.11, LGPL-2.1-or-later, REUSE compliant.

`reuse.toml` is the authority on licence headers. Among others it covers `src/pypts/**/*.py`,
`src/pyhal/**/*.py`, `src/pyrade_xy_graph/**/*.py`, `tests/**/*.py`, `docs/**/*.rst` and
`docs/**/*.md`, so new files there need no inline SPDX header. Anything outside its globs does —
typically `resources/**` and `docs/**/*.html` (`CC-BY-SA-4.0`).

## Where things are documented

| Document | Owns |
|---|---|
| `docs/Usage_manuals/pypts_implementation_status.html` | **Status** — single source of truth. Read before planning. |
| `docs/Usage_manuals/quick_start.html` | One-page quick start: developer setup and rules / test author's recipe, test code, run, results. |
| `docs/Usage_manuals/usage_manual.html` | Everything a user sees, types or gets back: modes, options, exit codes, GUI, files, helper tools. |
| `docs/Usage_manuals/recipe_guide.html` | The recipe format: step types, inputs/outputs, verificator gaps. |
| `docs/Usage_manuals/how_to_write_a_driver.html` / `.md` | Writing a HAL driver: the walkthrough, and its AI-model context. |
| `docs/Usage_manuals/migration_instructions.html` | Migrating from the old engine. |
| `src/pypts/<module>/<module>.md` | How a module works: files, rules, decisions, how to extend, known gaps. |
| `TODO.txt` (root) | The user's task inbox for Claude. Mark items `[x]` with a note; never delete. |

Module context files — **read before touching the module**:

| Module | Context file |
|---|---|
| `api/` | `api/api.md` |
| `config_handler/` | `config_handler/config_handler.md` |
| `core/` | `core/core.md` |
| `src/pyhal/` (outside `src/pypts/`) | `src/pyhal/src/pyhal/pyhal.md` |
| `hmi/` (shared client, CLI) | `hmi/hmi.md` |
| `hmi/gui/` | `hmi/gui/gui.md` |
| `launcher/` | `launcher/launcher.md` |
| `logger/` | `logger/logging_rules.md` |
| `messages/` | `messages/messages.md` |
| `recipe/` | `recipe/recipe.md` |
| `report/` | `report/report.md` |
| `sequencer/` | `sequencer/sequencer.md` |
| `step/` | `step/step.md` |
| `stream_handler/` | `stream_handler/stream_handler.md` |
| `utilities/` | `utilities/utilities.md` |
| `helper_applications/recipe_creator/` | `helper_applications/recipe_creator/recipe_creator.md` |
| `helper_applications/recipe_editor/` | `helper_applications/recipe_editor/recipe_editor.md` |

## Documentation moves with the code — non-negotiable

A wrong context file misleads every future change; drift is a bug. **A change is not done
until the documents above describe the code as it now is, in the same change** — any added,
changed, renamed or removed file, class, public function, constant, setting, CLI option,
message, field, route, behaviour, log line, or implemented-vs-stub status.

- Write what the code does, verified in the source — never what was planned, never from memory.
  Every identifier and file a document names must exist.
- Delete what is no longer true; no stale sentence beside a corrected one.
- A routing change touches `core/core.md` **and** `messages/messages.md`.
- A recipe-format change touches `docs/Usage_manuals/recipe_guide.html` by hand (the verificator follows the
  schema automatically — sync rule in `recipe_creator.md`).
- New work items go into the roadmap as TODOs, not into code comments.
- Drift you were not asked to fix: say so in your report, ask before a large fix.

## Generated HTML documents

Ephemeral generated HTML goes in **`resources/internal_reports/`** — nowhere else. One
self-contained file: inline CSS, no external assets, light and dark palettes, inline SPDX
header (`CC-BY-SA-4.0`). Open a **newly created** one with `Invoke-Item <path>` as the last
step and say where it is; do not open one you only edited.

## Architecture in one screen

```
src/pypts/
  launcher/      entry point (python -m pypts, the pypts command): pins spawn, parses args, spawns Logger + CORE + GUI (the CLI runs in the launcher's process)
  core/          mediator: routes every link, runs Sequencer + Report as threads, heartbeats, shutdown;
                 hal_link.py connects to (or starts) the HAL server at startup and closes it
  sequencer/     event loop; run_sequence() starts execute_sequence() on a worker thread
  recipe/        recipe data layer: parser, schema (Pydantic models), validation
  step/          step types (PythonModule, UserInteraction, UserWrite, UserLoading, Wait, Sequence;
                 indexed values expanded at load time), Runtime seams, step.run_sequence()
  report/        CSV (incremental) + HTML, named <board id>_<start time>, one folder per run
  hmi/           hmi_client.py (protocol half every frontend shares), cli/, gui/ (PySide6)
  api/           Pts (headless engine driven from code), open_gui(), headless mode
  messages/      typed message dataclasses, one module per link, QueueWrapper
  config_handler/ per-user config.ini and bench.ini (the bench's devices); stateless: every
                 ConfigHandler() reads the file afresh; only CORE writes at runtime (a rule)
  logger/        Logger process: the single run-log writer
  utilities/     error handling, heartbeats, local storage, recent recipes
  stream_handler/   the stream container: named (x, y) streams the test code pushes, one CSV each
  helper_applications/  recipe_creator (incl. verificator), recipe_editor (v2)
src/pyhal/           hardware layer, a package of its own (never imports pypts): run_hal.py (its
                     launcher) and src/pyhal/ (the package): the standalone HAL server (python -m
                     pyhal, TCP on localhost), its client, the monitor window; devices by logical
                     name, one driver process each, SSH driver; context file pyhal.md
src/pyrade_xy_graph/  copied plot package (CERN), later a dependency; deviations: DEVIATIONS.md
resources/recipes/   one folder of demos per step type (<type>step_recipes/, HAL_recipes/,
                     stepimage_recipes/, stepgraph_recipes/), showcase_recipes/ (all of them:
                     automated, full), common/ (the test code they share), Old_recipes/
                     (historical, the old engine's format — they do not load)
```

**Processes:** CORE (with Sequencer + Report threads), the HMI frontend, and the Logger. The
HAL server is a standalone process CORE connects to at startup, or starts (with its monitor
window when `[hal] show_window` is on) and then stops at close; it outlives a PyPTS that is
killed, and it holds one driver process per opened device (Pipe-connected). Its TCP link is
outside the message layer: test code calls `pyhal` directly; tests turn it off with
`PYPTS_HAL=off` (`tests/conftest.py`). Of the message links, HMI↔CORE and the Logger's heartbeat to CORE (`LoggerToCore`) cross a
process boundary, so everything on them must stay **pickle-safe** — no queues, Qt objects or device handles. A thread entry point never calls
`init_logging()`.

**Messaging:** modules never call each other or touch queues — everything goes through CORE,
except log records, which go straight to the Logger. Each link is a module
`messages/<a>_<b>_communication.py` with a union type per direction, plus
`to_logger_communication.py` and the shared modules; `QueueWrapper` traces every
`send()`/`receive()` at TRACE (visible with `--log-level TRACE`). Every handler is a `match`
closed with `unhandled()`. To
add a message: declare the dataclass and add it to the union, then add a `case` in the
recipient's handler (`mypy` and `test_messages.py` catch the gap). Catalogue:
`messages/messages.md`.

**Errors:** `@catch_and_report_errors()` reports and continues (event loops);
`@report_and_reraise()` reports and re-raises (step layer); `report_error()` /
`report_problem()` for recognised failures. Details: `utilities/utilities.md`.

## Running

```bash
python -m pypts                       # GUI (default)
python -m pypts --mode cli            # CLI
python -m pypts --mode headless --recipe x.yml [--sequence Name]   # exit codes: api/api.md
python -m pypts --log-level TRACE     # the full message trace (TRACE is the shipped default)
python run_pypts.py / run_recipe_creator.py / run_recipe_editor.py   # same, with src and src/pyhal/src on the path
python src/pyhal/run_hal.py [--bench FILE]   # start a HAL with its monitor window on FILE (default: PyPTS's bench.ini), or open the monitor on a running one; closing the window leaves the HAL running
python -m pyhal --stop                # stop a running HAL (--close-all: close its devices, leave it running)
```

`pypts` (`[project.scripts]` in `pyproject.toml`) is the same entry point as `python -m pypts`.
Dev setup: `.venv` with `pip install -e ".[dev,hardware]"`, activated. Setup for both
developers and test authors: `docs/Usage_manuals/quick_start.html`.

Config: `%LOCALAPPDATA%\pypts\config.ini` / `~/.config/pypts/config.ini`, with `bench.ini`
beside it — the bench's devices, one bare `[name]` section each, read once per start. **Never change
`CONFIG_VERSION` on your own** — only when a change adds something mandatory, and ask if
unsure (rules in `config_handler/config_handler.md`).

## Quality gates

A change is done only when both pass:

1. **Tests** —

```bash
pytest tests          # unit_tests/ + functional_tests/ + quality_tests/
```

`tests/quality_tests/` runs `ruff check src tests` (config in `[tool.ruff]`, line length 100)
and `mypy` (scope in `[tool.mypy]`) as tests; CI has no separate lint or type-check job.
`test_pyhal_independence.py` there fails on any `pypts` import inside `src/pyhal/` (the package
and its launcher).

2. **Documentation check** — re-read every document your change touches against the final
   code, and say in your report which ones you updated, or why none needed it.

A `# noqa:` must name a rule the config enables, with the reason on the same line.

## Code style

**Old-school, plain, readable Python. Shortest is not clearest.** An `if`/`else` over a
conditional expression, a named local over a clever one-liner (that is why `SIM108` is off).

- Logging is `%`-style, never f-strings (`G004`). `logger/logging_rules.md` is the authority on
  wording and levels: **INFO and above for the technician, everything developer-facing DEBUG**;
  the lifecycle phrases there are fixed.
- **Load-bearing — do not simplify away:** `match`/`case` closed with `unhandled()`, link union
  types, `Never`/`NoReturn`, `QueueWrapper[Msg]`. Changing them is a design conversation.
- Match existing conventions; prefer small, reviewable changes.
- **Never `git checkout` a file to undo an experiment** — it takes uncommitted work with it.
