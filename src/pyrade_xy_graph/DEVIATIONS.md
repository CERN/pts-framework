<!--
SPDX-FileCopyrightText: 2026 CERN <home.cern>

SPDX-License-Identifier: CC-BY-SA-4.0
-->

# pyrade_xy_graph: deviations from upstream

This package is a copy of CERN's `pyrade_xy_graph`, taken until it becomes a real dependency.

- Upstream: `https://gitlab.cern.ch/pyrade/hmi/gui/pyrade_xy_graph`
- Commit copied: `af9e4b0`
- Copied: `__init__.py`, `main.py`, `core/*.py`, `ui/*.py`. Not copied: `old_graph/`, `tests/`,
  `.DS_Store`, `*.pyc`, upstream `pyproject.toml`, the PNGs.

Everything is byte-identical to upstream except two edits in `ui/plot_widget.py`.

## 1. The TDMS exporter import is removed

Original line 11:

```python
from pyrade_xy_graph.ui import tdms_exporter  # noqa: F401  (registers TDMS in pyqtgraph's native right-click Export dialog)
```

Deleted, so importing the plot widget does not pull in `nptdms`.

## 2. The import-time pyqtgraph configuration is removed

Original lines 14-20:

```python
# White background, dark foreground/axes/text. useOpenGL is off: it made
# the system cursor invisible over the GL viewport on macOS, and the
# per-curve point budget already bounds render cost regardless of backend.
pg.setConfigOptions(antialias=False, useOpenGL=False)
pg.setConfigOption('background', 'w')
pg.setConfigOption('foreground', 'k')
```

Deleted, so importing the module does not change pyqtgraph's global configuration for the whole
application. Nothing replaces it globally.

## What PyPTS uses

Only `core.data_store.DataStore` and `ui.plot_widget.ScopePlotWidget`, imported by
`src/pypts/hmi/gui/stream_graph.py`. Their imports need nothing beyond numpy, PySide6 and
pyqtgraph, which `pyproject.toml` lists.

The rest of the copy imports packages PyPTS does not install: `core/binary_results.py` imports
`pandas` and `h5py` at module level, and `nptdms` is imported inside functions in
`core/binary_results.py`, `core/export_utils.py` and `ui/tdms_exporter.py`. Harmless today,
because nothing PyPTS imports reaches them; importing those modules fails on a plain install.

## Licence and checks

The copied files carry no licence header, and upstream has no licence file. `reuse.toml` covers
`src/pyrade_xy_graph/**/*.py` as `2025 CERN`, `LGPL-2.1-or-later` - a licence stated here, not
by upstream.

The copy is not held to this project's checks: ruff excludes `src/pyrade_xy_graph`, and mypy
analyses it only through the GUI's imports with its errors not reported
(`follow_imports = "silent"`), both in `pyproject.toml`.

## Open

- `pandas`, `h5py` and `nptdms` are not in `pyproject.toml`: add them (or an extra) before
  PyPTS uses more of this package than `DataStore` and `ScopePlotWidget`.
- The licence of the copy should be confirmed upstream (see below).

## Reported upstream

`requires-python >=3.9` is wrong (the code uses 3.10+ syntax), `pymeasure` is stale, and there is
no licence file.
