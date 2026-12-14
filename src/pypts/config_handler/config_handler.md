# Config Handler — module context

One place that answers *"how is this installation set up"*. Everything the framework needs
to know before it can do anything — where the log goes, where reports go, at what level to
log — lives in one INI file, `config.ini`; the instruments on the bench live in `bench.ini`
beside it. This package is the only code that touches either.

This document is the whole context of `src/pypts/config_handler/`. Read it instead of
re-reading the five modules.

---

## The files

| File | Owns |
|---|---|
| `file_locations.py` | *Where* the files are. `platformdirs`, and the seam tests monkeypatch: `config_dir()`, `config_file_path()`, `bench_file_path()` (`bench.ini` beside `config.ini`), `default_data_dir()` (read once, at creation, for `[paths]`), and the state paths `state_dir()`, `recent_recipes_path()`, `editor_recent_recipes_path()` (the recent-recipes lists of pypts and the Recipe Editor v2). |
| `configuration_schema.py` | *What* the file contains: section → key → type, default, allowed values; `CONFIG_VERSION`. |
| `config_template.ini` | The shipped defaults **and** the comments the user reads. |
| `template_writer.py` | Writing the file without throwing the comments away: `render()` a new file from the template, `replace_value()` one value in an existing file. |
| `config_handler.py` | `ConfigHandler`, **stateless**: one read of the file per instance — load, create, validate, get/set, dump. |
| `bench_config.py` | Reads — or creates from the template — `bench.ini`, the bench's device file: `BenchConfig`, `BenchOutcome`, `bench_config()` (reads the file on every call, keeps nothing, never raises). |
| `bench_template.ini` | What a new `bench.ini` starts with: its comments, one demo device — `[meteo_Meyrin]`, the Open-Meteo weather station (`pyhal.drivers.weather.OpenMeteoDriver`), needing internet only when opened — and a commented `[ssh1]` example. `bench_config()` reads the written file back, so a created bench has that device at once. |

