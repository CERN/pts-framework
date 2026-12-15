<!--
SPDX-FileCopyrightText: 2025 CERN <home.cern>

SPDX-License-Identifier: CC-BY-SA-4.0
-->

# The GUI — how the old one worked, and how the new one maps onto it

The context file for `src/pypts/hmi/gui/`. It records how the old GUI
(the old engine's `gui.py`, 868 lines, plus `event_proxy.py`, `pts.py`, `startup.py`,
`thread_context.py`, `__main__.py` — the `old_code/` reference copy has since been
removed; history in git) actually worked — its screen, its pipeline,
its threading rules — and how each part maps onto the new architecture, so the
new GUI reproduces the *principle* without inheriting the implementation.
Read this before touching the module; the roadmap stays the authority on
status and plan (GUI-to-spec is Phase 3; the basic recipe-execution GUI is
groundwork laid before it).

Status of the code beside this file: **the operator screen has visual parity
with the master-branch GIF reference.** `gui.py` is the assembler;
`PtsMainWindow(QMainWindow)` owns the native menu bar, `QToolBar`, left/right
`QSplitter` (the left pane under Run | Summary tabs), and `QStatusBar`. Panel
contents: `top_bar.py` (`TopBarContent(QToolBar)` — SVG icons, state setters),
`view_tabs.py` (`ViewTabBar` — the Run | Summary tabs, §14),
`step_table.py` (Run tab), `summary_panel.py` / `run_record.py` (Summary tab),
`center_view.py` (`CenterContent` — the one `InteractionPanel` + `LogPanel` and the log's
header row with its level filter and warning/error icon, §8a), `log_panel.py` (`LogPanel`),
`run_display.py` / `run_header.py` (`RunDisplay` — which picture the right column shows
during a run — and `RunHeader`, the step card on top of it, §18),
`log_tail.py` / `log_follower.py` (what fills that panel — §8), `line_tail.py` (the
whole-line reading `LogTail` is built on), `stream_reader.py` (Qt-free reader of a stream CSV, §8),
`stream_graph.py` (`StreamGraph` — the XY graph widget, §20),
`run_state.py` (`RunState` — where the run is, one owner, §13),
`run_progress.py` (`RunProgress` — the progress bar across the top of the right-hand pane, §15),
`single_instance.py` (`InstanceServer` / `show_running_instance()` — one window per user, §21),
`interaction_panel.py` (`InteractionPanel` — the step card, the picture area and the three
question pages, §7, §18), `settings_dialog.py` (`SettingsDialog`, §10c),
`step_yaml_popup.py` / `yaml_highlighter.py` (the YAML panel and its colours, §12), and
`gui_theme.py` — `configured_theme()` (the `[gui] theme` reading the Recipe Creator shares,
§10c), `detect_system_dark_mode()` and `install_system_theme_sync()` (the OS scheme and its
live sync, used for `system`; also by the Recipe Creator and the Recipe Editor v2).
Styling: `palette.py` — **every colour the GUI uses, and the only file allowed a
hex literal** (§10) — plus `styles.py` (the light/dark QSS built from those
tokens) and `resources.py` (logo, end-of-run logo and "No image available" loaders). The vendored scaffold in `scaffold/` is no longer used by the
main window (§6 below). The protocol half, `hmi/hmi_client.py`, is complete and
shared with the CLI. Roadmap §1.15, §1.20, §1.21 record the rework.

---

## 1. What the old GUI looked like

One `QWidget` (`MainWindow`, "PTS", 1600×1000), a menu bar, a toolbar, and two
halves side by side:

```
┌─ menubar: File (Open Recipe, Exit) · Edit (Recipe Editor, v2) · View · About ──┐
├─ toolbar: [Open] [Start] [Stop]  (16px icons, text under icon) ──────────────┤
├──────────────────────────────────────┬───────────────────────────────────────┤
│ LEFT half                            │ RIGHT half                            │
│                                      │                                       │
│ recipe_label (QLabel)                │ picture_box (QLabel, ≥800×600)        │
│   "Running <name>...\n<description>" │   CERN logo, or the image a           │
│                                      │   UserInteraction step sent           │
│ step_list (QTableWidget, ≤800 wide)  │                                       │
│   3 columns:                         │ message_box (QLabel)                  │
│   Step name │ Description │ Result   │   the interaction step's question     │
│   250px bold│ 350px pt10  │ stretch  │                                       │
│                                      │ button_list_layout (QHBoxLayout)      │
│ result_list (QTreeView, ≤800×200)    │   one QPushButton per interaction     │
│   final hierarchical results         │   option, created and destroyed       │
│   (StepResultModel)                  │   per question                        │
│                                      │                                       │
│                                      │ log_text_box (QPlainTextEdit, ro,     │
│                                      │   Courier 8, whitesmoke) - live log   │
└──────────────────────────────────────┴───────────────────────────────────────┘
```

The five things an operator does with it, in order of importance: **open a
recipe, start it, watch the step table fill with results, answer the questions
a step asks, stop it.** Everything else (menus to the wiki, the recipe-creator
launcher, the serial-port dialog) hangs off those.

## 2. The old pipeline, end to end

Two threads of one process, joined by two queues and a Qt signal layer:

```
GUI thread (Qt)                          engine thread(s)
────────────────                         ────────────────
MainWindow ──("LOAD", path)──► q_in ───► command_handler_loop (pts.py)
           ──("START",)─────►                 │ LOAD: build Runtime + Recipe,
           ──("STOP",)──────►                 │       send post_load_recipe
           ──("EXIT",)──────►                 │ START: Recipe.run on a new
                                              │        daemon thread
                                              ▼
                                        Recipe.run / Step.run
                                              │ runtime.send_event(name, *data)
                                              ▼
MainWindow slots ◄── Qt signals ◄── RecipeEventProxy ◄── event_queue
(update_sequence,      (dict            (QThread; blocking      (SimpleQueue)
 update_step_result,    payloads)        get(), builds a
 show_message, ...)                      ViewModel dict,
                                         emit by name)
```

- **Commands down** were bare tuples on a plain `Queue` (`q_in`):
  `("LOAD", path)`, `("START",)`, `("STOP",)`, `("EXIT",)`. No types, no
  acknowledgements; `START` always ran `"Main"` (the sequence name was
  hardcoded in `pts.py:144`).
- **Events up** were `(event_name, data_tuple)` on a `SimpleQueue`. The
  `RecipeEventProxy` (a `QObject` moved to its own `QThread` by
  `Runtime.setup()`, `recipe.py:183-211`) blocked on `get()`, transformed each
  event into a **ViewModel dict**, and emitted the signal named
  `<event_name>_signal`. That is the thread boundary: engine threads never
  touch widgets, the GUI thread never touches the engine — the proxy's
  signal/slot hop marshals everything onto the Qt thread.
- The proxy also did **presentation policy**, not just transport: it computed
  the result colors, resolved image paths, and *suppressed* `pre_run_step` /
  `post_run_step` for `SequenceStep` (a nested sequence is not a row in the
  table).

### The nine signals and their slots

| Event (signal) | ViewModel payload | MainWindow slot | What the slot does |
|---|---|---|---|
| `post_load_recipe` | `{recipe_name, recipe_version}` | `handle_post_load_recipe` | log only ("Recipe 'X' (v1.0) loaded.") |
| `pre_run_recipe` | `{recipe_name, recipe_description}` | `update_recipe_name` | recipe_label + window title "PTS: <name>" |
| `get_serial_number` | `{response_q}` | `get_serial_number` | modal `QInputDialog`, retries empty input 3×, puts the text (or "CANCELLED") on the live queue |
| `pre_run_sequence` | `{sequence}` (the live `Sequence` object) | `update_sequence` | **populates the step table**: one row per step — name (bold, `step.id` stored in `UserRole`), description, Result="Pending" |
| `pre_run_step` | `{step_uuid, step_name}` | `update_running_step` | finds the row by UUID, sets Result to bold "Running...", scrolls it into view |
| `user_interact` | `{response_q, message, image_path, options}` | `show_message` | message into message_box, image into picture_box, one button per option; stores `response_q` for the button callback |
| `post_run_step` | `{step_uuid, status_text, status_color, text_color}` | `update_step_result` | finds the row by UUID, writes the verdict with its colors |
| `post_run_sequence` | `{sequence_name, sequence_result}` | `handle_post_run_sequence` | log only |
| `post_run_recipe` | `{results}` (the `StepResult` tree) | `show_results` | fills the `QTreeView` via `StepResultModel`, expands all, re-enables the buttons |

### The step table mechanic (the heart of the screen)

The one pattern everything hangs on: **rows are keyed by step id, not by
index.** `update_sequence` writes `str(step.id)` into the name item's
`Qt.ItemDataRole.UserRole`; `update_running_step` and `update_step_result`
find their row by scanning column 0 for that UUID. So the table tolerates any
event order, and a step can be updated twice (Running... → verdict) without
the GUI tracking a cursor. Result cells get the verdict's color pair
(`palette.LIGHT_VERDICTS`, light theme; from `get_step_result_colors` in the old engine's
`utils.py` — removed with `old_code/` — except DONE, §10):

| Result | background | text |
|---|---|---|
| PASS | `#C8E6C9` | `#1B4F24` |
| FAIL | `#F28B82` | `#7B0000` |
| DONE | `#F1F8E9` | `#33691E` |
| SKIP | `#FFF9C4` | `#C49000` |
| ERROR | `#FFCC80` | `#BF360C` |
| STOP | `#D3D3D3` | `#4B4B4B` |

### The toolbar state machine

`Open` enabled / `Start` disabled / `Stop` disabled at startup, then:

- **Open** → file dialog → on success: `Start` enabled. (Also sent `("STOP",)`
  first, defensively.)
- **Start** → `reset_gui()` (clear table, tree, log, labels, buttons, logo
  back), repopulate the table, `("START",)` → `Stop` enabled, `Open` disabled.
- **Stop** → both disabled, `("STOP",)`, block in a nested `QEventLoop` polling
  a global `WAIT_FOR_TERMINATION` event every 100 ms until the engine confirms
  → `Open` and `Start` re-enabled.
- **Run finishes on its own** (`show_results`) → `Stop` disabled, `Open` and
  `Start` re-enabled.

### User interaction (the part that shaped the new message design)

A `UserInteractionStep` put a **live `SimpleQueue` inside the event**; the GUI
kept it (`self.response_q`), built one button per option, and the button's
callback `put()` the chosen key back. Three magic response values triggered a
*second* dialog whose answer was pushed as a *second* item on the same queue:
`file` → file-open dialog → `(path, content)`; `wrt` → text input → the typed
string; `ID` → the serial-port dialog (`SerialPortDialog`: port combo,
baudrate combo, live `*IDN?` probe on a `QThread` worker) → `(port, baudrate,
IDN)`. The serial-number prompt was the same pattern with a modal dialog.
Live queues in events are exactly what cannot cross the new process boundary —
this is why `UserPromptRequest`/`Response` joined by a `request_id` exist.

## 3. What not to reproduce (defects and debt, with locations)

- **The GUI parsed the recipe itself** (`gui.py:333-345 load_recipe()`): it
  built a *second* `Recipe` object, GUI-side, just to fill the table early —
  the engine built its own on `LOAD`. Two parses, two objects, and the
  `already_updated` flag dance to stop `pre_run_sequence` from re-filling the
  table. The new GUI must get everything from messages.
- **`startup.py:34`: `time.sleep(1)` "prevents a race condition. To be
  properly fixed!!"** — the proxy thread might not be started before
  `app.exec()`. The new architecture has no such window: the QTimer poll
  starts in the constructor.
- **Abort blocked the GUI thread in a nested `QEventLoop`** (`gui.py:292-306`)
  on a **global** `threading.Event` (`WAIT_FOR_TERMINATION`) that the engine
  set in `handle_step_abort`. A stop after a *finished* run would deadlock —
  worked around by re-enabling buttons in `show_results` (`gui.py:567`).
- **The GUI attached its own handler to the root logger**
  (`TextEditLoggerHandler`, `gui.py:26-36, 113-116`) — every module's records
  went through a Qt signal into the log box. In the new architecture the root
  logger belongs to the process and the Logger owns the run log, so the panel
  reads the run log file back from the outside instead — §8.
- **Presentation state lived in the engine's objects**: `StepResultModel`
  walked live `StepResult` objects (`.step`, `.subresults`, `.output_mapping`)
  and `update_sequence` read live `Step`s. None of that pickles; the new
  boundary carries `StepOutcome` and plain values only.
- Non-GUI code in the GUI file (serial port probing — flagged by its own
  `# todo` at `gui.py:734`); `("STOP",)` sent on every Open; the recipe-editor
  launched by rglob-searching for `recipe_creator.py`; hardcoded wiki/GitLab
  URLs; `sys` used in `on_edit_clicked` without an import (dead path).

## 4. The same pipeline in the new architecture

The principle is unchanged — *commands down, events up, one hop onto the GUI
thread, a table keyed by step id*. What changed is that every ad-hoc piece now
has a typed, owned equivalent:

| Old | New |
|---|---|
| `q_in` + bare tuples `("LOAD", path)`, `("START",)`, `("STOP",)`, `("EXIT",)` | `HmiClient.load_recipe()`, `.start_sequence(name)`, `.request_shutdown()` → frozen dataclasses `LoadRecipe`, `StartSequence`, `ShutdownRequested` on the pickled HMI↔CORE link. The Stop button sends `StopSequence` (defined in `run_events.py`, riding both links; CORE relays the same object to the Sequencer). |
| `command_handler_loop` (pts.py) | CORE: `handle_hmi_message()` routes, `load_recipe()` validates and refuses bad recipes (old code had no validation gate), `start_sequence()` forwards the *chosen* sequence name (old code hardcoded "Main") |
| `event_queue` + `RecipeEventProxy` in a `QThread` (blocking `get()`) | the `CoreToHmi` `QueueWrapper` + a `QTimer` (50 ms) on the Qt thread calling `poll_core()` — non-blocking `receive()`, so no proxy thread and no sleep(1) race |
| nine `*_signal = Signal(dict)` + `getattr(self, name + "_signal")` | the `match` in `HmiClient.handle_core_message()` closed with `unhandled()` → typed `show_*` / `ask_*` hooks the GUI overrides. mypy and `test_messages.py` replace "hope the dict has the key" |
| ViewModel dicts built in the proxy | the messages *are* the view models: `StepStarted(step_id, step_name)`, `StepFinished(outcome: StepOutcome)`, `RunFinished(result, outcomes)` — plain values, already pickle-tested |
| proxy suppressing `SequenceStep` rows | nested `Sequence` steps exist; the call row is a folding group (`StepSummary.is_group`, §12b) — shown, not suppressed |
| live `response_q` in `user_interact` / `get_serial_number` events | `UserPromptRequest`/`UserPromptResponse` and `UserTextRequest`/`Response` joined by `request_id`; the GUI answers via `answer_user_prompt()` / `answer_user_text()`. The hooks **default to declining** so a blocked step is never stranded. All three are live end to end — `UserInteractionStep` asks the first (roadmap §1.28), `UserWriteStep` the second, `UserLoadingStep` the third (`UserPathRequest`/`UserPathResponse`, answered by `answer_user_path()`). The old GUI's dedicated serial-number dialog has no successor **on purpose**: asking for a serial number is a recipe's `get_serial_number` step, not something the framework does — see `docs/Usage_manuals/recipe_guide.html` |
| second value pushed on the same queue (`file`/`wrt`/`ID`) | **solved by giving each follow-up its own request/response pair.** `wrt` became `UserTextRequest` (UserWrite); `file` became `UserPathRequest`/`UserPathResponse` (UserLoading, 2026-09-15) — one request, one response carrying the path, answered by `answer_user_path()` from the path page (§7, *Three questions, one panel*). The serial-port `ID` mode was dropped |
| `WAIT_FOR_TERMINATION` global + nested QEventLoop on abort | nothing blocks: Stop sends the command and the *events* drive the buttons — `RunFinished` (result STOP) is the "engine has stopped" confirmation the old global tried to be |
| root-logger tap into the log box | the GUI logs normally; its records go to the Logger like everyone's. The log box is fed the other way round: `log_tail.py` reads the run log file the Logger writes, so the panel shows *every* process, not just the GUI's own records (§8) |
| `StepResultModel` over live `StepResult` trees | `RunFinished.outcomes` is a flat tuple of `StepOutcome` (execution order), its values as text (M-3). Each step's values are shown by the step table's Result tooltip, on every verdict, under the failure reason when there is one, and by the step card when the step is looked back at (§19). The per-value result tree was ported first and removed on 2026-10-14: the Summary tab sums up the run instead (§14) |
| GUI-side `Recipe` parse to pre-fill the table | `RecipeLoaded` carries the whole pickle-safe summary — `main_sequence` plus per-sequence `StepSummary(step_id, step_name, description)` rows built by `Recipe.to_summary()` — so the table pre-fills at load time with no second parse |

