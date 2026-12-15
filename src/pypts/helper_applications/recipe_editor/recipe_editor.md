<!--
SPDX-FileCopyrightText: 2026 CERN <home.cern>

SPDX-License-Identifier: CC-BY-SA-4.0
-->

# recipe_editor module — Recipe Editor v2

A second recipe editor, **laid out like the pypts operator window**, so an author sees the
recipe the way an operator will once it is loaded. It sits beside the Recipe Creator
(`helper_applications/recipe_creator/`), which is unchanged, so the two can be compared;
pypts' Edit menu starts either one.

Started by `python -m pypts.helper_applications.recipe_editor [recipe.yml]`,
`run_recipe_editor.py`, or pypts' **Edit → Recipe Editor v2** (on the loaded recipe).

## Files

| File | Owns |
|---|---|
| `editor_window.py` | `RecipeEditorWindow` and `main()`: layout, toolbar, menus, the wiring below; `editor_stylesheet()` |
| `schema_form.py` | `SchemaForm`: the right-hand form, generated from `recipe_schema`; `field_kind()` |
| `row_drag.py` | `RowDragger`: drag a table row onto another to move its step |
| `editor_settings.py` | `[recipe_editor]` settings and the recent recipes: `EDITOR_SETTINGS`, `open_config()`, `window_settings()`, `setting_values()`, `save_setting()`, `merged_recents()` |
| `row_map.py` | `StepRef` and the row ↔ authored-step mapping; no Qt |
| `problems_panel.py` | `ProblemsPanel`: PROBLEMS, styled as pypts' LOG OUTPUT, with its OK / ! / ERROR badge |
| `__main__.py`, `__init__.py` | `python -m` entry; package |

Reused, not copied:

- from pypts' GUI (`hmi/gui/`): `StepTableContent`, `get_stylesheet`, `palette`,
  `gui_theme` (the OS theme sync), `settings_dialog.SettingsDialog`, `top_bar.svg_icon`;
- from the utilities: `RecentRecipes`;
- from the Recipe Creator: `RecipeModel`, `YamlEditor`, `InvalidOverlay`,
  `creator_stylesheet`, `verify_and_parse`, `rc_logging`, and `rc_io.save_recipe_text` —
  Save As adopts the chosen path only after the write succeeds (`recipe_creator.md`,
  Shared with the Recipe Editor v2).

## The window

```
 [open][save] [undo][redo] [+ v][delete][up][down][duplicate]  Sequence: [Main v]
 Editing <recipe name> / <file>
 STEP TABLE (pypts')  | RECIPE YAML         | EDIT (the form)
 PROBLEMS             |                     |
 Status: 1 warning                                              pypts x.y
```

Undo is Ctrl+Z; Redo is Ctrl+Y **and** Ctrl+Shift+Z (set explicitly - an action built from
`QKeySequence.StandardKey.Redo` gets only its first binding). With the focus in the YAML
editor or a text field, that widget's own undo and redo of the typing come first.

Three columns in a splitter (4 : 3 : 3); the left one is the step table, with
"+ Add step" under it, over PROBLEMS (3 : 1). The table's Result column is hidden (`set_result_column_visible(False)`): before a
run every result is "Pending", nothing an author needs. The toolbar has pypts' objectName (`PtsToolBar`) and 16 px icon-only buttons; the
icons are SVG, drawn in the palette's `toolbutton` colour (light) or `accent_text` (dark), with a
disabled variant in `icon_disabled`. *Add Step*
is the one button with words beside its icon: a bare "+" was not found. The same step-type
menu is behind three buttons — the toolbar's, "+ Add step" under the table, "+ Add step after
this" under the form (`form_add_button`) — and Edit → Add Step.

**The PROBLEMS badge.** Beside the PROBLEMS title a badge says at a glance how the recipe
stands: a green **OK** (no issues), a yellow **!** (warnings only) or a red **ERROR** (an error,
or text that cannot be read); none while no recipe is open. `ProblemsPanel.show_issues()` sets
it from the issues, `show_message(text, state)` from the window; the colours are the step
table's PASS, SKIP and FAIL chips (`palette.verdicts`), chosen in `editor_stylesheet()` by the
badge's `state` property.