`__init__.py` re-exports `ConfigHandler`, `BootstrapOutcome`, the five exception
types, and the bench file's `BenchConfig`, `BenchOutcome` and `bench_config()`. Three
submodules are imported directly elsewhere and are public in practice: `file_locations`
(GUI, Recipe Creator logging, Recipe Editor v2, `utilities/recent_recipes.py`, tests),
`configuration_schema` (`SCHEMA`, `READ_ONLY_SECTIONS`, `TRUE_VALUES`, `Field` — CORE, the GUI,
its Settings dialog, `gui_theme.py`, the editor's settings) and `bench_config` (`core/hal_link.py`).
A change to their names is a change to those callers.

---

## The three rules

**Stateless: nothing is kept.** Every `ConfigHandler()` reads and validates `config.ini`
afresh, is used, and is thrown away — no singleton, no lock, no role (decided 2026-11-24, for
simplicity). The file is the only shared thing: any module, in any process, reaches the
configuration by reading it, with nothing passed through `Process(args=...)`. **Reading is
pure**: it parses, it never writes. A value saved a moment ago is seen by the next read;
whoever reads a value once at its own start (the log level, the GUI window, `hal.show_window`)
keeps it until the next start. `bench_config()` is stateless the same way.

**One writer, by rule — not by check.** The launcher calls `ConfigHandler.bootstrap()` before
anything else exists: it creates the file if the machine has none, and validates it. An
existing file is **never modified** by a read — there is no migration and no repair; keeping
the file correct is the user's job. A file that is broken or version-mismatched is
**discarded**: the template defaults are used in memory, `bootstrap_outcome`/`bootstrap_problem`
carry the verdict, and the launcher shows the operator a notice (popup in GUI mode, console
banner otherwise). The run does not stop, and every later read discards the file the same way
until it is corrected. At runtime **only CORE writes**: it carries out `SetConfigParameter`
and `RestoreDefaultConfig` — the operator's changes and Restore default settings from the
GUI's Edit → Settings (see *Writing* below). No frontend writes or deletes the file itself.
**The one exception is the Recipe Editor v2**, which runs without CORE: its `main()` calls
`bootstrap()` too, and it saves its own `[recipe_editor]` settings
(`recipe_editor/editor_settings.py`). Both change one line in place, re-reading the file
first, so pypts and the editor each change only their own lines. Nothing in the code stops
another process from calling `set_parameter()`: the rule is kept by the frontends having only
the messages. There is no file lock — two near-simultaneous writes by two writers could lose
one; accepted for simplicity. A write is atomic, so a reader never sees half a file.

**It has to work before logging does.** `bootstrap()` runs before the Logger process exists
— it is what decides where the log file goes — so it cannot log. It buffers its messages in
`_bootstrap_log` and the launcher calls `replay_bootstrap_log()` once `init_logging()` has
run. `_note()` checks for root handlers, so once logging is up nothing is buffered any more.
**Only `bootstrap()` narrates** (where it looked, what it found, every value in force, unknown
sections at WARNING, a discard at ERROR); an ordinary read logs one DEBUG line —
*Configuration read from …* or *… discarded, the defaults are in force. …* — because reads
happen on every use and the full story on each would bury the log.

---

## Lifecycle

```
launcher/startup.py start_engine()  # also reached by api/embedding.py (Pts, open_gui())
  ConfigHandler.bootstrap()          # may create; never modifies an existing file
      ├─ file missing → _build_from_defaults() → _write()          # outcome CREATED
      └─ file present → _load_or_discard()
            ├─ reads, version matches, validates → outcome LOADED
            └─ anything wrong → defaults in memory, no write → outcome DISCARDED
  show_config_popup(...)            # launcher: popup (GUI) / banner (CLI) for CREATED/DISCARDED
  get_parameter("paths.reports_dir") # decides where the session log goes
  init_logging(...)
  config.replay_bootstrap_log()      # the buffered narration finally reaches the run log
  show_bench_notice(mode)            # calls bench_config() and shows the popup/banner when
                                     # bench.ini was DISCARDED; CREATED/LOADED show nothing

any other process / module, whenever it needs a value
  ConfigHandler().get_parameter(...) # a fresh read; raises ConfigFileMissing if bootstrap never ran
```

A broken file cannot stop the run — it is discarded (see below), so `bootstrap()` raising is
no longer a user-facing case. If it raises anyway, the installation itself is broken (an
unreadable shipped template, say), and the launcher lets the traceback propagate: that is a
bug to report, not a file to fix. The former `CONFIG_EXIT_CODE` went with it.

---

## The file

Location is **computed, never configured** — no `--config` flag, no environment variable.
That is exactly what lets a child process find the same file with nothing passed to it.

```
Windows   config  %LOCALAPPDATA%\pypts\config.ini
          data    %LOCALAPPDATA%\pypts\reports
          state   %LOCALAPPDATA%\pypts\recent_recipes.json, recent_recipes_editor.json
Linux     config  ~/.config/pypts/config.ini
          data    ~/.local/share/pypts/reports
          state   ~/.local/state/pypts/recent_recipes.json, recent_recipes_editor.json
```

*State* is what pypts keeps for its own convenience (the recent-recipes lists), not
configuration; `file_locations.py` only names where it lives.

`bench.ini` — the bench's device file (`bench_config.py`) — lives beside `config.ini` in the
same config directory.

Sections currently in the schema:

| Section | Keys |
|---|---|
| `meta` | `config_version` (`MAJOR.MINOR.PATCH` string, managed by pypts) |
| `operating_system` | `name`, `version`, `architecture`, `kernel` — **derived**, recorded once at creation, never recomputed |
| `paths` | `base_dir`, `reports_dir` — **derived** paths. `reports_dir` holds the session log and one folder per run (report + that run's log) |
| `logging` | `level` — one of `TRACE/DEBUG/INFO/WARNING/ERROR/CRITICAL`; ships `TRACE` |
| `report` | `type` (`html`/`csv`), `theme` |
| `gui` | `theme` (`light` — shipped / `dark` / `system` follows the OS), `window_mode` (`windowed` — shipped / `fullscreen`), `window_width`, `window_height` — the GUI window opens with them; the Recipe Creator reads `theme` too. `log_show_debug` (bool, shipped `false`), `log_show_info`, `log_show_warning`, `log_show_error` (bool, shipped `true`) — which levels the LOG OUTPUT panel shows; its buttons save them on every click (`hmi/gui/gui.md` §8a) |
| `hal` | `show_window` (bool, shipped `true`) — whether a HAL that PyPTS starts opens its monitor window; a HAL already running is used as it is. Read when CORE is built; Settings → Hardware |
| `recipe_editor` | The same four keys for the Recipe Editor v2's window (shipped: `light`, `windowed`, 1600 × 1000). Set in the editor's own Edit → Settings; pypts' Settings leaves them out (`OWN_TOOL_SECTIONS`) |

`[watchdog] enabled` was removed in September 2026: a module that stops responding always
ends the run. An older `config.ini` that still has the section is used as usual; the section
is reported once at WARNING as not part of the schema until it is removed by hand or the file
is recreated. The config version did not change - removing a key adds nothing mandatory.

That is the whole schema — a flat list of named sections, nothing generated or matched by
pattern. `READ_ONLY_SECTIONS` (`meta`, `operating_system`) names the two that are not
settings: the Settings dialog does not offer them and CORE refuses a
`SetConfigParameter` for either. One idea explains the rest of the shape of the file:

- **Derived values** ship *blank* in the template and are filled at creation from
  `platformdirs` / `platform`. This is how the template avoids `/tmp/pypts` (wrong on
  Windows) without hardcoding a Windows path (wrong on Linux). Once written they are
  ordinary values the user may edit, and nothing recomputes them.

**Devices are not in this file.** The bench's devices are declared in `bench.ini` — one
bare-named section per device, read by `bench_config.py` (`src/pyhal/src/pyhal/pyhal.md` → *Configuration*).
A leftover `[hardware.<logical name>]` section in `config.ini` is an unknown section like
any other: kept verbatim, returned as text, reported once at WARNING, consumed by nothing —
the nudge to move the device to `bench.ini`.

---

## Reading

```python
config = ConfigHandler()
config.get_parameter("paths.reports_dir")            # -> Path
config.get_parameter("gui.window_width")             # -> int
config.get_parameter("paths.nothing", default=None)  # -> None instead of raising
```

Keys are dotted; **everything before the *last* dot is the section name**, so a dotted
section name costs nothing. Values come back as `Path` / `int` / `float` / `bool` / `str`
per the schema; anything in a section the schema does not know is returned as text and
warned about once. A missing key raises `ConfigKeyError` naming what the section actually
holds — unless a `default` was passed (`_UNSET` sentinel distinguishes "no default" from
"the default is `None`").

Also available: `get_whole_config()` (a `MappingProxyType`, read-only so nobody mistakes
changing it for changing the file), `dump()` (full text
for a log or console, naming the file it came from), and the `config_path` / `config_version`
properties.

---

## Writing

`ConfigHandler().set_parameter(key, value)` re-reads the file, changes one line and writes it.
A value is parsed against the schema *before* it reaches the file, so a bad value is refused
here rather than at the next read, when the file is all there is. A key in a section the schema
does not know has no type to check, so its text is written as given. `ConfigHandler.restore_default()`
is a class method: it needs no read of the old file, so it rewrites a broken or missing one
too. Who may call them is a rule, not a check (see *The three rules*).

**At runtime the writer is CORE.** The chain is:

```
GUI  Edit > Settings  ->  SettingsDialog  (changed keys only, as text)
       -> HmiClient.set_config_parameter()  ->  SetConfigParameter(key, value)
CORE   Core.set_config_parameter()
         READ_ONLY_SECTIONS?  -> refuse
         ConfigHandler().set_parameter()  -> ConfigError?  -> refuse, with str(error)
       -> ConfigParameterResult(key, value, accepted, reason)
GUI    show_config_parameter_result()  ->  the open dialog, or the status line

GUI  Settings > Advanced > Restore default settings  (confirmed)
       -> HmiClient.restore_default_config()  ->  RestoreDefaultConfig
CORE   Core.restore_default_config()
         ConfigHandler.restore_default()  -> ConfigError / OSError?  -> refuse, with str(error)
       -> DefaultConfigRestored(accepted, reason)
GUI    show_default_config_restored()  ->  accepted: restart;  refused: the status line
```

A change is **written at once and seen by the next read.** What that means for each setting
depends on when its reader reads: `paths.reports_dir` is read at each run start by the
Sequencer, so it applies from the next run (the session log stays where the launcher put it);
the log level, the GUI window and theme, the log filter buttons and `hal.show_window` are read
once at start, so they apply from the next start. Nothing is propagated to a running module;
the dialog says *"Most changes take effect the next time pypts starts; the reports folder,
from the next run."* The GUI previews a picked theme and a picked window mode or size in its
own window — the window only after a 15-second "keep it?" countdown — and puts the old ones
back if the new ones are not saved. Reopening the dialog reads the file again, so it shows
what CORE saved.

Writing goes through `template_writer.py`, never `configparser.write()`, because the parsed
structure has no comments in it and one write would turn a documented file into a bare list
of `key = value`. There are two ways to write, and **the template is used for only one**:

- **A new file** (`_write()`: creation at bootstrap, and `restore_default()`, which starts
  over on purpose) is `render()`ed from the template — its comments, blank lines and ordering,
  with the values filled in.
- **A changed value** (`set_parameter()`) edits the **existing file in place**:
  `replace_value()` finds the key's line inside its own section (key matched regardless of
  case, as configparser reads it) and replaces the text after `=`. Every other line stays as
  it is — comments, order, and keys or sections the user added by hand. It never adds a line:
  the Settings dialog only changes keys that exist. A key whose line is not in the file is
  refused with `ConfigKeyError` and nothing is written.

The file is the user's from the moment it exists, so it is never rebuilt from the template
again. (It used to be, on every save, and a hand-added key in a known section was appended
under a *second* `[gui]` header — which configparser refuses, so the next start discarded the
whole file.) Both writes are line based, so changing one value changes one line.

`template_writer.write()` writes to `config.ini.tmp` in the same directory and `replace()`s it
into place, so an interrupted write cannot leave a half-written config behind.

---

## Structure version — no migration, no repair, discard instead

`CONFIG_VERSION` (in `configuration_schema.py`) is a `MAJOR.MINOR.PATCH` string, currently
**`5.0.0`** — raised from `4.0.0` in November 2026 for the mandatory `[hal] show_window`
key (from `3.0.0` to `4.0.0` the same month for the mandatory `[gui] log_show_debug` key, from `2.0.0` to `3.0.0` earlier that month for the other `[gui] log_show_*` keys, and from
`1.0.0` to `2.0.0` in October 2026 for the mandatory `[recipe_editor]` section), so an older
file is discarded until it is deleted and recreated, or the keys are added by hand with
`config_version` set to `5.0.0`. Only the **major** number
decides whether a file is trusted: `5.4.7` loads under a `5.0.0` pypts, `6.0.0` does not, and
neither does text that is not three dot-separated numbers.

**The version is not changed for every schema edit.** It changes only when a change adds
something new that is mandatory — something an existing file cannot work without. It was
reset to `1.0.0` in September 2026; the bare integers `2`–`4` before that (`[watchdog]`, the
`[gui] theme` values, `[gui] window_mode`) were refactor-branch history, and a file still
saying `config_version = 4` is not a `MAJOR.MINOR.PATCH` version, so it is discarded.

There used to be a migration/repair pass in `bootstrap()` (renamed keys moved via a
`DEPRECATED` map, new keys added, `config.ini.v<n>.bak` backups, newer files refused). It was
removed in August 2026: **pypts never modifies an existing file.** Keeping it correct is the
user's job — edit it by hand, or delete it to have it recreated from the template.

`_load_or_discard()` decides what an existing file is worth, and the decision is whole-file:

- Reads as INI, same major version as the code, every value validates → **LOADED**: the file
  is in force. A version match alone is a DEBUG note.
- Anything wrong — cannot be opened at all, not INI, a different major version (older *or*
  newer) or an unreadable one, a missing key or section, a value of the wrong type → **DISCARDED**: the template
  defaults are built in memory (`_build_from_defaults()`), **nothing is written**, the reason
  lands in `bootstrap_problem` and as an ERROR in the log, and the launcher shows the operator
  a notice. The run continues on the defaults.

A file that exists but cannot be opened (ACL on a shared bench, a lock held by another tool)
is its own discard reason — *"exists but cannot be opened"* — distinct from a malformed file
and from a version mismatch. `_read_raw()` opens the file explicitly rather than handing the
path to `ConfigParser.read()`, which swallows the `OSError` per-file and returns an empty
parser; that empty result used to read as `config_version = 0` and the operator was told to
fix a version key that was fine.

The same rule runs on every read, in every process, so a discarded file stays discarded
everywhere until it is corrected — the defaults are recomputed identically on the same
machine. Deliberate consequence: a file whose only fault is a stale version number loses
*all* its settings; the version must match for the file to be trusted at all. A file broken
by hand *during* a run is discarded from the next read on, so a later read in that run gets
the defaults (with a DEBUG line saying so).

While discarded, `set_parameter()` refuses with `ConfigWriteError` — writing one value would
replace the user's file with the defaults. `restore_default()` stays allowed (rewriting the
file deliberately is its job), and the next read loads the rewritten file.