What the new GUI already has for free: the whole protocol (`HmiClient`), the
heartbeat, the clean shutdown handshake (`request_shutdown` → CORE stops
everything → `StopHmi` → `on_stop()`), safe defaults for every message it does
not render yet, and the shared-protocol tests that pin all of it.

## 5. The five open points, and how each was settled

1. **Pre-filling the step table — solved with the summary.** `RecipeLoaded`
   now carries `main_sequence` and a `SequenceSummary` per sequence, each a
   tuple of `StepSummary(step_id, step_name, description)` rows built by
   `Recipe.to_summary()` — including the teardown steps, which run through
   the same lifecycle and emit the same events. The table fills at load time
   like the old one, with no GUI-side parse.
2. **The Stop button — `StopSequence` rides both links.** The dataclass moved
   to `run_events.py` (the shared-message rule in `src/pypts/README.md`); a
   frontend sends it, CORE relays the same object to the Sequencer, and the
   confirmation is the run's own `RunFinished(STOP)`. The CLI's verb is
   `stop_sequence` (plain `stop` is an alias for `stop_sequence`; only `exit`/`quit`
   leave the shell).
3. **Which sequence runs — the main one.** (Changed 2026-10-14: there was a
   sequence dropdown; it was removed on request.) `GUI.show_sequence()` fills
   the table with `main_sequence` on `RecipeLoaded` and remembers it
   (`_shown_sequence_name`); Start and the Space retest send
   `StartSequence(<that name>)`. `open_recipe_and_start(path, sequence_name)`
   — the API's way in — shows and runs the sequence it names instead.
4. **Button states — event-driven, exactly as proposed.** `RecipeLoaded`
   enables Start; `RunStarted` disables Open/Start and enables Stop;
   `RunFinished` (any result) restores. Nothing blocks; the old nested
   QEventLoop has no successor. The window's [X] follows the same principle:
   the first close is a `ShutdownRequested`, the real close happens on
   `StopHmi`.
5. **Colors — the hues were kept, the file was not.** The colour pairs of the §2
   table live on as `Palette.verdicts` in `palette.py` (§10), keyed by
   `ResultType`; `result_colors.py` was removed.

## 6. The scaffold — why it was abandoned

The vendored `pyrade_gui_scaffold` (v1.3.0, PySide6 port in `scaffold/`) provided
a four-panel `MainWindow` (TopBar / LeftSidebar / CenterView / BottomBar) via
nested `QSplitter`s. It was the basis of §1.20 visual parity work.

**Why it was replaced (§1.21):** the scaffold's four-panel geometry cannot
produce the master-branch layout: the state-indicator tab bar must span the full
window width *above* the left/right splitter, and `TopBarContent` must be a
native `QToolBar` (so the OS can render it correctly, add separators, etc.).
Fitting those requirements inside the scaffold's fixed four-region grid would
have required removing the scaffold anyway, so it was replaced outright with
`PtsMainWindow(QMainWindow)`.

The scaffold code remains in `scaffold/` and its tests in
`test_gui_scaffold.py` are preserved. The license question (no SPDX on the
upstream template) is still an open roadmap TODO before v1.0.

**Current `PtsMainWindow` layout:**

| Qt element | Content |
|---|---|
| `addToolBar(top_bar)` | `TopBarContent(QToolBar)` — Open / Close / Recipe / Start / Pause / Stop / End run / Report / Folder, each a `QToolButton` in `ToolButtonTextUnderIcon` with a small label (`_labelled_button()`, `OPEN_LABEL` … `REPORT_LABEL`, `REPORT_FOLDER_LABEL`; Start reads `RESUME_LABEL` while paused). `styles.py` gives them `padding: 2px 8px; font-size: 10px`. No sequence chooser (§5.3). The report button sits beside Stop and opens the last run's HTML report (`GUI.open_report()`, `GUI.report_path`). It is greyed while there is none: from the window opening, a run starting or a recipe unloading until `ReportReady` names one (`GUI._set_report_path()` → `TopBarContent.set_report_available()`), and an engineering run's preview, rewritten after each pass, lights it between passes. A report deleted since is a warning. Beside it, **Folder** (`report_folder_button`, `_REPORT_FOLDER_SVG`, never greyed) opens the folder `ReportReady` named (`GUI.open_report_folder()`, `GUI.report_dir`, cleared with `report_path`), the `paths.reports_dir` root before that or while a new run is on; a missing folder is a warning. Then the spacer and the run metadata (§10b) |
| `setMenuBar` (built in `_build_menu()`) | File (Open Recipe, Open Recent → §9, Unload Recipe → §16, Open Config — hands `config.ini` to the machine's default editor via `_open_in_text_editor()` (`QDesktopServices`, Notepad / `xdg-open` fallback), path on hover, Restart → §10a, Exit) / Edit (Recipe Editor — `open_recipe_creator()` starts `python -m pypts.helper_applications.recipe_creator [loaded recipe]` as its own process, never waited on; Recipe Editor v2 — `open_recipe_editor_v2()` starts `pypts.helper_applications.recipe_editor` (`RECIPE_EDITOR_V2_MODULE`; the Creator's is `RECIPE_CREATOR_MODULE`) the same way, both through `_start_recipe_tool()`, which builds the command and hands it to `_start_tool()` (the `Popen`, kept in `_tool_processes`, a `report_problem()` WARNING when it will not start); Engineering Mode — checkable, §17; Settings → §10c, with the Storage page, Clear recent recipes and Restore default settings → §10a) / View (Appearance — Settings on its Appearance page; Full Screen, F11; HAL Monitor — `open_hal_monitor()` starts `python -m pyhal.monitor` (`HAL_MONITOR_MODULE`, no arguments: the monitor's default port is the one CORE's HAL link uses) through `_start_tool()`, one window per click, never waited on; the GUI imports nothing of `pyhal`; `pyhal.md` → *The monitor*) / About (GitHub `_REPOSITORY_URL`, Wiki `_DOCUMENTATION_URL`, each URL as its tooltip — `open_external_url()` hands it to `QDesktopServices`; a machine with no browser set up gets a WARNING, nothing more) |
| `recipe_label` (`QLabel`) | "Loaded…" / "Running…" / "Done - {recipe}", above the splitter, alone in its row |
| `QSplitter` 52/48 | left: `view_tabs` over `left_stack`; right: a pane holding `run_progress` over `CenterContent` |
| `run_progress` (`RunProgress`) | the top of the right-hand pane, its whole width, level with `view_tabs` — the green run progress bar and `6 / 15 (40 %)` (§15) |
| `CenterContent` | `log_splitter`, a vertical `QSplitter`: `InteractionPanel` above, `log_section` (the LOG OUTPUT header row over `LogPanel`) below; the boundary drags (§8a) |
| `view_tabs` (`ViewTabBar`) | Run \| Summary; `currentChanged` drives `left_stack` (§14). In the same row, after a stretch at the pane's right edge, `fold_all_button` / `unfold_all_button` (`FOLD_ALL_TEXT` "Fold all", `UNFOLD_ALL_TEXT` "Unfold all", `QPushButton#foldButton`) → `step_table.collapse_all()` / `expand_all()`; greyed while no row folds (`PtsMainWindow.refresh_fold_buttons()` after `show_sequence()` and the unload, from `StepTableContent.has_groups()`). A recipe still opens folded |
| `left_stack` `TAB_RUN` | `run_stack`: the idle placeholder (CERN logo + "Open a YAML recipe…") until a sequence is shown, then `StepTableContent` |
| `left_stack` `TAB_SUMMARY` | `SummaryPanel` — the last run summed up, four cards in a scroll area (§14) |
| `QStatusBar` | status label (stretch=1: `Status: <text>` from `show_status()`; `show_error()` writes `Error: <message>` there instead), then two permanent labels at the right: a faint `pypts <version>` and `ENGINEERING MODE` (hidden outside the mode, §17) |

---

## 7. The master-branch GUI — the visual reference for refining this module

Between the old code (§1–§2) and the current `architecture_refactor` branch,
a new GUI was built on the `master` branch that is **the visual design target**.
(A verbatim copy lived at `src/pypts/old_code/hmi/` until `old_code/` was removed;
`master` and git history remain the reference.)

### Layout (master, 1600×1000, splitter 52/48)

```
┌─ MenuBar: File · Edit · View (Toggle Dark Mode) · About ──────────────────┐
├─ PtsToolBar: [Open] [Start] [Pause] [Stop]  ······················ pypts ─┤
├─ Tab bar (state indicator): Idle | Running | Prompt | Results ────────────┤
│  recipe label  ("Running XYZ..." / "Loaded recipe\nReady to start")       │
├────────────────────────────────┬──────────────────────────────────────────┤
│  LEFT (52%)  QStackedWidget    │  RIGHT (48%)                             │
│   page 0 = idle placeholder    │  InteractionPanel (QFrame)               │
│     CERN logo centred          │    image_label (≥220px, CERN logo idle)  │
│     "Open a YAML recipe…"      │    message_label (word-wrap, hidden idle)│
│   page 1 = StepTable           │    button_row (HBox, hidden idle)        │
│     cols: Name(260)|Desc|Result│    keyboard nav: ←→↑↓ + Enter           │
│     status badge delegate      ├──────────────────────────────────────────┤
│     row highlight on Running   │  "Log Output" section label              │
│   page 2 = ResultsPanel        │  LogPanel (Courier 9, 160px fixed height)│
│     PASS/FAIL/TOTAL badges     │    coloured level prefixes               │
│     QTreeView (StepResultModel)│    2000-line rolling buffer              │
├────────────────────────────────┴──────────────────────────────────────────┤
│  QStatusBar  ("Ready" / "Recipe running" / "Waiting for user input" / …)  │
└────────────────────────────────────────────────────────────────────────────┘
```

### Styling tokens (from master's `gui_components/styles.py`; the `old_code/` copy is gone)

- CERN Blue `#0033A0` — primary buttons
- Light tab bar: `header_background` `#F0F4FA` behind the tabs, `text_muted` `#718096`
  for an unselected tab — a quiet backdrop. Selected tab: `tab_selected_background` /
  `tab_selected_text` — light `#D6E6F7` / `#005BAC`, dark `#005BAC` / `#ffffff`. A pulsing
  tab fades to `tab_pulse_background` — light `#9CC3F0`, dark `#0033A0` (§14). Colour
  only, never a font weight: a bold selected tab is wider, and the tabs jump on every click
- MTA Blue `#005BAC` — selected tab, header text
- Full light QSS + full dark QSS; `detect_system_dark_mode()` + OS live-sync
  (`install_system_theme_sync` via `styleHints().colorSchemeChanged`)
- Toolbar icons: inline SVG, colour-coded (green play, red stop, orange pause)
- Log level colours: INFO `#6abf69`, DEBUG `#6897bb`, WARNING `#FFCC80`, ERROR
  `#F28B82`, CRITICAL `#ff7c9c`
- StepTable status colours: same as §2 table, plus RUNNING `#DBEAFE`/`#1D4ED8`

### Browse (pause) mode — not kept

On master, Pause only froze the screen so the operator could click around; the run
itself went on. That port (`CenterContent.set_auto_switch`,
`InteractionPanel.set_interaction_blocked`) was removed on 2026-09-15 when Pause became
a real hold (§13): it made the prompt rows ignore the mouse while "paused", and the
step running when Pause is pressed may be a question the operator must answer before
the hold can begin.

### File layout of the master reference GUI (historical — the `old_code/hmi/` copy was removed)

| File | Owns |
|---|---|
| `gui.py` | `MainWindow` — assembler, screen FSM, all toolbar/menu wiring |
| `gui_theme.py` | `detect_system_dark_mode`, `install_system_theme_sync`, `get_theme_colors`, `get_yamview_stylesheet` |
| `gui_components/styles.py` | Color tokens, `LIGHT_QSS`, `DARK_QSS`, `get_stylesheet`, `STATUS_COLORS`, `LOG_LEVEL_COLORS` |
| `gui_components/toolbar.py` | `PtsToolBar` — SVG icon helpers + state setters |
| `gui_components/step_table.py` | `StepTable`, `StatusBadgeDelegate` — rounded pill badges |
| `gui_components/log_panel.py` | `LogPanel` — coloured-prefix append, rolling buffer |
| `gui_components/interaction_panel.py` | `InteractionPanel` — image/logo, message, button row (+ the always-present Cancel), keyboard nav |
| `gui_components/results_panel.py` | `ResultsPanel`, `SummaryBadge`, `StepResultModel` |
| `gui_components/resources.py` | `load_cern_logo_pixmap`, `load_app_logo_pixmap`, `make_placeholder_pixmap` |
| `XYGraph/XY_graph.py` | `PlotWindow`, `SignalSpawner` (pyqtgraph-based live plot) |
| `XYGraph/StreamContainer.py` | `GlobalContainer`, `Stream` singleton registry |
| `XYGraph/simulated_signals.py` | `Simulated_sine_wave` thread |

### Answering a prompt — the exactly-once contract, and the Cancel button

A `UserPromptRequest` reaches `GUI.ask_user()`, which hands `CenterContent.show_prompt()`
the request plus a closure that answers it. `CenterContent` holds **one** `_pending` pair at
a time, and `_answer()` clears it *before* invoking the callback — so a step waiting on the
other side is answered exactly once, however many times a button is clicked.

**Three questions, one panel.** A `UserTextRequest` takes the same path through
`ask_user_text()` → `show_text_request()` → `InteractionPanel.set_text_prompt()`, which shows
the same picture and the same message with a `QLineEdit` + OK + Cancel where the button row
would be. A `UserPathRequest` (UserLoading) takes `ask_user_path()` → `show_path_request()` →
`InteractionPanel.set_path_prompt(message, select, image_path)` and shows the path page:

```
  Select the calibration file for this unit.

  [ C:\bench\cal\unit42.csv          ] [Browse...]
  (hint: why OK is disabled - blank when the path is fine)
                               [ OK ]  [ Cancel ]
```

Both answer through the same two signals — `response_given` with the answer, `cancelled`
from Cancel — so everything below applies to them unchanged and no question needs a special
case. `is_idle()` reports the panel's **logical** mode, not Qt visibility: a
child of a window that has never been shown reports `isVisible()` False whatever was asked
of it, which is exactly the case under test.

**OK is disabled while the field is empty.** That is the whole of the "no empty answers"
rule — the operator types something or cancels — and it is why no recipe has to spell an
`allow_empty` out.

**The path page's OK is enabled only for an existing path of the right kind.**
`interaction_panel.path_problem(text, select)` is the one check: it returns the hint shown
under the field (an empty field asks for a path or **Browse...**; then `No such file.`,
`That is a folder - a file is asked for.`, and the folder equivalents) or `""` when the path
will do, and both the OK button and Return in the field go
through it. It runs on every keystroke, like the text page's check. The operator may type or
paste a path, or press **Browse...**: `QFileDialog.getOpenFileName` for `select: file`,
`getExistingDirectory` for `select: folder`, parented to the window, starting in the folder of
what the field already holds when that exists (otherwise Qt chooses). A cancelled chooser
leaves the field alone. **What is sent is always absolute** — `str(Path(text.strip()).resolve())`
— because a relative path would be resolved in the CORE process, against a working directory
the operator never saw. The step checks the answer again and ERRORs on anything that is not
an existing path of the right kind (`step/step.md` §2.5). No file filter, no start-folder
option and no save-as, deliberately. The CLI keeps `HmiClient`'s default and declines.

There was a second page here until 2026-09-02: a serial-number form with its own
`QLineEdit`, driven by a `SerialNumberRequest` nothing ever sent. It is gone, along with
`CenterContent`'s `QStackedWidget`, because the framework does not ask for a serial number —
a recipe does, with a `get_serial_number` `UserWrite` step
(`docs/Usage_manuals/recipe_guide.html`).

Three things decline an open prompt, all through `cancel_pending()`, all answering `None`:

| Trigger | Why |
|---|---|
| a superseding `show_prompt()` / `show_text_request()` / `show_path_request()` | the step waiting on the old request must be released, not stranded |
| `RunFinished` (`gui.py` → `CenterContent.run_finished()`) | the run is over; nothing is left to answer |
| the operator's **Cancel** button | they chose not to answer |

