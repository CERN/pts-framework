<!--
SPDX-FileCopyrightText: 2025 CERN <home.cern>

SPDX-License-Identifier: CC-BY-SA-4.0
-->

# quality_tests

`test_code_quality.py` runs the two code checkers as ordinary pytest tests:

- **ruff** (`ruff check src tests`): style and common mistakes; rules in `[tool.ruff]`.
- **mypy**: type checks; the files it covers are listed in `[tool.mypy]`. Modules it only
  reaches through imports are checked too, except numpy (its stubs need Python 3.12; skipped)
  and the copied `pyrade_xy_graph` (its errors not reported) - the overrides in `pyproject.toml`.

Both settings live in `pyproject.toml`. A test fails when the tool reports a problem, with the
tool's output as the message, or when the tool is not installed (`pip install -e ".[test]"`).
CI has no separate lint or type-check job: its `pytest` run is the check.

`test_pyhal_independence.py` guards the package boundary: it parses every `src/pyhal/**/*.py` -
the package in `src/pyhal/src/pyhal/` and its launcher `src/pyhal/run_hal.py` - with `ast` and
fails on any import of `pypts`, and it checks that `src/pyhal/src/pyhal/__init__.py` exists.