An existing file is therefore byte-identical after any number of starts; the only writes ever
made are creation from the template, `set_parameter()` (one line, in place) and
`restore_default()`.

---

## Validation

`_validate()` converts every value and refuses the file if one does not fit. It raises
`ConfigSchemaError` naming the key and saying what *is* allowed, because the message is read
by whoever has to fix the file. An unknown section or key is not fatal — it is kept as text
and warned about once, since a typo that silently does nothing is worse than one that is
mentioned. A *missing* key in a known section fails validation — which at startup means the
whole file is discarded for the run (see the structure-version section above), with the
advice to add it by hand or delete the file so it is recreated from the template.

Two file-format details worth knowing:

- Reading uses `interpolation=None` — a Windows path or a password may legitimately contain
  `%`, and configparser's default would read it as a reference and raise.
- Reading uses `utf-8-sig`, writing uses plain `utf-8`. The file is meant to be hand-edited
  and Notepad writes a BOM by default; without this, saving it in the most obvious editor on
  Windows makes the first section header unreadable and pypts will not start.

---

## Who uses it

| Caller | Uses |
|---|---|
| `launcher/startup.py` | in `start_engine()`: `bootstrap()`, `bootstrap_outcome`/`bootstrap_problem` → `show_config_popup()` (popup/banner), `paths.reports_dir` (the session log), `logging.level` (overridden by `--log-level`), the `operating_system.*` line in the run log, `replay_bootstrap_log()`; `bench_config()` in `show_bench_notice()` — the discarded-bench notice |
| `api/embedding.py` | nothing directly: `Pts` and `open_gui()` call `startup.start_engine()`, so the API bootstraps the configuration as the launcher does |
| `report/report.py` | `ConfigHandler().get_parameter("paths.reports_dir")` unless a tmp path is injected |
| `sequencer/sequencer.py` | `paths.reports_dir` (via `reports_dir_from_config()`), once per run, for the run folder |
| `helper_applications/recipe_creator/rc_logging.py` | `paths.reports_dir` for the helper tools' log files, falling back to the default reports dir when there is no configuration to read |
| `core/hal_link.py` | `bench_config()` in `HalLink.start()`: the bench's `path` is what the HAL connect is given; a DISCARDED `outcome` means no connect, and its `problem` is what `get_device()` raises |
| `core/core.py` | `hal.show_window` in `Core.__init__` (`hal_show_window_from_config()`, `True` with no configuration to read), handed to the `HalLink`; carries out `SetConfigParameter` through `set_parameter()` and answers `ConfigParameterResult`, refusing a key in `READ_ONLY_SECTIONS`; carries out `RestoreDefaultConfig` through `ConfigHandler.restore_default()` and answers `DefaultConfigRestored` |
| `hmi/gui/gui.py` | `gui.theme` / `gui.window_mode` / `gui.window_width` / `gui.window_height` and the four `gui.log_show_*` when the window opens (template defaults if there is no config); `SetConfigParameter` for a `gui.log_show_*` on every log filter click; `RestoreDefaultConfig` for Restore default settings; `get_whole_config()` + `bootstrap_outcome` to fill the Settings dialog, read as it opens; `paths.reports_dir` for the report button; `file_locations.config_file_path()` for the open-config action; `SCHEMA` for the defaults with no config, `TRUE_VALUES` to read a filter answer |
| `hmi/gui/settings_dialog.py` | `SCHEMA`, `Field`, `TRUE_VALUES`, `READ_ONLY_SECTIONS` — what each key is and which are offered |
| `hmi/gui/gui_theme.py` | `configured_theme()` — `gui.theme`, or the template's `light` (`SCHEMA`) with no config; used by the Recipe Creator |
| `utilities/recent_recipes.py` | `file_locations.recent_recipes_path()` — pypts' recent-recipes list |
| `helper_applications/recipe_editor/editor_settings.py` | `bootstrap()` in the editor's `main()` (`open_config()`); the `recipe_editor.*` keys when the window opens; `get_whole_config()` + `bootstrap_problem` for its Settings dialog; `set_parameter()` for a saved setting (`save_setting()`); `SCHEMA` for the defaults with no config |
| `helper_applications/recipe_editor/editor_window.py` | `file_locations.editor_recent_recipes_path()` — the editor's own recent-recipes list |