**Cancel is the GUI's, not the recipe's** (roadmap §1.28). `set_prompt()` appends it after
whatever `options` the recipe wrote, so an operator is never stuck in front of a question
they cannot answer. It is deliberately **not** one of the options: it emits `cancelled`, not
`response_given`, so a recipe that happens to offer its own "Cancel" option stays distinct
from it. `add_button()` takes an `on_click` argument to make that possible.

It is added last and never `primary`, so Enter on a freshly shown prompt answers rather than
declines; it joins `_buttons` like any other, so the arrow keys reach it; and the existing
`label.lower() in {"abort", "stop", "cancel"}` rule styles it as `stopBtn` for free.

What the engine does with the `None` is not the GUI's business, but worth knowing while
reading this: the step that asked turns it into an **ERROR**, the same as a timeout or a
Stop, and the sequence carries on to the next step.

### Gap analysis — master vs. current `hmi/gui/`

| Feature | Current `hmi/gui/` | Master reference |
|---|---|---|
| `PtsMainWindow(QMainWindow)` GIF layout | ✓ (§1.21) | ✓ |
| `PtsToolBar` with SVG icons + state | ✓ ported (§1.20) | ✓ full |
| `StepTable` with badge delegate | verdict colours render (§9b); the rounded-pill delegate is still open | ✓ full |
| `LogPanel` (coloured prefixes) | ✓ ported (§1.20), fed from the run log (§8) | ✓ |
| `InteractionPanel` (image/buttons/kbd) | ✓ ported (§1.20) | ✓ |
| `ResultsPanel` (badges + tree) | ported (§1.20), replaced by the Summary tab on 2026-10-14 (§14) | ✓ |
| Light/dark QSS + OS theme sync | ✓ ported (§1.20) | ✓ |
| `styles.py` colour tokens | ✓ ported (§1.20) | ✓ |
| `resources.py` logo loader | ✓ ported (§1.20) | ✓ |
| Browse/pause mode | replaced by a real hold, Pause / Resume (§13) | ✓ (browse only) |
| XYGraph live plot | ✓ `StreamGraph` in the right column (§20), fed from the stream CSVs | ✓ |

Note: master's `StepResultModel` walked live `recipe.StepResult` objects —
those can't cross the process boundary. The port worked from `StepOutcome`
(plain values, pickle-safe) sent in `RunFinished`; it is gone since the Summary tab (§14).

## 8. The LOG OUTPUT panel — where its lines come from

The panel shows **the run log file**, not the GUI's own log records.

The old GUI put a handler on the root logger and pushed records into the box
through a Qt signal (§3). That cannot work here: the root logger belongs to the
process, so a GUI-side handler would see GUI records only — and the interesting
part of a run happens in CORE and the engine. The Logger process is the single
writer of one file that already has *everyone's* records in it, so the panel
reads that file back from the outside.

The chain, launcher first:

| Where | What |
|---|---|
| `startup.py` | decides the run log path at startup (`get_log_file_path()`), and passes it to `gui_main` alongside the log queue. After that only an unload changes it (§16) |
| `gui_main()` | hands it to `init_logging(log_queue, log_level, log_file_path)` |
| `logger/log.py` | remembers it; `get_log_path()` hands it back to whoever in this process wants to read the log |
| `GUI.start_log_tail()` | hands it to the `LogFollower` (`log_follower.py`) and starts a second `QTimer` at `LOG_POLL_INTERVAL_MS` (200 ms) |
| `GUI.poll_log()` | appends what `LogFollower.poll()` returns to `CenterContent.log_panel` |
| `GUI.follow_run_log()` / `run_log_finished()` | during a run, the follower also reads the run's own log (below) |

`line_tail.py` owns the reading: `LineTail(path)` keeps the file open between calls (the open
handle is the offset, nothing is re-read from the start), and `whole_lines()` returns the lines
completed since the last call, terminators and `\r` stripped, a trailing partial line held back.
`open()` raises `OSError`; `close()` is idempotent; `is_open` says whether it is open. `LogTail`
delegates its reading to one. `stream_reader.py` is a second user of it: `StreamReader(path)`
follows a stream CSV written by CORE (`pypts.stream_handler`) with no Qt. `poll()` opens the file on
the first call that finds it (`exists`) and returns the new complete rows as `(x, y)` float arrays,
both empty when there are none; the header gives `unit` (`unit_from_header()`); a row that is not
two finite numbers (text, `nan`, `inf`) is skipped with a DEBUG line - a non-finite value would
make pyqtgraph refuse the autoscale range. `read_whole_stream(path)` reads a whole file for a
look-back and returns `(unit, x, y)`, or None when the file does not exist.

`line_tail.py` gives both readers these properties:

- **Read-only, and safe while the Logger writes.** `logging.FileHandler(mode="a")`
  leaves the default Windows share mode in place, so a second reader is allowed.
  Nothing here writes, locks or truncates.
- **A torn record is never shown.** A read can land between the Logger's `write()`
  and its flush; anything not ending in a newline is held back until the rest
  arrives.
- **Undecodable bytes are replaced** (`errors="replace"`), so a log truncated
  mid-character stays readable.

`log_tail.py` owns the presentation of a record, on top of a `LineTail`:

- **Filtered to `PANEL_LOG_LEVEL` (DEBUG).** `config.ini` ships TRACE for the
  refactor, so the file carries the full message trace — every message twice,
  sent and received. Unfiltered, the operator's panel would be nothing but
  `QueueWrapper` traces. Traceback lines are shown or dropped with
  the record they hang under. DEBUG reaches the panel, which hides it while the
  DEBUG button is off (§8a).
- **Rendered `LEVEL     HH:MM:SS  message`.** Level first because that is what
  `LogPanel.append_line()` colours on. Process name and `file:func` are dropped —
  they are developer detail, read in the log file.

Two things follow from the path being *passed in* rather than looked up:

- A GUI built without one — a test, or a frontend started by hand — has no log to
  follow. It says `No run log to follow.` in the panel and starts no timer. The
  window is otherwise unaffected.
- When an unload switches the run log, `start_new_log_file()` empties the panel and
  `LogFollower.poll()` waits for the new file (§16).

**A run is logged in its own folder, and the panel follows it without clearing.**
`RunStarted.run_log_path` reaches `follow_run_log()`; the follower opens that file as its
`run_tail` once the Logger has created it (the same bounded wait as an unload's new file,
then `Could not open the run log: …`). `get_log_path()` keeps naming the session log
throughout. The Logger writes one file at a time, so the follower reads
session-then-run until the run log has shown a line, and run-then-session from then on (or
after `run_log_finished()`) - decided by the files, because the Logger is back in the session
log before `RunFinished` reaches the GUI; when the
second file of a tick has grown, the first is read once more to its end first, so a line
written across the switch is never shown out of order. Once the session log grows after the
run, the run log is complete and is closed.

**All of that lives in `LogFollower` (`log_follower.py`), not in the GUI.** The follower
owns both tails, the pending run log and the waits; `poll()` returns the panel's lines
(notices included), and the GUI only appends them and runs the timer. The module has no Qt
in it, so `test_log_follower.py` pins the ordering rules with two plain files. A file that
exists but cannot be opened is reported through a callback the GUI passes in
(`_report_log_open_failure()` → `report_error()`, WARNING).

### 8a. Filtering the panel by level, and the warning/error icon (2026-11-02)

**Long lines wrap** at the panel's edge (`LineWrapMode.WidgetWidth`, breaking anywhere when a
word — a path — is longer than the panel); the horizontal scroll bar is off.

**Its height is the operator's.** `CenterContent.log_splitter` (vertical, children not
collapsible) holds the picture area and `log_section`; dragging the boundary resizes both.
The log starts at `LOG_START_HEIGHT` (190 px) and `LogPanel` keeps a 60 px minimum. The
header's last button, a **pin** icon (`log_collapse_button`, `logPinButton`, checkable, no text;
`_PIN_SVG` outlined while shown, filled while pinned, in `palette.text_muted`), pins the log down:
`set_log_collapsed(True)` hides `LogPanel`, caps `log_section` at its header row's height and
remembers the splitter sizes; clicked again it puts the log back at those sizes. The tooltip
says which (`LOG_PIN_TOOLTIP`, `LOG_UNPIN_TOOLTIP`). `is_log_collapsed()`. Neither the height nor the fold is saved: each start opens the log
at `LOG_START_HEIGHT`, shown.

The row over the panel: `LOG OUTPUT`, an icon, and on the right four checkable buttons —
**DEBUG**, **INFO**, **WARNING**, **ERROR** — filled with their level colour while on, outlined while
off (`QPushButton#logLevelButton[level=...]` in `styles.py`). **Display only**: the run log
keeps every line, and so does the panel's memory.

`log_panel.py` decides per line:

- **Its filter group** (`LEVEL_GROUPS`): DEBUG; INFO; WARNING (and WARN); ERROR (and CRITICAL). A
  line that does not start with a level — a traceback — joins the group of the record line
  above it. A line with no record above it (`No run log to follow.`) has no group and is
  always shown. Known gap: a notice the follower adds *after* records (`Could not open the run
  log: …`) joins the last record's group, so it is hidden with it.
