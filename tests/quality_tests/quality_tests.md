<!--
SPDX-FileCopyrightText: 2025 CERN <home.cern>

SPDX-License-Identifier: CC-BY-SA-4.0
-->

# quality_tests

`test_code_quality.py` runs the two code checkers as ordinary pytest tests:

- **ruff** (`ruff check src tests`): style and common mistakes; rules in `[tool.ruff]`. Not
  checked: the `exclude` list (`src/pyrade_xy_graph`, the copied plot package;
  `docs/source/conf.py`; `src/pypts/old_code`), and `src/pypts/helper_applications/recipe_creator/*`,
  whose per-file ignore is `ALL` (pre-refactor, ported in roadmap Phase 6).
- **mypy**: type checks. The roots it checks are the `files` in `[tool.mypy]`:
  `messages`, `core`, `sequencer`, `report`, `logger`, `utilities`, `hmi/hmi_client.py` and
  `api` under `src/pypts/`, and `src/pyhal/src/pyhal`. The rest of `pypts` (the GUI, `step`,
  `recipe`, `launcher`, `config_handler`, `stream_handler`, the helper applications) is checked
  only where these import it. Imported modules
  are checked with these overrides in `pyproject.toml`: numpy is
  skipped (its stubs use the `type` statement, which mypy refuses while checking as Python 3.11);
  the copied `pyrade_xy_graph` is analysed but its errors are not reported
  (`follow_imports = "silent"`); PySide6, yaml, pydantic / pydantic_core and paramiko are
  `ignore_missing_imports`.

Both settings live in `pyproject.toml`. A test fails when the tool reports a problem, with the
tool's output as the message, or when the tool is not installed (`pip install -e ".[test]"`).
The `test` extra pins both (`ruff==0.16.2`, `mypy==2.3.0`), so a new release cannot change the
result on its own; bump them on purpose. CI has no separate lint or type-check job: its
`pytest` run is the check.

`test_pyhal_independence.py` guards the package boundary: it parses every `src/pyhal/**/*.py` -
the package in `src/pyhal/src/pyhal/` and its launcher `src/pyhal/run_hal.py` - with `ast` and
fails on any import of `pypts`, and it checks that `src/pyhal/src/pyhal/__init__.py` exists.

## Open

- `src/pypts/old_code` in ruff's `exclude` no longer exists: a stale entry.