`local_storage.get_log_file_path()` no longer decides a location; it is given one.

---

## Adding or changing a key

1. Add the `Field` to `SCHEMA` in `configuration_schema.py`. `quiet=True` makes
   `set_parameter()` log the key's `Setting '…' changed to '…'.` line at DEBUG instead of
   INFO — for a preference a frontend saves on every click (the `gui.log_show_*` keys).
2. Add the same key, with its default and a comment, to `config_template.ini`. Derived keys
   ship **blank**.
3. **Only if the change adds something new that is mandatory**, change `CONFIG_VERSION` in
   `configuration_schema.py` **and** the literal `config_version` in the template — the two
   are checked against each other. Otherwise leave the version alone; ask when unsure.
4. There is no migration: after a major change an existing file reports a version mismatch at
   ERROR until its owner updates it by hand or deletes it to have it recreated.

Note that every schema key is currently required: a key the file lacks fails validation and
discards the file, whatever the version says.

`tests/unit_tests/test_config_handler.py::test_schema_and_template_agree` fails if a key
exists in one and not the other; `test_every_template_default_is_valid_for_its_type` fails if
a shipped default cannot be parsed as its declared type; and
`test_the_template_declares_the_current_structure_version` catches a forgotten bump. Together
these are the "config structure verification tool integrated into the pytest pipeline" the
specification asks for, and the `dev_test` CI job already runs them.