**The stylesheet is set on the application** (`QApplication.setStyleSheet`), as pypts does,
not on the window: a menu or a dialog is a window of its own and does not inherit a
window's stylesheet. `editor_stylesheet()` also gives menus more room at the left
(`QMenu::item` padding 18 px, the menu 6 px) than pypts' 14 px, which read as cramped. Status bar:
`Status: …` and the faint pypts version, as pypts shows them. Menus: File, Edit, View, and
About with GitLab and Wiki links.

## One source of truth: the text in `RecipeModel`

The YAML editor commits with `set_from_text()`; the form with `set_path()`; the toolbar, the
Edit menu and the table's right-click menu with `add_step` / `remove_step` / `move_step` /
`duplicate_step`; Edit → Add Sequence… (a name dialog, not on the toolbar) with
`add_sequence`. So there is one
undo history for all three, and ruamel keeps the file's comments through a form edit. On
`model.changed` the window rewrites the YAML text if it differs, refreshes the form, and
starts a 250 ms timer for `_refresh_view()`:

1. **Verify and parse, in one pass** — `verify_and_parse(text)`: the issues go to PROBLEMS,
   the gutter's error dots, the status bar and the form's field outlines; the `Recipe` is
   the framework's own load (`recipe_parser.parse_recipe`, run once, inside the
   verificator), so the text is not parsed a second time.
2. **Show it as pypts does** — the chosen sequence's `to_summary()` goes to
   `StepTableContent.show_sequence()`, the very call pypts makes on `RecipeLoaded`. The
   groups the author had unfolded stay unfolded (matched by name and the names of the
   groups above).
3. **Map the rows** — `step_sources_from_text(text, base_dir, label)` (the file's folder and
   path, or the working directory and `<editor>` for an unsaved recipe) gives each row's
   `StepSource.origin`; `row_map.refs_for_rows()` makes them `StepRef`s, `all_refs()` lists
   every authored step for the cursor direction.

If the text cannot be shown as a tree (`RecipeModel` invalid), or pypts would refuse to load
it (`verify_and_parse` returns no Recipe), the table keeps its last rows and is disabled;
PROBLEMS says why. With no
recipe at all (start-up), the table is grayed under "No recipe open: …" and Save is disabled;
New, Open and closing ask nothing then — there is nothing to lose (`_may_discard()`). With
unsaved changes they ask Save / Discard / Cancel; Save saves first and goes on only if that
worked. File → New starts from a recipe with one Wait step, so it loads from the first moment.

## Selection

- **A row click** (`StepTableContent.row_clicked`, the click panel switched off) selects the
  authored step the row comes from: a row generated from an indexed step (an `{indexed: [...]}` input) that step, a call row its
  Sequence step, a row inside a called sequence that sequence's step. The row is highlighted
  as pypts highlights a clicked row, the step's lines are tinted in the YAML
  (`YamlEditor.set_step_lines`) with the cursor put on its first line, and the form shows it.
- **The YAML cursor** (150 ms after it stops) selects the step around it (`ref_at_line`); a
  step of a sequence the table is not showing switches the Sequence chooser to it. Outside
  every step, nothing is selected and the form shows the header and the current sequence.
- **A PROBLEMS click** jumps to its line, which then selects its step.
- The table's right-click menu keeps pypts' entries and adds *Add step after*, *Delete*,
  *Move up/down*, *Duplicate*.

Structure edits act on `steps` only; a teardown step is selected and edited in the form, but
added, moved and deleted in the YAML. After an add, move or duplicate the step is selected again
once the table is rebuilt (`_select_after_refresh`).

The right column is the form only. Cards, Grid and Outline views were built and taken
out again (2026-10-13): with the table and the YAML beside it, they did not add a useful way
of editing.

## Settings and recent recipes (`editor_settings.py`)

The editor is set up like pypts, but apart from it: nothing done in the editor changes pypts.