- **The worst level seen** (`worst_level`, signal `worst_level_changed`): `WARNING`, then
  `ERROR`, never back down. Hidden lines count — a hidden error is what the icon is for.
  `clear()` (an unload's new log file; `load_lines()`) resets it to `""`. The filter survives
  a clear.

`LogPanel.set_group_shown()` changes the filter and calls `redraw()`, which rebuilds the
shown text from the remembered `(line, group)` pairs — the same backlog a theme change
redraws (§10). The widget shows at most `MAX_SHOWN_LINES` (2000); up to `MAX_REMEMBERED_LINES`
(10000) are remembered, hidden ones included, so a run chatty at DEBUG does not push the INFO
backlog out while DEBUG is off. `CenterContent` owns the row: `_show_log_alert()` sets the icon
(`QStyle` `SP_MessageBoxWarning` / `SP_MessageBoxCritical`, `LOG_ALERT_ICON_SIZE` 14 px,
tooltip from `LOG_ALERT_TOOLTIPS`) or hides it; a click calls `_on_log_filter_toggled()`,
which filters and emits `log_filter_changed(group, shown)`; `set_log_filter()` sets buttons
and panel without emitting.

**Saved in `config.ini`** as `[gui] log_show_debug` (bool, shipped `false`), `log_show_info`,
`log_show_warning`, `log_show_error` (bool, shipped `true`; `LOG_FILTER_KEYS` in `gui.py`).
`log_filter_settings()` reads them once when the window is built — the schema defaults when
there is no configuration. DEBUG lines exist only when `[logging] level` is DEBUG or TRACE. A click
goes to `GUI._save_log_filter()` → `set_config_parameter()` → CORE writes the line
(`config_handler.md` → *Writing*). The four keys are `quiet=True` in the schema, so the
Config Handler logs their `Setting … changed to …` line at DEBUG: it stays out of the panel.
In `show_config_parameter_result()`:

- an accepted result for one of the four keys sets that button and the panel to the saved
  value — so a change saved from Edit → Settings (Logging page) applies at once too;
- an accepted save with no Settings dialog open puts nothing in the status line (the
  panel changed at the click; "applies from the next start" would be wrong);
- a refusal (a discarded config.ini, say) is shown in the status line like any other, and
  the button stays as clicked for this session.

Tests: `test_log_panel.py` (filter, continuation lines, worst level, icon, buttons) and the
`log_show_*` tests at the end of `test_settings.py` (opening from the file, saving through
CORE, the status line, the dialog's save).

---

## 9. Open Recent — and where pypts keeps state

`File → Open Recent` lists the last 10 recipes that **loaded successfully**.
Roadmap §1.24 records the decision; this is what a reader of this folder needs.

**The store is not in this module, and not in the config.** It is
`utilities/recent_recipes.py` — plain Python, no Qt, no messages — so the CLI
could use it too, and so it is testable without a `QApplication`. It is not in
`config.ini` because that file is the *user's*: one writer, never modified, a
version mismatch discards it (§1.3). A list rewritten on every load is the
inverse of that.

**It is state, not a cache.** A cache is a disposable copy of something that can
be recomputed; nothing can recompute which recipes somebody opened last week. So
the file lives in `file_locations.state_dir()` (`platformdirs.user_state_dir`),
not in a cache directory that OS cleanup tools treat as free to wipe. It stores
**paths, not copies of the YAML** — opening a recent recipe re-reads the file, so
the operator always runs the current version of it.

**How an entry is recorded, with no new messages.** `RecipeLoaded` carries no
path, and does not need to: the HMI is the side that sent `LoadRecipe`.

```
top bar Open button  -+
File > Open Recipe   -+-> GUI.open_recipe(path) -> stash path -> load_recipe()
File > Open Recent   -+                                               |
                                                                      v
                                                       CORE parses and validates
                                                                      |
 recent_recipes.remember(stashed path, event.recipe_name) <- show_recipe_loaded()
```

A recipe that fails to parse never reaches `show_recipe_loaded()`, so it never
enters the list. `HmiClient` is untouched by all of this.

**None of the three ways in is offered during a run** (2026-09-15). The top bar greys
its Open button in `show_run_started()`, and `GUI._set_recipe_opening_enabled()` does
the same for File > Open Recipe and the File > Open Recent submenu, while steps run
(between the passes of an engineering run they are offered and end the run first, §17). A load mid-run
would repaint the step table with new step ids and the rest of the run's events would
miss their rows. CORE does not refuse a `LoadRecipe` during a run - the decision is that
the frontend not offering it is enough (roadmap §1.42).

**Opened with a recipe, from code** (2026-09-15). `gui_main()` takes `recipe_path`,
`start` and `sequence_name`, passed by `pypts.api.open_gui()` through `startup.run_gui()`.
The recipe goes through `open_recipe()` like any other open. With `start`,
`open_recipe_and_start()` leaves a pending start that `show_recipe_loaded()` carries out:
it selects the sequence (the main one when none was named), shows its table and sends
`StartSequence`. A recipe CORE refuses never loads, so it is never started; a sequence the
recipe does not have is reported instead of started; any other open before `RecipeLoaded`
cancels the pending start; and it fires once, not on later loads.

**The window title names the loaded recipe** (2026-09-15): `pyPTS` at start and again
after an unload (§16), `pyPTS: <recipe name>` from `show_recipe_loaded()` on. The old engine did the same
(`PTS: <name>`); several bench windows are often open at once and the taskbar shows only
the title. Engineering mode adds `  [ENGINEERING MODE]` to it; `update_window_title()` (§17)
builds it every time.

**Two decisions worth not undoing:**

- The submenu is rebuilt on `aboutToShow`, not kept in step with the store. It
  therefore cannot show a stale list.
- The menu **never `stat()`s the entries when it opens.** Ten `stat()` calls
  against a dead `\\bench\recipes` share would freeze the window for seconds every time
  somebody touched the File menu. The existence check is on the **click**
  instead — one `stat()`, on a file the operator explicitly asked for — and a
  missing file is forgotten and reported as a WARNING.

---

## 9b. The step table: sizing, wrapping, and the `::item` trap

`step_table.py`. Three columns, and each is sized by a different policy because
each has a different job:

| Column | Policy | Why |
|---|---|---|
| Step name | `Interactive`, `_NAME_WIDTH` (220) | wide enough for a generated name like `Add numbers [a=100, b=250]`, and draggable — how much a name needs is the operator's call |
| Description | `Stretch` | the only column with prose in it, so it gets every pixel the other two do not |
| Result | `Fixed`, `_RESULT_WIDTH` (90) | it only ever holds `Pending`, `Running...` or a verdict |

`setStretchLastSection(False)` is what makes that possible: with it on, the
*Result* column absorbed the slack and the description was squeezed.

**Rows grow to fit.** `setWordWrap(True)` plus `setTextElideMode(ElideNone)` so a
long description wraps instead of ending in an ellipsis, and the vertical header
is `ResizeToContents` so the row is re-measured whenever the wrap changes — which
is on every window resize, because the description column stretches. The explicit
`resizeRowsToContents()` after filling is for the first paint only, before the
table has been laid out.

### The `::item` trap — do not put one back

**A `QTableWidget::item` rule in the stylesheet silently kills every verdict
colour.** Qt hands item painting to `QStyleSheetStyle` as soon as an `::item`
rule exists, and the model's background brush — everything
`show_outcome()`/`_pending_item()` set through `setBackground()` — is then never
consulted. The symptom is a table where PASS and FAIL are ordinary text on white,
which is exactly what "still plain text verdicts" in the roadmap's gap table
meant: not a missing feature, a stylesheet rule cancelling one.

So `styles.py` carries **no** `QTableWidget::item` rule in either palette, and
says why at the point where one would go. The step table is the only
`QTableWidget` in the GUI, so dropping it costs nothing elsewhere. Cell spacing comes from
the font size and the row height instead of `padding:`.

If a future `::item` rule is genuinely wanted, the verdict badges have to move
into a `QStyledItemDelegate` first — which is the rounded-pill badge delegate the
roadmap already has as a TODO, and would then own both the shape and the colour.

---

## 10. `palette.py` — every colour, in one file

**No file in `hmi/gui/` may contain a hex literal except `palette.py`.** A unit
test enforces it (`test_no_colour_literal_lives_outside_the_palette`), because the
rule is only worth having if it cannot quietly decay. Changing how the GUI looks
is an edit to that one file. Known gap: the test globs `hmi/gui/*.py` only, so `scaffold/`
is not checked (it holds no hex literal today).

What lives there, and why it is split three ways:

| | What | Theme-dependent? |
|---|---|---|
| `Palette` (`LIGHT`, `DARK`) | ~60 named tokens: surfaces, text, lines, grid, interaction, scrollbars, brand, toolbar icons, the seven `yaml_*` syntax colours (§12), `logo_tint` | **yes** — `get_palette(dark)` picks one |
| `Palette.verdicts` (`LIGHT_VERDICTS` / `DARK_VERDICTS`) | the PASS/FAIL/DONE/SKIP/ERROR/STOP chips, plus PENDING and RUNNING | **yes**, but see below |
| `LOG_LEVEL_COLORS`, `PLACEHOLDER_*` | log level prefixes, the image placeholder | **no** |

**The verdict chips keep their hue and change their value.** An operator reads a
bench screen by colour, so green is PASS and red is FAIL in both themes — that
part is not negotiable, and it is the same set the old GUI used
(`get_step_result_colors` in the old engine's `utils.py`, removed with `old_code/`) —
except DONE, which was cyan there: at CERN blue means "disconnected", so DONE is a
near-white with a warm green tint (`#F1F8E9` / `#33691E`; dark `#2C3A1E` / `#E6F2D5`), paler and
more yellow than PASS.
What could not stay was the *value*:
a pastel fill that reads as a soft chip on white glares on charcoal. So the dark
theme inverts the relationship — the fill goes dark and the text carries the
colour. Same for the toolbar: `#1B5E20` reads as "go" on white and vanishes on
charcoal, so `icon_start` is themed too.

### Per-item colour is the part a stylesheet cannot reach

Three things colour themselves item by item, and each therefore needs an explicit
repaint when the theme changes — a stylesheet swap does nothing for them:

| Widget | What it repaints | How |
|---|---|---|
| `StepTableContent` | the Result column | `set_dark()` re-reads each cell's own text (`Pending` / `Running...` / the verdict name — each is a chip key) and rebuilds the item |
| `SummaryPanel` | the verdict chip, the badges, the slowest steps and the failures | `set_dark()` restyles every label and badge from the palette and redraws the page: the chip, the slowest steps and the failures carry their colours in their text |
| `LogPanel` | its whole backlog | lines already on screen keep the `QTextCharFormat` they were written with, so the panel remembers its lines (with their filter group, §8a) and rebuilds the shown text from them |

That last one was a real bug, not a precaution: a run that started in light and
switched to dark left every log line already written in the light theme's grey,
which on `#1e1e1e` is barely readable.

The CERN logo is the fourth: it is artwork, not a stylesheet colour, so
`load_cern_logo_pixmap(tint)` recolours it through `resources.tint_pixmap()` —
`SourceIn` over the alpha, so the outline keeps every edge — and `gui.py` and
`interaction_panel.py` reload it on a theme change. The "No image available" picture
(§18) and the end-of-run logos are deliberately **not** recoloured: `load_no_image_pixmap()`
and `load_run_result_pixmap()` draw the files as they are, on transparent backgrounds — a
flat tint would merge the no-image picture's greys and white into one shape and take the
green and red out of the end-of-run logos.

**The window icon** is the CERN logo as it is, untinted: `gui_main()` calls
`set_application_icon(app)` right after building the `QApplication`, so every window and
dialog of the GUI carries it. On Windows it first names the process's own taskbar ID
(`SetCurrentProcessExplicitAppUserModelID("CERN.pypts")`) - without one the taskbar groups
the window under python.exe and shows python.exe's icon. The icon does not follow the theme.

`Palette` is a frozen dataclass, so `LIGHT` and `DARK` cannot drift: a token added
to one is a `TypeError` until the other has it too.

### Seeing it

```bash
python -m pypts.hmi.gui.palette
```

opens a two-tab window — Light and Dark — with every token as a swatch labelled
with its name and its hex, then the verdict chips as the step table paints them,
then the log/icon/placeholder colours. Everything under
`# --- the showcase ---` in that file exists only for this and is imported by
nothing; it may import PySide6 freely because it only runs when someone asks to
look.

### What `styles.py` is now

Structure only: **one** stylesheet template, `_build_qss(palette)`, with **no
colour literal of its own**. `get_stylesheet(dark)` fills it from
`get_palette(dark)`, so a rule exists in both themes or in neither — add a rule
once. Where the themes want a different colour for the same rule, that is a token
with a different value in each palette, never a second copy of the rule:
`menu_highlight_text`, `toolbutton_hover_text` and `button_text` are brand blue on
light and plain text (or `accent_text`) on dark. Every rule reads the token named
for its job (`menu_background`, `button_background`, `status_background`, …), not
one that happens to hold the same hex. The theme swatches in the settings dialog
are the one exception: they picture both themes, so they name `LIGHT` and `DARK`.

`STATUS_COLORS` (which `styles.py` used to hold) and `result_colors.py` were the
*same table said twice*, in two shapes, plus a third copy of PENDING/RUNNING
inside `step_table.py`. All three are gone; `Palette.verdicts` replaced them.

`grid_line` is separate from `border` on purpose: `border` is the frame around a
table and may be quiet, but a grid that cannot be seen has stopped being a grid.
The light theme's value is Qt's own default (`#d8d8d8`), kept exactly — making
the grid a token was a dark-theme fix and the light theme was not asked to
change.

---

## 10a. Settings → Storage, Advanced → Clear recent recipes and Restore default settings

What used to be one Edit → Remove Cache dialog is now three plain things inside Settings
(§10c). **pypts deletes no reports and no run logs.** They are test records — a report is the
evidence that a unit passed — so which of them may go is the operator's decision, made in the
file manager.

**Storage** is the last page of Settings (`offer_storage=True`). One card: the base folder in
force when the dialog opened (`paths.base_dir`) and **Open**, which shows it in the file
manager through `QDesktopServices`. Open is disabled when the folder is not there. The page
deletes nothing.

**Clear recent recipes** is a card on the Advanced page (`clear_recent_recipes=` a callable).
Clear calls it at once — no question, and it is allowed during a run, because the list is only
a convenience — then reads *Cleared* and disables itself. The GUI passes its own
`_clear_recent_recipes()`, the same method File → Open Recent → Clear list uses, so the store
held in memory and the file on disk are cleared together and nothing needs rebuilding.

**Restore default settings** is the last card of the Advanced page. It asks first
(`confirm_restore_defaults()`, Cancel is the default), then closes Settings with
`restore_requested`; `GUI._restore_default_settings()` sends `RestoreDefaultConfig` through
`HmiClient.restore_default_config()` and leaves the file alone — CORE is the single runtime
writer of `config.ini`. CORE rewrites the file from the template (`restore_default()`: template
defaults, this machine's paths, written atomically) and answers `DefaultConfigRestored`. At
`show_default_config_restored()` an accepted answer calls `GUI.restart(reason)`, because the
defaults are in force only from a fresh start; a refusal is shown in the status line
(*Default settings not restored: …*) and nothing restarts. Unsaved changes in the dialog are
lost, and the question says so.

```
Edit > Settings (or View > Appearance) -> GUI._open_settings()
   SettingsDialog
     Storage page: Open            -> the base folder in the file manager
     Advanced page: Clear          -> GUI._clear_recent_recipes()  (at once)
     Advanced page: Restore defaults -> confirm -> accept() with restore_requested
   after exec():
     recents_cleared   -> status "Recent recipes list cleared"
     restore_requested -> RestoreDefaultConfig -> CORE rewrites config.ini
                       <- DefaultConfigRestored(accepted)
                          accepted -> GUI.restart(reason)
                                      -> shutdown, exit code 75 -> launcher starts pypts again
                          refused  -> status line, no restart
```

**File → Restart** (`restart_action`, right after Open Config) calls `GUI.restart()` with
`"pypts is restarting at the operator's request."`, so a hand edit of `config.ini` (the
`[logging]` level, say) or of `bench.ini` (a device section) takes effect without leaving
pypts by hand — both files are read once per start. A `bench.ini` edit needs a fresh HAL
server too, which the restart gives only when this pypts started the HAL (its close stops it);
a HAL that was already running keeps its devices (`src/pyhal/src/pyhal/pyhal.md` → *Configuration*). No question; greyed out
while steps run (`RunState.in_progress`, set by `_set_run_state()`, §13) - so it is enabled
between the passes of an open engineering run (`RUN_OPEN`, §17). The new window opens with no
recipe. `restart(reason)` logs `reason` at INFO and sets the status line to `Restarting`;
Restore default settings passes
`"pypts is restarting, so the default settings apply."`.

**Decisions worth not undoing:**

- **No automatic removal of folder contents.** The removal backend it replaced
  (`utilities/data_removal.py`) had to guard against a `paths.reports_dir` edited to a drive
  root or the home folder, and its guard failed open when a path could not be resolved. A page
  that only opens the folder has nothing to guard.
- **Restore default settings is refused while steps run** (`RunState.in_progress`), with
  the reason shown in place (`blocked_reason`): restarting would take the run down. Between
  the passes of an open engineering run it is offered, like Restart. Clearing the recents is
  never refused.
- **Under `pypts.api.open_gui()` nothing restarts**: the launcher's `main()` acts on the exit
  code, `open_gui()` ignores `run_gui()`'s answer, so Restart and an accepted Restore default
  settings just close the window (`api/api.md`). Known gap.
- **The restart exit code reaches the launcher through `gui_main()`**, which exits with
  `GUI.exit_code` once `app.exec()` returns — not through `QApplication.exit(code)` in
  `on_stop()`, which, called while no event loop runs (every test that stops a GUI), leaves
  each later loop in the process stopped before it starts. `launcher/launcher.md` → *Restart*.

---

## 10c. Edit → Settings — and the theme and size the window opens with

`Edit → Settings` shows every setting in `config.ini` an operator may change and saves the
ones they changed. `settings_dialog.py` is the dialog; `gui.py` wires it.

**What it looks like.** A page list on the left — Folders, Appearance, Logging, Hardware
(`hal.show_window`), Report (`PAGES`), then Advanced and Storage — and the page's settings on the right, one card each.
Advanced holds no setting, only the Clear recent recipes and Restore default settings
actions, so the dialog adds it only when one of them is offered. Ending the run when a module
stops responding is not a setting: it is fixed behaviour (`core/core.md`).
Edit → Settings opens on Folders, the first page; View → Appearance opens on Appearance. The control fits
the value, not the file: the theme is three picture cards (a thumbnail of the window in that
theme; System shows light and dark side by side), a short list of choices is a row of
buttons, a yes/no is an On/Off switch, the window is one card with its mode (Windowed / Full screen), its size (two number fields and Apply) and HD / HD+ / Full HD
presets, a folder is a path with Browse and Open. A card whose value
differs from the one the dialog opened with is outlined, shows **Reset**, and puts a `•`
after its page's name. Save reads "Save N changes".

**The GUI does not write the file.** It holds its configuration read-only like every process
but CORE. Save sends one `SetConfigParameter` per changed key, and CORE answers each with
`ConfigParameterResult` (the chain is in `config_handler/config_handler.md` → *Writing*):

```
Edit > Settings -> GUI._open_settings()
                     |  values = get_whole_config() as text + this session's saved changes
                     |  problem = bootstrap_problem if the file was DISCARDED
                     v
                   SettingsDialog.exec()                page 1: pages of cards
                     | theme card clicked               -> preview_theme = GUI._use_theme()
                     | Save: send(key, text) per change -> set_config_parameter()
                     |                                      -> SetConfigParameter
                     |     ... poll timer keeps running inside exec() ...
                     |                                  <- ConfigParameterResult
                     | GUI.show_config_parameter_result() -> dialog.apply_result()
                     v
                   all accepted -> the dialog closes; status line "Settings saved; most apply from the next start"
                   a refusal or no answer -> page 2: ✓ saved / ✗ not saved, and why
                     | done() (Close, Cancel, Esc, X): theme not saved -> preview the old one
```

**Decisions worth not undoing:**

- **No setting is left out.** `PAGES` places the keys it knows; any other editable key of
  `SCHEMA` gets a page named after its section and a control chosen from its type
  (`pages_for_schema()`), so a new schema key appears with no GUI change. `READ_ONLY_SECTIONS`
  are skipped, and so are `OWN_TOOL_SECTIONS` (`recipe_editor`): those are set in their own
  tool.
- **One dialog, two tools.** A `SettingsProfile` names the pages, the theme key, the three
  window keys, whether every other key gets a page (`every_key`) and the program "restart" and
  "next start" name. pypts uses `PYPTS_SETTINGS` (the default); the Recipe Editor v2 passes
  `EDITOR_SETTINGS` (Appearance over `[recipe_editor]`, plus Advanced → Clear recent recipes) and
  a `send` that writes config.ini itself and answers on the next event-loop turn
  (`recipe_editor/recipe_editor.md` → Settings).
- **Every control reads and writes text as the file spells it** (`SettingEditor.value()` /
  `set_value()`; `setting_text()` turns `True` into `"true"`), so only really changed keys are
  sent and an untouched value is never re-sent.
- **The theme is the one live setting.** Picking a card calls `preview_theme` at once. Every
  way out goes through `done()`, which puts the theme in force back unless CORE confirmed
  saving the new one — so the window never stays in a theme the next start will not use.
- **The window is tried on screen, and reverts unless kept.** A mode button or a preset
  calls `preview_window` at once; typed sizes wait for **Apply**, so the window does not
  jump per keystroke. Then `WindowConfirmDialog` asks "Keep these window settings?" and
  counts down `CONFIRM_SECONDS` (15): no answer is Revert, because a window made too big or
  too small may leave nothing to click. Revert is the default button (Return never keeps
  what the operator may not see), and the popup stays on top, centred on its screen rather
  than on the window being resized. **Keep also saves**: the window keys that changed go to
  CORE at once (`_save_window()`), stop counting as changes, and are no longer put back when
  the dialog closes; their answers reach the GUI's status line. `done()` puts back only a
  window that was never kept. Save neither counts nor sends the window keys
  (`_changes_to_save()`), so trying a size never lights up "Save N changes".
- **Folders must be absolute** before Save is enabled — a relative one would resolve against
  wherever pypts was started. Open is enabled only for a folder that exists, checked when
  typing finishes rather than per keystroke (a `stat()` on a dead share can hang).
- **A discarded file offers no Save.** CORE would refuse every change (writing one value
  would replace the user's broken file with defaults), so the dialog shows
  `bootstrap_problem` in a banner and disables every card. Every process applies the same
  discard rule, so the GUI's verdict is CORE's.
- **The answer wait is bounded** (`ANSWER_TIMEOUT_MS`, 5 s — the heartbeat timeout). Changes
  still unanswered are reported as "may not have been saved" rather than leaving the dialog
  on *Saving…*.
- **The dialog reads `config.ini` as it opens** (the Config Handler is stateless), so it
  shows what CORE saved earlier in the session. An answer that arrives with no dialog open
  goes to the status line (*Setting … saved*, or *… not saved: …*).
- **Most settings apply at the next start; the reports folder from the next run** (the
  Sequencer reads it at each run start), and both pages say so. The theme and the window are
  previewed straight away.

**The window reads `[gui]` once, at startup** (`window_settings()`): `GUI.show()` goes
through `GUI._use_window()`, so `window_mode` decides full screen or a normal
window of `window_width` × `window_height` — `setMinimumSize(1000, 700)` still wins over
anything smaller. **View → Full Screen (F11)** toggles full screen for the session only;
leaving it returns to the mode in force (a normal window if that mode is full screen).
**Full screen means maximised** — `showMaximized()`, not `showFullScreen()`: a true full
screen takes the window's title bar and the taskbar with it, and on a bench machine that
leaves the operator no way to move, minimise or close the window and nothing to switch to.
The room is the point, not hiding the desktop. The menu bar and the title bar both stay on
screen, so the toggle is always reachable. And
`theme` goes through `GUI._use_theme()`. `light` (the shipped value) and `dark` are fixed and
the OS sync is **not** installed, so the operator's choice is not overruled; `system` detects
the OS scheme and installs the live OS sync. There is no View menu toggle for it any more:
the theme is changed, and previewed, in Edit → Settings. With no configuration at all (a test, a frontend started by hand) the template
values apply — 1280×720, light.

**The Recipe Creator reads the same setting** through `gui_theme.configured_theme()` — the
one reading of `[gui] theme` both windows share — and follows the OS the same way when it is
`system`. It never writes the configuration.

Tests pin the OS theme to light and point the config at a non-existent file
(`isolated_configuration` in `test_hmi_gui.py` and `test_settings.py`), so no test depends on
the machine running it.

---

## 10b. The top bar's run metadata

`TopBarContent.metadata_label` sits after the spacer, at the toolbar's right end (only the
engineering-mode banner, `engineering_label`, comes after it — §17), and shows
what the run has learned about the unit on the bench — `serial_number: SN-0042` — so the
operator can see which unit the bench believes is in front of them without opening a
report. Both labels are shown and hidden through their toolbar actions
(`metadata_action`, `engineering_banner_action`), never on the widget: a widget hidden
before it is added to a `QToolBar` is never laid out (fixed 2026-12-01 - neither ever
showed). The banner is one line, about 345 px at 13 px bold, so it fits beside the buttons
in the default 1280 px window.

It is filled by `show_run_metadata()`, from the `RunMetadata` event CORE relays from the
Sequencer, and emptied by `clear_run_metadata()` on `RecipeLoaded`: a different recipe
describes a different unit. **Empty and invisible until a run sets something**, so a recipe
that names no `report_metadata` costs no space in the bar.

The label knows nothing about serial numbers. It renders whichever globals the recipe named
in its `report_metadata` header, in that order.

## 11. Why the toolbar answers its own tooltips

Every control in `TopBarContent` carries a description — `describe()` sets the
tooltip (rich text: the action name bold, what it does under it) *and*
`accessibleName` / `accessibleDescription` with the same words in plain text, so
a sighted operator and a screen reader are told the same thing.

**The wording is state-driven, not fixed.** `_refresh_descriptions()` runs from
`_refresh_controls()` on every transition, and a disabled control says *why*:
`Start` reads "Open a recipe first." before a recipe is loaded and "A run is
already in progress." during one; **Start** reads **Resume** while the run is
held or pausing, and Pause is greyed with a paused tooltip (`set_paused()`, called
only by the GUI, which owns that state — §13). A greyed button that
does not explain itself is the one that gets filed as a bug.

**And the trap that made all of this invisible.** Qt shows **no tooltip for a
disabled widget** — a disabled widget receives no mouse events at all, so it
never gets the `ToolTip` event. Start, Pause and Stop are all disabled when the
window opens, which is exactly when their descriptions are most useful. The
event falls through to the toolbar instead, so `TopBarContent.event()` catches
`QEvent.Type.ToolTip`, finds the child under the cursor with `tooltip_at()`, and
shows that child's text itself. An *enabled* child handles its own tooltip and
the toolbar never sees the event.

`tooltip_at()` is split out because `event()` cannot be asserted on: the base
`QWidget` implementation accepts a `ToolTip` event whichever branch ran, so its
return value proves nothing.

**Unavailable looks unavailable** (2026-10-09). Every toolbar icon that can be disabled —
Open, ×, preview, Start, Pause, Stop, End run, Report (Folder never is) — is redrawn in `icon_disabled` by
`_refresh_icons()` while it is. The menus follow the same rule in
`styles.py`: `QMenu::item:disabled` (also when hovered, so a disabled entry does not light
up as if it could be clicked) and `QMenuBar::item:disabled` use `toolbutton_disabled`. That
covers File → Unload Recipe with nothing loaded, and Open Recipe / Open Recent during a run.

---

## 12. The step table's YAML panel

Resting the pointer **half a second on a step's name or description** — between runs or
during one — pops up a panel beside the cursor holding **the whole sequence that step belongs
to, exactly as the recipe file has it, syntax coloured, with that step's lines on a band and
scrolled into view** (changed 2026-10-13: it opened on a click; a click on a row now shows
the step on the right, §19). The panel answers the question the three columns cannot — which module, which inputs, what the output is checked
against, and what surrounds the step — without the operator leaving the GUI for a text editor.

Three files, each with one job:

| File | Owns |
|---|---|
| `recipe/step_source.py` | `step_sources_by_sequence(path)` — the file on disk to one `StepSource(text, first_line, last_line, python_file)` per row, keyed by sequence name. `python_file` is not the panel's: it is what the right-click *Open Python file* opens (§12b) |
| `yaml_highlighter.py` | `YamlHighlighter` — the colours, from `palette.py` |
| `step_yaml_popup.py` | `StepYamlPopup` — the frame, the step band, scrolling, sizing and placement |

`step_table.py` is the trigger and `gui.py` the wiring: the GUI calls
`step_sources_by_sequence` **once**, when `RecipeLoaded` arrives, and hands the right
sequence's tuple to `show_sequence()`.

**Reused by the Recipe Editor v2** (`helper_applications/recipe_editor/`), which shows this very
table beside the recipe text. Three public additions serve it and do nothing in pypts, which
never calls them: `set_click_panel_enabled(False)` — a click then highlights the row
(`highlight_row()`, `clear_highlight()`) and emits `row_clicked(row)` instead of opening the
panel; `set_result_column_visible(False)` hides the Result column; and
`context_menu_extender`, a callable given the right-click menu and its row to add entries of
its own. `top_bar.svg_icon()` (was `_svg_icon`) draws the editor's toolbar icons. Each `StepSource` is stored on its row's name cell under
`_YAML_ROLE` (`UserRole + 1`), beside the step id — one place per row, nothing parallel to keep
in step, and it survives `set_dark()`, which only rebuilds the Result column.

### What the panel shows (changed 2026-09-17)

**The sequence document as written**, from just after its `---` to just before the next —
comments, key spelling and formatting are the author's. It used to be one step's *effective
mapping*, re-rendered (lowercased keys, comments gone), because the rows an indexed step
(`{indexed: [...]}` values, `step/step.md` §2.9) expands into exist in no file. That problem is
now solved by pointing, not rendering: every row an indexed step produced highlights **the
authored block** it came from. An indexed `Sequence` call gives, per position, its call row
and the rows of the sequence it calls.

**Which sequence:** the one the clicked step is in. A row inside a called sequence (a
`Sequence` step's group) shows *that* sequence's document. **The call row itself shows the
sequence it calls, whole, with no band** (changed 2026-09-17, at the operator's request):
clicking a call is asking what it runs, not where it is written. `StepSource.first_line` is
then `step_source.NO_LINE` (-1), `highlights` is False, and the panel opens at the top.

Line positions come from `yaml.compose_all` nodes. A list item is bounded by the next item's
first line, with the blank lines and comments in front of that item trimmed off, so a band
covers the step and nothing of its neighbour.

### Why the GUI reads the recipe file

This is the one thing here that argues with §3, where "the old GUI parsed the recipe itself" is
defect #1 — the reason `RecipeLoaded` was given the whole recipe summary in the first place
(roadmap §1.15). The objection is answered by keeping it narrow: **the GUI does not learn the
recipe format.** Every bit of that stays in `recipe/step_source.py`, which reuses the parser's
own `normalize_sequence()`, `apply_defaults()` and `indexed_step.expand_indexed_step()` to count
rows the way the parser builds them; the GUI receives text and three numbers per row and only
indexes a tuple. It is the same shape as the LOG OUTPUT panel (§8), which reads the run log off
disk rather than routing it through messages.

**The ordering contract** is what makes indexing safe: `step_source` produces rows in the order
`Sequence.to_summary()` emits them — steps, then teardown, an indexed step once per position,
each `Sequence` step followed by the rows of the sequence it calls. `test_recipe.py` pins
the two together against `showcase_recipes/showcase_full.yml`, whose rows include many from
indexed steps and from called sequences, nested three deep.

One limitation, accepted: the file is read **once, at load**. Editing the `.yml` afterwards
makes the panel show the new file while the engine runs the old one.

### The widget

**A `QFrame` borrowing the `Qt.ToolTip` window flag, not a `QToolTip`.** A real tooltip is Qt's
to size, time and dismiss, and cannot hold a `QSyntaxHighlighter`. The flag alone gives what is
wanted: a top level that takes no focus, never steals the click, and is not a dialog — nothing
here blocks the GUI thread (§3).

**It scrolls** (it used to truncate at 30 lines). The panel is sized to its text, capped at
`_MAX_COLUMNS` (100) characters wide and `_MAX_SCREEN_FRACTION` (60 %) of the screen's height,
and scrolls past that. Width is measured in the polished monospace font — before polishing,
Qt measures the default font and every long line is cut. After `show()` the application
stylesheet can still take a few pixels, so `_grow_to_fit()` reads what the scroll bars still hide
and takes that room too, within the caps. On opening it scrolls so the step's first line has
`_CONTEXT_LINES` (3) above it — but only when the step would not already be in view from the top,
so a short sequence keeps its `sequence_name` header on screen.

**The step band** is one `QTextEdit.ExtraSelection` per line with `FullWidthSelection`, in the
palette's `yaml_step_highlight` token. Its own token because the light theme's panel background
and table header are the same pale blue, so neither could mark a line.

Placement is the cursor plus a small offset, clamped to `screenAt(cursor).availableGeometry()` —
a row near the right edge flips the panel back over the cursor, and a tall panel near the bottom
is pushed up rather than hanging off the display.

### The gesture: rest to open, move away to close, click for the step

**It opens on a half-second rest** (changed 2026-10-13, on request). History: it was a 1 s
hover rest at first (§1.27 of the roadmap), then a click, because a rest still opened a panel
nobody had asked for; it is a rest again, shorter, because a click now belongs to §19. The
table has mouse tracking on, so `cellEntered` reports every cell the pointer reaches;
`_entered_cell()` starts the single-shot `_hover_timer` (`HOVER_DELAY_MS`, 500) for a name or
description cell — `_POPUP_COLUMNS`, `(0, 1)` — and stops it on the Result, which has its own
tooltip. Reaching another row restarts it; reaching the row the panel is already open on does
nothing. `_hover_rested()` opens the panel only if the pointer is still on that row's name or
description (`_row_rect()` against `QCursor.pos()` — leaving the table is not a cell, so the
check is made at the end of the rest rather than on the way out). `open_yaml_popup(row)` is the
one place that opens the panel, so it carries the no-source case too, with a DEBUG line saying
why nothing opened. `stop_hover()` forgets a rest in progress: a click, `set_running(True)`,
`show_sequence()`, `clear()`, engineering mode and the panel switched off all call it.

**A click never opens it.** A click anywhere on a row — name, description or Result — closes
the panel and emits `step_clicked` (§19); a group's name stays its fold control (§12b). With
the panel off (Recipe Editor v2, `set_click_panel_enabled(False)`) there is no rest, and a name
or description click selects the row and emits `row_clicked`. `_POPUP_COLUMNS` is also what the
row highlight paints: the Result cell's background is the verdict chip and is never tinted.

**The table is grey during a run** (2026-10-13). `set_running()` sets the table's `running`
property and re-polishes it, which switches on the stylesheet rule
`QTableWidget#stepTable[running="true"]` (`styles.py`) — background
`palette.table_background_running`, alternate rows `palette.row_alternate_running`. Only the
background: the Result chips are per-item brushes and keep their colours, and so do the click
highlight and engineering-mode tints.

**It closes when the pointer is somewhere the gesture does not allow** (changed 2026-09-17).
While the panel is open a `QTimer` (`_POINTER_CHECK_MS`, 100 ms) hands `QCursor.pos()` to
`pointer_moved_to()`, which keeps the panel while the pointer is on that row's name or
description cell, on the panel itself — so the wheel can scroll it — or in the corridor between
where the pointer rested and the panel's nearest corner (`_CORRIDOR_SLACK`, 12 px), so the way there does not close
it. Anywhere else hides it. This **replaced** (2026-09-17) closing on a `Leave` event filter
on the viewport: moving onto the panel is a window change, which is exactly a leave the table would
have acted on, and a position check does not depend on the order in which Windows delivers
enter and leave events. `hide_yaml_popup()` stops the pointer timer, not the rest: the next
row's rest has already started by the time the panel is closed for leaving this one.

A report of the old panel not opening at all right after a recipe was loaded (2026-09-17) could
not be reproduced here — the table, the full GUI and the real load path all opened it on a
simulated click; real OS clicks could not be driven from the test harness. The enter/leave
dismissal was the most fragile part of that path and is gone; whether that was the cause is
**unconfirmed** until checked on a bench.

**The row highlight is painted per cell, not selected.** Qt's selection is off
(`SelectionMode.NoSelection`): a selection tint covers the whole row, the Result cell included,
which made a PASS chip a different green on the selected row. `_highlight_row()` instead sets the
background of the two `_POPUP_COLUMNS` cells to `palette.header_background` and leaves the Result
cell exactly as `_state_item()` made it. `_clear_highlight()` clears the brush with
`setData(BackgroundRole, None)` rather than painting white, so the alternating row colour comes
back. Highlight and panel are one gesture: `hide_yaml_popup()` does both, and `set_dark()` hides
first, because the tint would otherwise stay in the outgoing theme's blue.

**The panel opens during a run too** (changed 2026-10-13; it used to be suppressed for the whole
run). `set_running(True)` — `gui.py` sends it on `RunStarted` — closes a panel that is already
open, because `reset_to_pending()` is about to rewrite every row; after that a rest opens it as
between runs. A run writes only the Result column (`mark_running()`, `show_outcome()`), which
neither the panel nor the highlight touches, so a verdict arriving leaves both in place.
`mark_running()` may scroll the table to the running step; the row it is open on then moves from under
the pointer, and the pointer check closes the panel as for any other move away.

### The recipe preview (toolbar magnifier, 2026-09-17)

`TopBarContent.preview_button` sits right after Open, with a magnifier icon. It calls the
GUI's `show_recipe_preview()`, which shows **the whole recipe file as written** — read once per
load by `step_source.recipe_file_text(path)` into `GUI._recipe_text` — in a second
`StepYamlPopup`, `GUI.recipe_preview`, placed just under the button.

The same widget, built with two constructor options: `window_type=Qt.WindowType.Popup` and
`max_screen_fraction=0.8`. The `Qt.Popup` window type is the whole of the closing logic —
Qt hides a popup on the next mouse press outside it and on Esc — so there is no pointer
check and no event filter for it. `show_for(..., offset=(0, 2))` puts its corner at the
button instead of beside a cursor, and a negative `first_line` means no band.

The button is greyed until there is text to show: `show_recipe_loaded()` calls
`top_bar.set_preview_available(bool(text))`, so a recipe that loaded but could not be read back
off disk has no preview. It stays usable during a run — looking changes nothing. A new load
hides an open preview. The theme reaches it through `_apply_theme()`.

### Theming

The frame and the monospace text are a runtime `setStyleSheet` in `set_dark()`,
following `interaction_panel.py` rather than adding rules to `styles.py` — and here
that is **required, not a preference**: the blanket `QMainWindow, QWidget` rule and
the `QPlainTextEdit` rule in both sheets reach this widget and would otherwise paint
it as a log panel.

The syntax colours are per-character `QTextCharFormat`s (and the step band a per-line
extra selection, repainted by `StepYamlPopup.set_dark()`), so they are the fourth
member of the list in §10 that a stylesheet cannot reach at all —
`YamlHighlighter.set_dark()` rebuilds every format and calls `rehighlight()`, the
same contract that made `LogPanel` re-append its backlog. `StepTableContent.set_dark()`
forwards to the popup, so the existing `gui.py::_apply_theme` fan-out already carries
it; nothing was added there.

The eight tokens are `yaml_key`, `yaml_string`, `yaml_number`, `yaml_boolean`,
`yaml_null`, `yaml_comment`, `yaml_punctuation` and `yaml_step_highlight` (the band) — flat `str` fields on `Palette`
rather than one `dict` field, so `token_names()` picks them up and
`test_both_themes_define_every_token` and `test_every_token_is_a_hex_colour` cover
them for free. A `dict` would have had to join `NON_COLOUR_FIELDS` next to `verdicts`
and lose exactly that.

The rules are ordered broadest first and a later one overwrites an earlier one —
that is the whole precedence mechanism. `string` paints everything after a colon
(an unquoted scalar *is* a string in YAML, so one rule covers
`module: example_tests.py` and `value: 'Hello'` alike), then `key` and `punctuation`
take back what is structure — including inside a flow mapping — then number, boolean
and null repaint the scalars that are really those, and `comment` runs last so it
wins over all of them. The class was **copied** from
`helper_applications/recipe_creator/customGUIModules.py`, not imported: nothing in
`hmi/` imports `helper_applications/`, and the dependency would run the wrong way.

---

## 12b. Folding groups in the step table (2026-09-17)

A row that stands for a called sequence — `StepSummary.is_group`, one per `Sequence` step —
folds the rows under it away. **GUI only**: the engine already sends everything needed. Rows
arrive depth-first (`Sequence.to_summary()`) and each carries `depth`, so a group's rows are
exactly the rows after it that are deeper than it. No message, engine, report or CLI change.

**Hidden, never removed.** Folding is `QTableWidget.setRowHidden()`; the table stays a flat
`QTableWidget` rather than becoming a tree. Every row keeps its step id, so `mark_running()`,
`show_outcome()`, the YAML panel and the theme repaint work unchanged on a folded row, and
unfolding shows the verdict it already has. Rebuilding as a `QTreeWidget` was considered and not
needed.

The name cell carries, beside the id and the `StepSource`: `_DEPTH_ROLE`, `_GROUP_ROLE`,
`_EXPANDED_ROLE` and `_NAME_ROLE` (the bare name). Its text is `_name_text()`: four spaces per
depth level, and a group gets `▸` folded / `▾` unfolded before its name, after one space
(`_ARROW_LEAD`). A plain top-level step reads exactly as its name. (`▶`/`▼` and `►` were tried:
in the table font the pair renders at different sizes.)

**The arrow's box (2026-12-01).** So the arrow reads as something to click, the name column has
its own painter, `_FoldArrowDelegate` (`setItemDelegateForColumn(0, ...)`): the cell as usual,
then a 1 px rounded square (`_ARROW_BOX_RADIUS_PX`) round a group's arrow - `button_border` on
light, the dark theme's `accent_text` at `_DARK_BOX_ALPHA` on dark (`set_dark()` passes the
theme on). Drawn, not part of the text, so the folding, the YAML panel and the text the tests
read are unchanged; the `_ARROW_LEAD` space is what leaves room for it at the cell's edge.
`arrow_box()` (module level) is the one calculation for the drawing and the click: the
style's own text rectangle (`SE_ItemViewItemText`, so the tick box before the name is allowed
for), the style's text margin (`PM_FocusFrameHMargin`), the indent and the lead space, on the
first line of a name that wraps; a square of the glyph's ascent plus `_ARROW_BOX_PAD_PX`.

`_apply_folding()` is one pass down the table: after a folded group, every deeper row is hidden
until a row at its depth or shallower. Folding an outer group keeps the state of the groups
inside it, so unfolding it again shows them as they were. If the row the YAML panel is open on
gets folded away, the panel closes.

**Decisions (operator, 2026-09-17):**
- **Groups start folded** — every `show_sequence()` (a load, a sequence switch) folds all.
- **A run unfolds nothing.** `mark_running()` scrolls to `_visible_row_for(row)`: the row, or
  the nearest showing group above it. Folding and unfolding still work during a run.
- **In engineering mode (§17)** a click selects instead - except a click on the group's
  **arrow**, which still toggles it (`arrow_span(row)`: the box drawn round it,
  `arrow_box()`, with `_ARROW_SLACK_PX` either side; the press position comes from an event
  filter on the viewport, `_press_position`). The double-click toggles on any column, the name
  included.
- **Toggle:** a click on a group's **name** (arrow included) toggles it; a **double-click**
  anywhere on the row toggles it once. A double-click arrives as `cellClicked` then
  `cellDoubleClicked` (checked): on the name the click already toggled, so
  `_double_clicked_cell()` ignores column 0; on the description or the Result the click showed
  the step on the right (§19), so the double-click toggles. A click on a group's description or
  Result looks back at the group (§19); the YAML panel with the called sequence opens on a rest
  (§12).
- **Right-click** on the table: *Expand all* / *Collapse all* (`expand_all()` /
  `collapse_all()`), below the two open entries (next item). The same two are the **Unfold all** /
  **Fold all** buttons right of the Run | Summary tabs (§6 layout table).

**Right-click → open in an editor (2026-10-12).** `_show_context_menu()` builds the menu with
`_build_context_menu(row)` for the row under the pointer (`rowAt`, -1 below the last row):

- *Open recipe in text editor* — enabled whenever the table has rows; emits
  `open_recipe_requested`.
- *Open Python file* — the row's `StepSource.python_file` (§12), its path as the tooltip;
  enabled only when that is non-empty (a PythonModule row, generated from an indexed step or
  not), greyed out otherwise; emits `open_python_file_requested(path)`.

The table only asks; `gui.py` connects both signals to `open_recipe_in_editor()` (the
`_loaded_recipe_path`) and `open_python_file(path)`. Both are `@catch_and_report_errors()`,
report a missing file as a `report_problem` WARNING, and hand the file to
`_open_in_text_editor()` — the same OS-default-app path as File > Open Config, which now uses it
too: `QDesktopServices.openUrl`, falling back to Notepad / `xdg-open`. The OS default app cannot
be told a line, so the editor opens at the top of the file. Both entries work during a run and
in engineering mode; an edit applies once the recipe is opened again.

The row numbers in the vertical header follow the call tree, not the row positions
(`step_table.step_numbers()`, set as vertical header items when the rows are built): the
sequence's own rows are 1, 2, 3…, the rows of the group at 2 are 2.1, 2.2…, one level deeper
2.2.1, and the teardown steps carry on the top-level count. So folding a group never makes the
numbers skip (2026-12-01; they were the real row positions, 1, 2, 8, 12…, before).

## 13. Pause and Resume

Pause holds, Start resumes, and a real hold: the engine stops *between* main steps,
never inside one, and never in teardown. GUI only — the CLI and the API inherit the
DEBUG hooks and offer no command.

| When | Sent / received | Buttons | `recipe_label` / status bar |
|---|---|---|---|
| Pause clicked (`_pause`) | sends `PauseSequence` | Pause grey, Start = Resume | "Pausing after the current step..." |
| `RunPaused(step_name, position, total)` | the hold has begun | Pause grey, Start = Resume | "Paused before step 4/10 'measure'" |
| Start clicked while paused (`_start_or_resume`) | sends `ResumeSequence` | Pause lit, Start grey | "Running {recipe}..." |
| `RunResumed` | the hold ended (by Resume or Stop) | Pause lit, Start grey | "Running {recipe}..." |
| `RunStarted` / `RunFinished` | reset | `RunFinished`: Start lit, Pause grey | `RunFinished`: the run summary (below) |

**One owner.** `GUI._run_state` — a `RunState` (`run_state.py`): IDLE, RUNNING, PAUSING,
PAUSED, FINISHED, STOPPED, RUN_OPEN (an engineering run between passes) or ENDING (its
teardown at End run) — is the only copy of where the run is, and `_set_run_state()`
is its only writer. The setter renders everything the state determines: the status-bar
word (the member's value), `TopBarContent.set_paused(state.paused)` (which just shows
`_shows_resume` plus the Start/Pause enabled states while a run is on, and never resets
anything itself), and the enabled state of what a run forbids — recipe opening, Restart,
engineering mode (`state.in_progress`: RUNNING, PAUSING, PAUSED, ENDING; engineering mode
also while an engineering run is open, §17). Start is `_start_or_resume`: it sends
`ResumeSequence` while `_run_state.paused` (PAUSING or PAUSED), `StartSequence` otherwise.
Start resumes from the click on (PAUSING), not from `RunPaused` (PAUSED), because the hold
only begins when the current step ends — a long wait — and Resume is also how a pause that
has not begun is cancelled (the engine answers that with no event).

**Run summary.** `RunFinished` sets `recipe_label` (above the step table) to
`run_summary(recipe, result)`: "Done - {recipe}", or "Stopped - {recipe}" for `STOP`. No
verdict and no counts: the picture area shows those (§18, "After a run"). Whatever label a
pause, a Resume or a `RunResumed` left is replaced.

**Status bar.** One state word for the run — the `RunState` value `_set_run_state()` shows:
Idle, Running, Pausing, Paused, Finished, Stopped, Run open or Ending run. CORE's "Report generated: <path>"
`StatusChanged` arrives right after `RunFinished`; the `ReportReady` behind it puts the
state word back.

**Crossing messages are self-correcting.** Resume sets the label on the click *and* on
`RunResumed`. A `RunPaused` that crosses a Resume click sets Resume/"Paused..." again,
and the `RunResumed` the engine sends for that hold puts both back. A pause that lapses
(no main step left) gets no `RunPaused`; the run ends with `RunFinished`, which clears
the state.

**Prompts stay usable.** Nothing is blocked while pausing or paused — the step running
when Pause is pressed may be a question that must be answered before the hold begins.
Stop works while a run or a pass is moving, pausing or paused; it is greyed while an
engineering run's teardown runs (`ENDING`, `top_bar.show_run_ending()`) and between its
passes (`RUN_OPEN`, where End run closes the run). The step table's panel gate (§12) stays on for the whole
run, a hold included.

## 14. The Run | Summary tabs

The left pane has two tabs, `ViewTabBar` in `view_tabs.py`; the right column (prompts,
log) is never covered by them. `TAB_RUN` shows `run_stack` — the idle placeholder, then
the step table from the first `show_sequence()` on. `TAB_SUMMARY` shows the
`SummaryPanel`. `PtsMainWindow.show_tab()` opens one, as a click would.

**The Summary tab (2026-10-14)** replaced the Results tab, whose per-value result tree the
step card (§18, §19) and the Result tooltip had made redundant. It sums up the run as a
whole. **No new message:** everything comes from the events the window already handles;
`HmiClient.show_run_started()` is passed the whole `RunStarted` for it (`hmi/hmi.md`).

| File | What |
|---|---|
| `run_record.py` | `RunRecord` — no Qt. One run, from `RunStarted` on: `RunRecord.start(event, sequence_name, recipe, now, wall)`; `step_started()` / `step_finished()` / `finish()` / `set_metadata()` / `report_ready()`; then `duration()`, `counts()`, `counts_text()`, `pass_rate_text()`, `failures()`, `slowest()` (`StepTime`, `SLOWEST_COUNT` = 5), `run_folder()`, `csv_path()` |
| `summary_panel.py` | `SummaryPanel` — the view: `set_recipe()`, `set_record()`, `refresh()`, `set_dark()`; signals `failure_clicked(UUID)` and `open_requested(str)`. `SummaryBadge`, the card `_Card`, a file row `_FileRow`; the texts `NO_RUN_TEXT`, `NO_RECIPE_TEXT`, `NO_FAILURES_TEXT`, `NO_TIMES_TEXT`, `ENGINEERING_RUN_TEXT`, `REPORT_PENDING_TEXT`; the file names `FILES` |

The page, in a scroll area — before the first run, `No run yet.` and the loaded recipe
(name, version, how many sequences, the main one); after it, four cards:

| Card | Shows |
|---|---|
| RESULT | the run's verdict on its chip (`Running...` until `RunFinished`); the recipe and its version; `Sequence: <name>` — the one this window last asked to run (`GUI.start_sequence()` remembers it: `RunStarted` does not name it); `Started <local time> · took 4:07.3` (`still running` before the end); `pypts <version>`; for an engineering run (`keep_open`), `ENGINEERING_RUN_TEXT`: each step counts with its latest result that was not SKIP (`RunRecord.step_finished()` replaces a step's earlier result in place, never with a SKIP) |
| METRICS | one badge per verdict that occurred, in `run_display.COUNT_ORDER`, and TOTAL; the pass rate — PASS over PASS + FAIL + ERROR, the steps that were judged (`92 % passed (12 of 13 judged steps)`), hidden when none was; the 5 slowest steps with their times |
| FAILURES | every FAIL and ERROR step on its chip, as a link, with its reason; else `No failures.` A click: `GUI.show_failure()` opens the Run tab, scrolls the row into view (`StepTableContent.scroll_to_step()`) and looks back at the step (§19) — the step card shows it, and a click outside the step table ends it as usual |
| UNIT & REPORT | the `report_metadata` values (`serial_number: SN-1`); the run's files — Report, Results (CSV), Run log, Run folder — each by its last part (the whole path on hover) with an **Open** button: `GUI.open_run_file()` hands it to `QDesktopServices`; one that is gone, or that nothing opens, is a WARNING (`report_problem`). Before `ReportReady`: `The report is written when the run ends.` (an engineering run has a preview after each pass) |

**What counts** is what the step card and `RunProgress` count: not a `Sequence` call row —
the group rows come from the `RecipeLoaded` the run started under. **Times** are the GUI's
own (`time.monotonic()` at each event), like the step card's: they can differ from the
report's `duration_s` by the time a message takes. **The CSV** is `<stem>.csv` beside the
report, or `report.csv` when the Report could not rename it — whichever is on disk.

| When | `RunRecord` / Summary tab | Tab |
|---|---|---|
| Recipe loaded, or a sequence shown (`show_sequence`) | the record is kept — the summary outlives a reload | Run |
| `RunStarted` | a new record (`set_record()`) | Run; any pulse stops |
| `StepStarted` / `StepFinished` | timed and counted — live, openable during the run | unchanged |
| `RunMetadata` | `set_metadata()` | unchanged |
| `RunFinished` | `finish(result, outcomes)` — its outcomes replace the ones collected | unchanged; if `outcomes` is not empty, Summary pulses |
| `ReportReady` | `report_ready()` — the files appear | unchanged |
| `RecipeUnloaded` | no record, no recipe | Run |

**The pulse.** The GUI never jumps to Summary by itself; it asks for a look instead.
`ViewTabBar.start_pulse(index)` gives that tab the selected-tab background
(`tab_selected_background`, the open Run tab's colour) and fades it to
`tab_pulse_background` and back — light `#D6E6F7` → `#9CC3F0`, dark `#005BAC` →
`#0033A0`, blue to a deeper blue — `PULSE_PERIOD_MS` (2400) per cycle, eased: a
`QVariantAnimation` looping forever and a `paintEvent` that fills the tab *before* the
stylesheet paints it. An unselected tab has no background of its own, so the fill shows
through and the label is the stylesheet's own (`tab_text`, not the selected text colour)
— only the background pulses. It stops (`stop_pulse()`) when that tab is opened, by a
click or `show_tab()`, and at `RunStarted`. A tab already open does not pulse. The fill
copies the tab's box that `styles.py` draws, held in `view_tabs.py` (`_TAB_RADIUS`,
`_TAB_MARGIN_RIGHT`) — change those with the `QTabBar::tab` rules, and give an unselected tab a background there and the pulse is hidden under it.
Colours come from `palette.py`, and `set_dark()` follows the theme.

## 15. The run progress bar (2026-09-17)

`run_progress.py`, `RunProgress`, built by `PtsMainWindow` as `run_progress` at the top of
the right-hand pane, over `CenterContent` and level with the Run | Summary tabs. A
`QProgressBar` (`runProgressBar`, 8 px high, stretched across the pane, no text of its own)
and a `QLabel` (`runProgressLabel`) at its right end reading
`progress_text(done, total)` — `6 / 15 (40 %)`, the percentage rounded down.

**GUI only.** No message was added and CORE is not involved: the total comes from the
`SequenceSummary` the step table is filled from, the ticks from the `StepFinished` events
the table already receives.

| When | `RunProgress` |
|---|---|
| `show_sequence()` (a recipe loaded, or `open_recipe_and_start()` naming a sequence) | `show_sequence(summary)` — counts the rows, back to 0 |
| `RunStarted` | `reset()` — back to 0 on the sequence already shown |
| `StepFinished` | `step_finished(outcome)` — one tick if the row counts |
| `RunFinished` | nothing — the bar keeps its final fill until the next run or selection |
| `RecipeUnloaded` | `clear()` — nothing counted, so the bar hides |

**What counts: every row whose `StepSummary.is_group` is False**, at any depth — steps of
called sequences and teardown steps included, whether their group is folded in the table
or not (§12b; the count comes from the summary, not from the table). A `Sequence` call row
does not count: it finishes only after everything inside it, so it would be a tick for
nothing new.

**Every verdict counts**, SKIP and STOP included. The engine sends one `StepFinished` per
row even for a row it never ran (`Step.run_steps` with a skip reason), so a stopped run
still fills the bar. Finished ids are kept in a set, so an event seen twice is one tick.

**Hidden until there is something to count** — at startup, and for a sequence with no
counted rows, where a `0..0` range would turn the bar into Qt's busy indicator.

**Always green.** The fill is `progress_fill` on a `progress_track` groove, both themed
tokens in `palette.py`, applied by the stylesheet rules in `styles.py`. Nothing is painted
per item, so a theme change needs no `set_dark()` here.

## 16. Unloading the recipe (2026-10-09)

**Two ways in, one funnel.** The toolbar's `unload_button` — a small × (`_CROSS_SVG`), right
after the Open folder — and File → `Unload Recipe` (`unload_recipe_action`, under Open
Recent) both call the inherited `HmiClient.unload_recipe()`, which sends `UnloadRecipe`. Both
are enabled only with a recipe loaded and no run in progress: the top bar tracks
`_recipe_loaded` (set by `show_recipe_loaded()`, cleared by `show_recipe_unloaded()`) and
greys the × in `show_run_started()`; the menu entry follows through
`_set_recipe_opening_enabled()` and `show_recipe_loaded()`. The × is drawn in the toolbar
icon colour, `icon_disabled` when greyed, and its tooltip says why (`No recipe is loaded.` /
`Not while a run is in progress - stop the run first.`). No confirmation dialog.

**The GUI resets on CORE's answer, not on the click.** `show_recipe_unloaded()` runs on
`RecipeUnloaded` and puts the window back as it opened:

| What | Back to |
|---|---|
| GUI state | `current_recipe`, `_requested_recipe_path`, `_loaded_recipe_path`, `_recipe_yaml`, `_recipe_text`, `_run_outcomes`, `_running_recipe_name`, `report_path` and a pending start all cleared; `_set_run_state(IDLE)` puts the status word, the pause flag and the greyed menus back |
| Top bar | `TopBarContent.show_recipe_unloaded()` — Start / Pause / Stop / Recipe / Close greyed, run metadata cleared; Open stays enabled |
| Left pane | `step_table.clear()` (no rows, popup closed), `run_progress.clear()` (hidden), results emptied, pulse stopped, `run_stack` on the idle logo, the Run tab open |
| Centre | `center.cancel_pending()` + `set_recipe(None)` (the header's clock stops) + `show_idle()` |
| Labels | `No recipe loaded`, title `pyPTS`, `Status: Idle` |

The recents list stays — it is the operator's history, not the recipe's.

**Then the run log carries on in a new file** — `start_new_log_file()`:

1. `next_log_file_path(get_log_path())` names a new file beside the old one
   (`utilities/utilities.md`).
2. INFO `Run log continues in <new file name>` — still on the old file.
3. `log.switch_log_file(path)` queues `SwitchLogFile` to the Logger and makes
   `get_log_path()` name the new file. The Logger opens the new file, then closes the old one.
4. `log_run_log_header("gui", path)` — the three startup lines, word for word — and INFO
   `Run log continues from <old file name>`: the top of the new file.
5. The tail stops, the panel empties, and `LogFollower.expect_new_session_log()` makes
   `poll()` wait each tick until the file exists, then follow it. If it has not appeared
   within `NEW_LOG_WAIT_S` (5 s, `log_follower.py`) — the Logger could not open it and kept
   the old one — the panel says `Could not open the run log: <path>` and a WARNING is logged.

Steps 2–4 travel on the one log queue from one process, so their order is the files' order.
With no run log (a test, a frontend started by hand) the switch is skipped and the panel is
left alone. Only the GUI process learns the new path: the launcher's `Engine.log_file_path`
keeps naming the first file, which nothing reads after startup.

The engine side — CORE dropping `Core.recipe`, the Sequencer dropping its last recipe and the
cached test modules — is in `core/core.md` and `sequencer/sequencer.md`.

## 17. Engineering mode (2026-10-12)

Edit → **Engineering Mode** (`engineering_action`, checkable, after Recipe Editor v2) turns the
step table into a picker, and every Start and Space into a **pass of one engineering run**
(`StartSequence(keep_open=True)`, `sequencer/sequencer.md` → *Runs and passes*): the first
opens the run - its folder, run log, report, globals and devices - and every later one runs
in the same run, until **End run**.

- **Start** runs every ticked step, ticked teardown rows included.
- **Space — retest.** Click / Ctrl-click / Shift-click rows, press Space: only those steps run.
- **Leave steps out — the tick boxes.** Every name cell gets a tick box; an unticked row is
  greyed (`text_muted`; only the colour changes, never the font, so rows stay put). A step a
  pass leaves out records nothing: its row keeps what an earlier pass gave it.
- **End run** (the top bar, §17 below) closes the run: the whole teardown list runs once more,
  the devices close, and the final report is written. Between passes the report is a preview
  (`IN PROGRESS`), rewritten after each pass.

A step's result is its latest that was not SKIP: a later pass replaces it, a pass that was
stopped or halted before reaching it does not. The step table (`show_outcome()`), the Summary
tab (`RunRecord.step_finished()`), `RunFinished` and the HTML report all follow that rule.

**The recipe stays in CORE.** The GUI sends step UUIDs it already has (`StepSummary.step_id`)
as `StartSequence.excluded_step_ids`; the step layer does the leaving out (`step/step.md` §3,
`sequencer/sequencer.md`, `core/core.md`). GUI only — the CLI, headless mode and `Pts` keep
the defaults, one pass per run.

**The window** (`gui.py`):

| Piece | What it does |
|---|---|
| `set_engineering_mode(on)` | `engineering_action.toggled` lands here: INFO `Engineering mode switched on.` / `... off.`, `step_table.set_engineering_mode(on)`, the status bar's `engineering_label` (`ENGINEERING MODE`, `QLabel#engineeringLabel`, `palette.danger`) shown or hidden, `top_bar.set_engineering_mode(on)` — the toolbar's right corner shows `top_bar.ENGINEERING_BANNER_TEXT` ("With great engineering mode comes great responsibility", `QLabel#engineeringBanner`, 13 px bold, `palette.danger`) — and `update_window_title()`. |
| `update_window_title()` | The one place the window title is set after construction: `pyPTS`, or `pyPTS: <recipe name>` with a recipe loaded (`current_recipe`), plus `ENGINEERING_TITLE_SUFFIX` (`  [ENGINEERING MODE]`) while the mode is on — so the taskbar shows the mode too. Also called by `show_recipe_loaded()` and `show_recipe_unloaded()`. |
| `retest_shortcut` | A `QShortcut` for Space on the step table, `WidgetWithChildrenShortcut` — so it fires only while the table has the focus, and a space typed into the interaction panel stays a space. Calls `run_selected_steps()`. |
| `run_selected_steps()` | Sends `start_sequence(<the sequence on show>, step_table.retest_exclusions(), keep_open=True)`. Does nothing (one DEBUG line) outside engineering mode, with no recipe, while steps run, or when nothing picked would run. |
| `_start_or_resume()` | In engineering mode, Start sends `step_table.left_out_exclusions()` with `keep_open=True`. Resume is unchanged. |
| `_engineering_run_open`, `_run_dir` | Set from `RunStarted` (`keep_open`, `run_dir`), cleared on `RunFinished`: an engineering run is open, passes and the time between them included. |
| `_set_run_state()` | Greys `engineering_action` while steps run **and** while an engineering run is open: the mode cannot change until End run. `set_engineering_mode(False)` refuses too (INFO `Engineering mode stays on while the run is open. End the run first.`, the action ticked again with its signals blocked). |
| `show_pass_started(event)` | Pass 1 came with `RunStarted`, which set the window up. A later pass does not reset the table: `top_bar.show_run_started()`, `step_table.set_running(True)`, `run_progress.reset()`, `center.run_started(_run_dir)` (a fresh live view), the Run tab; the label `Running pass N of <recipe>...`; `RunState.RUNNING`. |
| `show_pass_finished(event)` | `step_table.set_running(False)`, `top_bar.show_run_finished()` (controls back, End run enabled), `center.run_finished(<pass result>)`, the Summary tab refreshed and pulsing, the label `Pass N: <RESULT> - the run stays open until End run`, `RunState.RUN_OPEN` (status word `Run open`, not in progress). |
| `end_run()` | The End run button: `HmiClient.end_run()` (`EndRun`). |
| `top_bar.end_run_button` | `END_RUN_LABEL` ("End run", `_END_RUN_SVG` in `palette.icon_stop`), after Stop. Shown only in engineering mode - through its toolbar action, `end_run_action`, which `TopBarContent.set_engineering_mode()` shows and hides (a widget in a `QToolBar` is hidden through its action). Enabled while an engineering run is open and nothing runs (`set_run_open()`, `_refresh_end_run()`); its tooltip says why not otherwise. `show_run_ending()` greys every run control while the teardown runs. |
| `show_run_ending()` | `top_bar.show_run_ending()` (every control greyed), the table running, a fresh live view for the teardown, the label `Ending the run of <recipe>...`, `RunState.ENDING` (in progress). |
| `show_run_finished()` | Clears `_engineering_run_open` and `top_bar.set_run_open(False)`, as well as what it always did; then runs `_after_run_end` if an open or an unload was waiting for the run to end. |
| `open_recipe()` / `unload_recipe()` | With an engineering run open (between passes - while steps run both are greyed): INFO `The engineering run ends before another recipe is opened.` / `... before the recipe is unloaded.`, the open or unload kept in `_after_run_end`, and `end_run()`; it happens on the run's `RunFinished`. Loading straight away would repaint the table under the run's teardown events. |

**The step table** (`step_table.py`):

- `set_engineering_mode(on)` closes the YAML panel; **the panel stays off** for as long as the
  mode is on — a click selects instead (`_clicked_cell()` hands it to `_engineering_click()`).
- **Selection** is the widget's own `_selected_rows`, painted per cell on Name and Description
  in `palette.engineering_selection` — not Qt's selection, which would tint the Result chips
  (the same reason as the click highlight, §12). Plain click: that row alone; Ctrl: that row in
  or out; Shift: every showing row from the last plain or Ctrl click (`_anchor_row`). A group
  row takes every row under it along (`_descendant_rows()`).
  `_paint_engineering_row()` changes colours only - never the font or the text - and writes
  only the roles that differ (`_set_brush_if_changed()`); a click ends with one
  `viewport().update()`. Rewriting every cell's font on every click made the rows (sized to
  contents) re-measure mid-repaint and left stale tint on description cells.
- **Tick boxes** are the name cell's own Qt check state, plus `_TICK_ROLE` holding the last
  settled value, which is how `_item_changed()` tells a tick change from every other
  `itemChanged` (a background, a font). Unticking a row unticks everything under it; ticking a
  row ticks everything under it and every group above it (`_ancestor_rows()`), so a ticked step
  never sits in an unticked group. Qt emits `itemChanged` and then `cellClicked` for the same
  release, so `_tick_just_changed` makes the click that toggled a box leave the selection alone
  (cleared again on the next event-loop turn, for a box toggled from the keyboard).
- **`retest_exclusions()`** — a step runs when it is selected and ticked; a group runs when
  anything under it runs (it is only the way in), or, empty, when it is selected and ticked
  itself. Returns every other row's id, or None when nothing would run. Picking one step inside
  a called sequence therefore runs that step and enters its groups, and nothing else — their
  teardown included.
- **`left_out_exclusions()`** — every unticked row's id; `()` outside the mode.
- **Frozen while steps run**: `set_running(True)` removes `ItemIsUserCheckable` (the ticks
  stay) and selection clicks are ignored; `set_running(False)` gives both back - between
  passes as after a run. The selection survives the pass, so Space repeats the retest.
- **A SKIP never replaces a result** (`show_outcome()`): `_kept_outcomes` holds each row's
  last result that was not SKIP since `reset_to_pending()` (a new run); a SKIP outcome shows
  that one instead, when there is one.
- **Session only, and clean every time.** `show_sequence()` (a load, a sequence switch),
  `clear()` (an unload) and switching the mode off drop the selection and the ticks; nothing is
  written to `config.ini`. `set_dark()` repaints the selection and grey in the new theme.
- Folding: §12b — the arrow, or a double-click, while the mode is on.

---

## 18. The right column during a run: the step card and the pictures (2026-10-12)

The top of the right column (`InteractionPanel`) is no longer only the prompts'. For the
whole run a **step card** (`RunHeader`) sits above everything else — the running step's
name, description, state chip, times and counts, and its results. Under it, a recipe may
name `image_path` on any step and on a sequence (`docs/Usage_manuals/recipe_guide.html`, `step/step.md` §3.8);
the GUI shows it while that step or sequence runs, and **nothing** when no picture applies —
the picture area is hidden (`show_no_picture()`) and a stretch at the bottom of the panel
keeps the card and any question at the top. (Changed 2026-10-13: a run card used to fill
the picture area then, and for a while the plain logo did.) A step may also name `graph:`
(`docs/Usage_manuals/recipe_guide.html`); the picture area then shows the live XY graph of that stream (§20)
instead of a picture — one more state of the same decider, not a widget managed beside it
(2026-11-02).

**No new message.** The pictures arrive once, in `RecipeLoaded`: absolute paths on
`StepSummary.image_path` and `SequenceSummary.image_path`, resolved by the recipe parser;
a step's stream name on `StepSummary.graph`, as the recipe wrote it. The stream's samples
never travel in a message: the GUI reads the file the engine writes,
`stream_csv_path(RunStarted.run_dir, graph)` (`pypts.stream_handler`,
`<run folder>/streams/<safe name>.csv`). Everything else comes from the events the window
already handles — `RunStarted`,
`SequenceStarted`/`Finished`, `StepStarted`/`Finished`, `RunFinished` — which `gui.py`
passes on to `CenterContent` (`run_started(run_dir)`, `sequence_started()`, `step_started()`,
…; `set_recipe()` on load and unload).

| File | What |
|---|---|
| `run_display.py` | `RunDisplay` — no Qt. The running stack, the picture to show (`image_path`) or the stream to draw (`graph`), the header's numbers (`current_step()`, `run_started_at`, `count_text()`, `last_failure`); what each step had, for §19 (`review()`); `counts_text()`, `steps_counts_text()` |
| `run_header.py` | `RunHeader` — the step card, drawn from a `RunDisplay`: `heading_label` (`NOW RUNNING`, or `LOOKING BACK` §19), `step_label`, `description_label`, `state_label` (the chip), `info_label` (the time line), `results_label`, `error_label`, and for a looked-back group `steps_heading_label` and `steps_label` in `steps_area` (§19); `show_live()` / `show_review()`, `state_text()`; a `QTimer` every `TICK_MS` (100 ms) while a run is on; `elapsed_text()` (`m:ss.t`, `h:mm:ss.t`; tenths cut down, not rounded; the GUI's own timing from event arrival, not the report's `duration_s`), `review_state_text()`, the texts `RUNNING_TEXT`, `PENDING_TEXT`, `NO_RESULTS_YET_TEXT`, `NO_VALUES_TEXT` |
| `center_view.py` | `CenterContent` owns the `RunDisplay` and keeps the run's folder (`_run_dir`, from `run_started(run_dir)`, until the next `run_started()` or `set_recipe()`); `_show_run_view()` refreshes the card and puts the graph or the picture on screen — or, with none, hides the picture area |
| `interaction_panel.py` | `run_header` on top, hidden outside a run (`show_live_header()`, `hide_header()`, `is_showing_header()`); the picture area is `image_label`: `set_image()`, `show_no_picture()`, `is_showing_picture_area()` (true for a graph too), `is_showing_logo()`, `is_showing_no_image()`, `set_run_result()`, `run_result_shown()`. Under it, hidden unless a graph is shown, `stream_graph` (a `StreamGraph`, §20): `show_graph(name, csv_path)` (live), `show_static_graph(name, csv_path)` (False when the file is missing), `is_showing_graph()`. Showing the graph hides `image_label` and the missing-image text; every picture (`_set_image_from_path()`, so also the logo and a question's picture) and `show_no_picture()` stop and hide the graph — its per-stream state is kept, so it comes back caught up. `set_dark()` reaches it |
| `resources.py` | `load_no_image_pixmap()`; `load_run_result_pixmap(file_name)` with `RUN_PASSED_IMAGE` / `RUN_FAILED_IMAGE` — never tinted: the green and red words are the point; transparent background |
| `images/CERN_Logo_passed.png`, `images/CERN_Logo_failed.png` | the end-of-run pictures; `.license` sidecars like `CERN_Logo.png`'s |
| `images/no_image_available.png` | "No image available", CERN 2026, LGPL-2.1-or-later (sidecar `.license` beside it); greys and white on a transparent background, never tinted |

**Which picture.** `SequenceStarted` pushes the sequence's picture onto a stack,
`StepStarted` the step's; the matching `...Finished` pops it, and anything left above it
(a lost event cannot leave a stale picture). The **innermost** one set is shown. So a
step's picture goes when the step ends; a step without one shows its sequence's; inside a
called sequence with neither, the calling `Sequence` step's (still running — its
`StepFinished` comes after its children's), and so on outward; nothing anywhere, no picture.
Sequences are looked up by name, case-insensitively — a called sequence's
`SequenceStarted` carries the name of its own document.

**Which graph** (2026-11-02). A step's `graph:` is one more thing a stack entry can set;
sequences never carry one. The innermost entry that sets a graph **or** a picture decides:
if it has a graph, `RunDisplay.graph` names it and `RunDisplay.image_path` is None — so a
step's own graph wins over its own picture. A `Sequence` step's graph shows under its inner
steps that set neither (unless the called sequence has a picture of its own, which is
innermost), an inner step's own picture or graph takes over while it runs, and the group's
graph comes back when it ends. The graph lives exactly while its step runs: its
`StepFinished` pops it like a picture. `_show_run_view()` calls
`show_graph(graph, stream_csv_path(_run_dir, graph))` — `Waiting for stream <name>` until the
file appears — or, in a run without a run folder (`run_dir` ""), `show_no_picture()`: there
is no file to wait for. `run_started()` calls `stream_graph.forget_run()`; `run_finished()`
does too — the graph goes and its stream files are let go of — before the logo with the
verdict comes back; `set_recipe()` puts the logo back if a looked-back graph is on screen,
then forgets the streams and the run folder.

| When | The picture area shows |
|---|---|
| No run (no recipe, or loaded and not yet run) | the CERN logo; no step card |
| After a run | the logo marked "TESTS PASSED" (`CERN_Logo_passed.png`: PASS, DONE) or "TESTS FAILED" (`CERN_Logo_failed.png`: FAIL, ERROR, STOP); SKIP keeps the plain logo — `center_view.run_result_image()`. Above it, on the left, `InteractionPanel.run_info_label`: "Recipe: {name}" over "Run time: {elapsed_text}" (`interaction_panel.run_info_text()`; the run time is measured by `CenterContent.run_finished(result, recipe_name)` from `RunDisplay.run_started_at`), shown and hidden with the badges. Under it, on the left too, `InteractionPanel.run_counts_row`: Summary-tab `SummaryBadge`s for TOTAL and `interaction_panel.END_OF_RUN_COUNTS` (in the order TOTAL, PASS, DONE, SKIP, FAIL, ERROR — zeros shown, STOP left out), from `RunDisplay.counts` (no group rows; TOTAL counts every verdict, STOP included), handed over by `run_finished()` through `set_run_result(image, counts, info)` (`info` is the `run_info_text()` for `run_info_label`); visible exactly while that logo is (`_refresh_run_counts()`, `is_showing_run_counts()`), so a look-back hides it. It stays until the next run starts or a recipe is loaded or unloaded (`InteractionPanel.set_run_result(None)`). No step card |
| A question with its own picture is open | that picture — the run's view comes back once it is answered (`CenterContent._answer()`), a graph caught up (the stream kept recording); the step card stays on the step that asks |
| A question without a picture is open | the run's view stays (its picture, its graph, or none) — `CenterContent._question_shown()` |
| A run, a graph applies (rule above) | the live graph of that stream, under the step card; `Waiting for stream <name>` until its file exists |
| A run, a graph applies, but the run has no run folder | nothing: the picture area is hidden |
| A run, a picture applies | that picture, under the step card |
| A run, none applies | nothing: the picture area is hidden, the step card says it all |
| A named picture is missing or will not load | "No image available" (`_refresh_visual()`; never the logo, which would look like nothing was asked for), with `missing_image_label` under it: `interaction_panel.missing_image_text(path)` — "This picture could not be found: <path>" or "This file could not be shown as a picture: <path>", and what to check (`image_path` in the recipe; a relative one is read from the recipe's own folder). Selectable, so the path can be copied; hidden whenever anything else is on screen |
| A step's name or Result was clicked during or after a run | that step in the step card, and its picture or graph if it had one — §19 |

**The step card** — top to bottom:

| Line | Live | Looking back (§19) |
|---|---|---|
| heading | `NOW RUNNING` | `LOOKING BACK` |
| name, description | the innermost running step's (18 px bold; muted 14 px, hidden when empty — the card's other lines are 13–14 px) | the clicked step's |
| state chip | `Running...` on the `RUNNING` verdict chip | its verdict on that verdict's chip; `Not run yet` (`PENDING`); `Running...` |
| time line | `Run 4:07.3 · Step 0:12.5` (to the tenth, ticking every 100 ms; paused time is not taken off), the verdicts so far in `run_display.COUNT_ORDER` (`2 PASS · 1 FAIL`) counted like `RunProgress` (no group rows, every verdict), `Last failure: <step>` | `Took 0:12.5`; hidden before it has finished |
| results | `No results yet.` | the values (`describe_step_values()`, as the Result tooltip; `No values recorded.` for none), then the error text in the FAIL chip's colours; hidden for a step not run yet. Selectable |
| steps | hidden | a group row only (§19): `Steps: 4 PASS · 1 SKIP`, then every step under it; hidden for a step |

Every line but the chip takes the card's full width and wraps. Only the chip is added with
`AlignLeft`, to stay a pill: a word-wrapped `QLabel` given an alignment gets its narrow
preferred width and too little height, which cut long results lines off (fixed 2026-10-14,
`test_run_header.py`).

Between steps the name reads `-` and there is no chip and no results line. `RunStarted`
shows the card and starts the clock; `RunFinished` stops the clock, hides it, tears any
graph down and brings the logo back, marked with the run's result (table above).

## 19. Looking back at a step (2026-10-13)

A click on a step row — **name, description or Result** — **during or after a run** puts that
step in the step card — marked `LOOKING BACK`, with its state chip, `Took 0:12.5` and its results (§18) —
and shows the picture or the graph it had, or none.
The YAML panel opens on a half-second rest instead (§12; at first one click did both, then
only the description opened it). GUI only:
nothing is sent, CORE and the engine know nothing of it, and no message or field was added.

| File | What it adds |
|---|---|
| `step_table.py` | `step_clicked` (the row's step id, as `Signal(object)`), emitted by `_clicked_cell()` for a click on the name, the description or the Result with the YAML panel on; that click closes the panel. A group's name stays its fold control and emits nothing — a group is looked at through its description or Result |
| `run_display.py` | Every started step is remembered (`_Seen`): the picture or graph on screen once it was innermost (an inherited group graph included), its start and finish (`step_finished(outcome, now)`), its outcome. `review(step_id)` → `StepReview(step, state, image_path, outcome, duration, steps, graph)`, `state` one of `REVIEW_PENDING` / `REVIEW_RUNNING` / `REVIEW_FINISHED`; None before the first run since the recipe was loaded (`has_run`). For a group row `steps` holds a `StepReview` of every step under it (below); `()` for a step. `is_running_step()` |
| `run_header.py` | `show_review(review)` — the step card stands on the step until `show_live()` (`step_review_card.py`, a separate card under the header, was folded into it on 2026-10-13); a group's steps list (below) |
| `interaction_panel.py` | `show_review(review, graph_path=None)` — the card, and the static graph, the picture or `show_no_picture()`; `is_showing_review()` |
| `center_view.py` | `review_step(step_id)` (passes `stream_csv_path(_run_dir, review.graph)` when both are set), `close_review()`, `is_reviewing()`; `_show_run_view()` leaves the card and the picture area alone while reviewing |
| `gui.py` | `step_table.step_clicked` → `center.review_step`, then `OutsideClickWatcher.watch()` |

**Recorded, not worked out from the recipe.** A `Sequence` step runs its own fresh copy of
the called sequence (new step ids), and a row does not say which sequence a group calls,
so the innermost-picture rule of §18 cannot be replayed from `RecipeLoaded`. What was on
screen is recorded at `StepStarted` instead — exactly what the operator saw. A step not
started yet in this run shows its own `graph` (which wins over its own `image_path`), its
own `image_path`, or the card.

**A step that had a graph** (2026-11-02) is looked back at with a static graph of the whole
stream file, `show_static_graph(review.graph, stream_csv_path(_run_dir, review.graph))`, read
once at the click: a snapshot, which a stream still being written does not update. No file
(the stream was never registered, or the run had no run folder): no picture area, as for a
step without a picture. After the run `CenterContent` still holds the run folder, until the
next `RunStarted` or a recipe load or unload — both end a look-back anyway. Closing the
look-back during a run brings the live graph back. A `StepFinished` with no
start (SKIP) is remembered with no picture and a zero duration.

**No Back button** (changed 2026-10-13; there was a *Back to live* / *Back* button on a
caption bar). A look-back ends by itself, or with a click anywhere outside the step table:
`gui.OutsideClickWatcher` is an application-wide event filter, installed by `watch()` only
while a step is being looked at and removed as soon as it is not — so the rest of the time
no event pays for it. It looks at the widget under the press (`QApplication.widgetAt()`,
not the receiver: an ignored press travels on to the table's parents, which are outside
it). The step table and its YAML panel — a window of its own — count as inside.

| When | What happens |
|---|---|
| Before the first run since the recipe was loaded | nothing |
| A question is open | nothing new: the question needs the area |
| The clicked step is the innermost one running | the live view (any look-back ends) |
| Any other step, during a run | that step in the step card, its picture if it had one |
| Any step, after a run | the same — the step card comes back for it |
| A click outside the step table | the look-back ends: the live view, or after a run the end-of-run picture with no step card |
| The next `StepStarted` | the look-back ends, the live view comes back |
| A question arrives (`_question_shown()`) | the look-back ends |
| `RunStarted`, `RunFinished`, a recipe loaded or unloaded | the look-back ends |

`StepFinished` and the sequence events leave a look-back in place. Engineering mode clicks
select rows (§17) and look back at nothing.

### A group's steps (2026-10-14)

Looking back at a group row (a `Sequence` step, clicked on its description or Result) shows
its own results as for any step, and under them every step inside it, **at any depth, in
run order**. Which steps those are comes from the rows: `RunDisplay.set_recipe()` stores,
for each group, the rows after it in its `SequenceSummary` that sit deeper
(`_deeper_rows()`) — the same rule the step table folds by. Their ids are the ones the run's
events carry, because the parser builds each call's copy at load time. `review()` adds a
`StepReview` of each (`_review_one()`, the same states) as `StepReview.steps`.

`RunHeader` draws them under the results:

- `steps_heading_label` — `steps_heading_text()`: `Steps: 4 PASS · 1 SKIP`, the finished
  steps counted by `steps_counts_text()` in `COUNT_ORDER`, group rows left out (as the
  time line counts); `Steps` alone while none has finished.
- `steps_label` — `steps_html()`, a rich-text table: one row per step with its state chip
  (the verdict, `Not run yet` or `Running...`, on the same chips as the card's), its name
  indented one `_STEP_INDENT` per level below the group (a group marked `_GROUP_MARK` ▸),
  and `elapsed_text()` of its duration; a FAIL or ERROR with a reason has it on a row of its
  own under the name, in `palette.danger`. Names and reasons are HTML-escaped. Selectable.
- `steps_area` — a frameless `QScrollArea` around the label. The label word-wraps and the
  area never scrolls sideways (a long reason would push the durations out of sight);
  `_fit_steps()` makes it as tall as the list at its width, up to `STEPS_MAX_HEIGHT`
  (240 px), past which it scrolls. `resizeEvent()` refits it. The clock redraws the card
  every `TICK_MS`; the list is only set again when its text changed.

The colours are in the text, so `set_dark()` redraws the list of a look-back in progress.
The list is a snapshot taken at the click, like the rest of the card: a step under a
running group that finishes later does not change it.

## 20. The XY graph widget: `StreamGraph` (2026-11-02)

`stream_graph.py` holds `StreamGraph(QWidget)`, the widget that plots one stream CSV (the
files `pypts.stream_handler` writes) with the copied `pyrade_xy_graph` plot
(`ScopePlotWidget`, `DataStore`). `InteractionPanel.stream_graph` places it in the right
column's picture area (§18, §19).

- `show_live(name, csv_path)` shows stream `name` and starts a `QTimer` (`POLL_INTERVAL_MS`,
  50 ms). Each tick polls the shown stream's `StreamReader` once and appends its new rows to
  the stream's `DataStore` as **one** record (one repaint per tick), then calls
  `plot.autoscale()` (the copied plot disables pyqtgraph's auto-range). While the file does not
  exist `is_waiting()` is True and the widget shows `Waiting for stream <name>`.
- `show_static(name, csv_path)` draws the whole file once through `read_whole_stream()`, no
  polling; it returns False (and changes nothing) when the file is missing.
- `stop()` stops the timer and shows nothing; the per-stream live reader and store are kept,
  so `show_live()` of a stream seen before neither re-reads the file nor loses its points. A
  static graph's store is released.
  `forget_run()` is `stop()` plus dropping every reader and store. A dropped store (the
  replaced static one, a live one replaced by another file, or all of them on `forget_run()`)
  is released by `_release()`: its reader closed, the store unparented so it is freed with its
  last reference - not `deleteLater()`, which PySide6 6.9 fails with `KeyError(0)` on a
  store holding data (the copied `DataStore` defines `__len__` and `__getitem__`).
- Each store is bounded: `DataStore(max_len=MAX_POINTS)` (100 000) keeps the newest points.
  The y column is named after the stream, the x column is `x` (`x_axis` for a stream called
  `x`). The left axis label is the stream name with the header's unit.
- `set_dark(dark)` colours the plot from `get_palette(dark)` on this widget only (background,
  axis pens and text, label, crosshair, and the value readout, whose stylesheet the copied
  widget fixes to a light background with no text colour). No global `pg.setConfigOption`.

PySide6 must be 6.9.2 or later: 6.9.1 loses `setParentItem` for items whose `itemChange` returns
`super()`'s value, so pyqtgraph curves never join their ViewBox. `pyproject.toml` pins 6.9.2.

---

*Update this file the way the roadmap is updated: in the same change that
changes the module.*

## 21. One window per user (2026-12-01)

A second `python -m pypts` / `pypts` in GUI mode does not open a second window: it brings
the running one forward — un-minimised (keeping maximised or not), shown if hidden, raised —
and exits 0 having started nothing (no Logger, no CORE, no run log). `single_instance.py`:

| Piece | What it does |
|---|---|
| `server_name()` | `pypts-gui-<user>`, the user name reduced to letters, digits, `-`, `_` |
| `InstanceServer` | The GUI's half, built in `gui_main()` after `gui.show()`: a `QLocalServer` (named pipe on Windows, socket file on Linux; `UserAccessOption`) on that name. `listen()` removes a stale socket first (a killed GUI on Linux) and logs at DEBUG; a name it cannot take is logged, not fatal. `_on_new_connection()` reads the request then and there (`waitForReadyRead`, at most `CONNECT_TIMEOUT_MS` = 500 ms), drops the connection, and emits `show_requested` for `SHOW_REQUEST` (`b"show"`). `gui_main()` closes it after the event loop |
| `show_running_instance(name=None)` | The second start's half, called by the launcher's `main()` in GUI mode after the PySide6 check and before `start_engine()`. Connects (500 ms); nobody answering → False, start normally. Otherwise `AllowSetForegroundWindow(ASFW_ANY)` on Windows — the newly started process holds the foreground and passes it on, or the old window would only flash in the taskbar — sends `SHOW_REQUEST`, returns True. Logs nothing: there is no Logger yet; the launcher prints one line |
| `GUI.bring_to_front()` | `show_requested` lands here: INFO `PyPTS is already running: its window was brought to the front.`, then clears `WindowMinimized`, `show()`, `raise_()`, `activateWindow()` |

A name, not a PID file: a PID file cannot bring another process's window forward by itself,
and a stale one can name an unrelated process that reused the number. Only the launcher
checks — `pypts.api.open_gui()` and headless/CLI modes do not — but every GUI process
listens, so the window found is whichever GUI is up. File → Restart is unaffected: the old
GUI has exited (and stopped listening) before `restart_pypts()` starts the new one.
Tests: `tests/unit_tests/test_single_instance.py` (the second start in a subprocess — in one
thread its blocking calls would starve the server) and `test_a_second_start_brings_a_minimised_window_back`.