---

## Testing

`file_locations.config_file_path()` is *the* seam: a test monkeypatches it at `tmp_path` and
the whole handler follows, with no environment variable and no constructor argument. That is
also why `config_handler.py` calls `file_locations.config_file_path()` rather than importing
the name — a `from … import` would bind the original function and make the monkeypatch
invisible.

There is nothing to reset between tests: nothing is kept, so each test's first read is a read
of its own `tmp_path` file.

`tests/unit_tests/test_config_handler.py` covers creation, reading, that every call reads
afresh, the one-DEBUG-line read log, validation, unknown sections, the structure-version
mismatch, the bootstrap-log narration, comment preservation, and the schema/template
agreement. `tests/unit_tests/test_bench_config.py` covers `bench_config()`.

---

## Known gaps and sharp edges

Roadmap §1.3 is the authority; the TODOs live there, not in code comments. In short:

- **A value read once at start applies from the next start, by decision.** The next read
  sees a change, but nothing tells a running module that read a value earlier — live
  propagation would need every reader to be told and to act on it — not planned.
- **The single writer is a convention.** No role, no check, no file lock (2026-11-24, for
  simplicity): CORE writes at runtime, the launcher creates a missing file, the Recipe Editor
  v2 writes its own section. Two writers saving at nearly the same moment could lose one change.