- **Its own section.** Theme, window mode, width and height are `[recipe_editor]` in
  config.ini (`config_handler.md`). The window opens with them (`window_settings()`;
  the template's values with no config): `_use_theme()` — `system` follows the OS live — and
  `show_window()` / `_use_window()`, where `fullscreen` is maximised as in pypts. View → Full
  Screen (F11) is for the session only.
- **pypts' Settings dialog.** Edit → Settings, or View → Appearance, opens `SettingsDialog`
  with `profile=EDITOR_SETTINGS`: Appearance (theme cards, window mode and size, presets, the
  keep-it countdown) and Advanced → Clear recent recipes. There is no Toggle Dark Mode: the
  theme is picked, and previewed, there.
- **It writes config.ini itself.** There is no CORE. `main()` calls `open_config()`
  (`ConfigHandler.bootstrap()`: creates the file if there is none, never modifies one), so
  the editor is its process's writer. `_send_setting()` writes through `save_setting()`
  (`set_parameter()`, one line in place) and hands the dialog a `ConfigParameterResult` on the
  next event-loop turn — the dialog sends every change before it waits for the first answer.
  A discarded file saves nothing; the dialog says why. Unlike pypts' launcher, the editor shows
  no notice at start-up for a created or discarded file: `bootstrap()` only logs, and the
  Settings dialog names the problem when opened. `main()` starts logging first and calls
  `open_config()` after, so on a machine with no config.ini yet the editor's log goes to the
  default reports folder (`rc_logging`'s fallback) and the bootstrap lines are logged directly.
- **Recent recipes.** File → Open Recent shows the editor's own list and pypts', newest first,
  each file once (`merged_recents()`). Opening a file remembers it in the editor's list only
  (`RecentRecipes(file_locations.editor_recent_recipes_path())`), under the recipe's header
  `name`, or the file name when it has none; Clear list, and a file that
  is gone, change only that list. pypts' list is read, never written.

## Drag and drop

`RowDragger` watches the step table's viewport from the outside (an event filter), so pypts'
table is unchanged and Qt's own row moving — which would shuffle the table's items — stays
off. Dragging a row shows a line where it would land; a drop reports
`row_dropped(source_row, target_row, below)`. The window moves the source row's authored step
before or after the target row's (`RecipeModel.move_step`, one undo entry) and selects it
again. Both must be steps of the same sequence's `steps`: a step does not move into another
sequence, nor in or out of `teardown_steps` — the status bar says so.

## The form (`schema_form.py`)

Nothing in it names a step type. It walks the selected step's model
(`STEP_SCHEMAS[steptype_key(...)]`), or `HeaderSchema` and `SequenceSchema` with nothing
selected, and `field_kind()` picks each field's widget from its annotation:

| Field | Widget |
|---|---|
| `bool` | checkbox |
| `str`, `str \| None` | text field; emptied, an optional key is removed (`DELETE`) |
| `main_sequence` (header) | a sequence chooser — a dropdown of the recipe's sequence names; the blank entry removes the key |
| `Any`, `list \| None` (an equals output's `indexed`) | value field — the text read as YAML (`2` a number, `[A, B]` a list) |
| typed `None` (a refused key), a `Literal` tag, `SequenceSchema.steps` / `teardown_steps` | not shown |
| `inputs` | rows: name · kind (`value`, `global`, `local`, `indexed`) · the value, the `global_name`, the `local_name`, or the list of an `{indexed: [...]}` entry |
| `outputs` | rows: name · type (`output_types_for(steptype)` — a type the steptype refuses is left out, but one the recipe already names stays shown) · that type's own fields |
| `dict` (header `globals`) | name · initial value rows |
| `list` of names (`report_metadata`, a sequence's `parameters`) | one comma-separated field |
| anything else | a small YAML box — `test_recipe_editor_form.py` fails if a recipe model's field ever lands here |

The heading is `STEP_TYPE_NAMES[...]` and the `steptype` tag's description. Required fields
come first, marked `*`; `description`, `image_path`, `graph`, `id`, `skip`, `continue_on_error` sit under
**More**, open when one of them is set, and kept open across rebuilds once the author opens it. Every label has an ⓘ: its tooltip, and the field's, is
the schema description; the placeholder is the first example. A problem whose
`ValidationIssue.document` / `.path` falls under a field outlines it (`problem` property,
`editor_stylesheet()`) with the message beneath.

**Rebuild or refill.** The form is rebuilt only when its *shape* changes — another step, the
type, the inputs' and outputs' names and kinds (`_step_shape()`); otherwise every field is refilled from the model, and a field is only
rewritten when the model's text differs. The inputs and outputs rows (`_set_if_changed()`) and
the YAML box also skip a field that has the focus; a plain text field and the `globals` rows do
not (they commit on `editingFinished`). Replaced content is
deleted later (`takeWidget()` + `deleteLater()`): a field commits from inside its own signal,
the Creator's rule (`recipe_creator.md`, The window). **A widget is put into the form before it
is shown or hidden:** `setVisible(True)` on one with no parent yet makes it a window of its own —
the "More" box did that, flashing up on every row click.

## Logging

`main()` calls `rc_logging.start_logging(prefix="recipe_editor", program_name="Recipe Editor v2")`:
`recipe_editor_<YYYYmmdd_HHMMSS>.log` in `paths.reports_dir`, the same excepthook dialog and
`faulthandler` as the Creator (`recipe_creator.md`, Logging). Opened, saved, and failures to
open or save are logged.

## Tests

- `test_recipe_editor_form.py` — `field_kind()` for every field of every recipe model;
  descriptions as tooltips; values, checkboxes, outputs, inputs (the four kinds round-trip through `input_kind()`,
  `input_text()`, `input_entry()`; editing one input leaves an `{indexed: ...}` or `{type: local}`
  entry as it was), header; one undo entry per edit; a refill keeps the editor; a problem outlines its field.
- `test_recipe_editor_window.py` — `step_sources_from_text` equals the file version; every
  showcase row maps to an authored step; indexed and call rows; the cursor direction; the table
  equals `to_summary()`; click → selection, tint, form; grayed rows for unreadable and refused
  text; the empty start; New; folding kept across edits; add, move, duplicate, delete; the
  Sequence chooser; five edits that commit inside their own signal, each in a subprocess.
- `test_recipe_editor_window.py` (second round) — dropping above, below, on itself, into
  another sequence; the drop line's half-row rule; a drop through the event filter; the three
  Add step buttons; menus styled with room at the left.
- `test_recipe_editor_window.py` (third round) — the right column is the form only (no tabs,
  View holds Appearance and Full Screen); the PROBLEMS badge in each state, and its
  stylesheet rules.
- `test_recipe_editor_window.py` (save layer) — a failed Save As keeps the current file and
  shows the dialog; a successful one adopts the new path. The shared writer itself:
  `test_rc_io.py`.
- `test_recipe_editor_window.py` (fourth round) — the window takes its theme and size from
  `[recipe_editor]`, not `[gui]`; template defaults with no config; Settings in Edit; the
  dialog shows only the editor's keys; pypts' dialog leaves them out; a save changes only the
  `[recipe_editor]` lines and reaches the open dialog; an unwritable setting is refused; Open
  Recent merges both lists; opening, clearing and a missing file touch only the editor's list.
  Every test points config.ini and both lists at `tmp_path` (`isolated_files`).
- `test_hmi_gui.py` — the click panel switched off, the right-click extender, and both Edit
  menu entries starting their module on the loaded recipe.

## Known gaps

- A step's type cannot be changed in the form; that is done in the YAML.
- Teardown steps cannot be added, moved or deleted from the toolbar or by dragging.
- A drag is tested through its event filter (Qt delivers a drop only inside a real drag
  session); the gesture itself is tried by hand.
- A form field shows the value, not where a global comes from; global names are not checked
  against `globals` (the verificator does not either).
- Leftovers of the removed Cards view in `schema_form.py`: the `SchemaForm(fit_content=...)`
  parameter (a form sized to its card) and the no-op `set_refs()`. Nothing passes or calls them
  for a purpose any more; they are dead code to remove.