- **`dump()` has no framework caller** — API surface only the tests exercise.
  `restore_default()` is called by CORE for `RestoreDefaultConfig`.
- **`config_version` is not the file's version while the file is DISCARDED.** The property
  reads the values in force, which are then the defaults, so it returns `CONFIG_VERSION` and
  not what the discarded file declares (for a version mismatch, `bootstrap_problem` names it).
- **Device sections (in `bench.ini`) are untyped.** A wrong key in a device section is found
  only when the driver reads it (at the first `get_device()`), not at start-up.
- **Nothing is masked.** `_note_active_configuration()`, `dump()`, `set_parameter()`'s INFO line
  ("Setting '...' changed to '...'."), CORE's refused-change DEBUG line, the message trace and
  the hardware layer's `connect` / `recover` trace all show values as written, a password
  included. `config.ini` and `bench.ini` are plain text.
- **`report.type` / `report.theme` are editable but not yet used** — Phase 4. The
  Settings dialog marks both "Not used yet."
- **Console echo of the log is off in every mode** (`stdout_logging_enabled = False` in
  `launcher/startup.py`, since 2026-11-03), not a configuration setting. The run log file is
  the only log destination of the application.
- **`logs_dir` was retired on 2026-10-09.** Logs now live in `reports_dir`. An existing
  config.ini that still has a `logs_dir =` line loads normally; the line is an unknown key,
  kept as text and warned about once, until its owner deletes it. `CONFIG_VERSION` did not
  change - nothing new is mandatory.
