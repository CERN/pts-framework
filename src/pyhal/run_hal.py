# SPDX-FileCopyrightText: 2026 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

r"""
Starts the HAL server with its monitor window on a bench file.

    python src/pyhal/run_hal.py [--bench FILE]

Without `--bench` it uses PyPTS's bench file, `bench.ini` beside PyPTS's `config.ini`
(`%LOCALAPPDATA%\pypts\bench.ini` / `~/.config/pypts/bench.ini`). That path is worked out here
with `platformdirs`, as `pypts.config_handler.file_locations.bench_file_path()` does, not asked
of `pypts` (a test keeps the two equal). It is not created when missing - the template is
PyPTS's; a first PyPTS start creates it. The file is read first (`pyhal.bench.read_bench`), so
a missing or unreadable one stops here with the reason; the HAL is on the default port.

- No HAL answers: it starts one, detached, with its window (`python -m pyhal --bench FILE
  --window`, through `pyhal.start_hal(show_window=True)`), and returns. The HAL owns the window
  and keeps running when the window is closed; `python -m pyhal --stop` (or the window's Stop
  HAL) stops it.
- A HAL answers already: it only opens the monitor on it (`python -m pyhal.monitor`), in this
  process; closing the window leaves that HAL running. The bench file is not compared with the
  one that HAL serves.

The monitor never starts a HAL (user decision 2026-11-24; `pyhal.md` -> *The monitor*).
A HAL without a window is `python -m pyhal --bench FILE`.

`src` beside this file is put on the path first, so this works from a checkout even where the
package has not been installed into the interpreter running it. Like the package, this
launcher never imports `pypts`.
"""

import argparse
import configparser
import pathlib
import sys

import platformdirs

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "src"))

from pyhal.__main__ import EXIT_BAD_BENCH, EXIT_OK  # noqa: E402 - needs the path set above
from pyhal.base_driver import DriverError  # noqa: E402 - needs the path set above
from pyhal.bench import read_bench  # noqa: E402 - needs the path set above
from pyhal.client import DEFAULT_PORT  # noqa: E402 - needs the path set above

#: The exit code for wrong arguments (argparse's usage-error code).
EXIT_USAGE = 2

#: The exit code when the HAL could not be started.
EXIT_START_FAILED = 1

#: The application whose bench file is the default: PyPTS's per-user config folder.
PYPTS_APP_NAME = "pypts"


def default_bench_path() -> pathlib.Path:
    """PyPTS's bench file, beside its config.ini - the bench used when no --bench is given."""
    config_dir = platformdirs.user_config_dir(PYPTS_APP_NAME, appauthor=False)
    return pathlib.Path(config_dir) / "bench.ini"


def checked_bench_path(bench: str) -> str | None:
    """
    The bench file's full path once it has been read; None when it cannot be used (the reason
    has been printed).
    """
    path = pathlib.Path(bench).resolve()
    try:
        sections, _digest = read_bench(path)
    except (OSError, ValueError, configparser.Error, DriverError) as exc:
        print(f"The bench file '{path}' cannot be used: {exc}", file=sys.stderr)
        return None
    devices = ", ".join(sorted(sections)) or "none"
    print(f"Bench file {path}, devices: {devices}.")
    return str(path)


def running_hal_pid() -> int | None:
    """The pid of the HAL that answers on the default port; None when none answers."""
    from pyhal.monitor.link import MonitorLink

    link = MonitorLink(DEFAULT_PORT)
    try:
        report = link.status()
    finally:
        link.close()
    if report is None:
        return None
    return report.pid


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_hal.py",
        description="Start the HAL server with its monitor window, or open the monitor on "
        "the one running.",
    )
    parser.add_argument(
        "--bench",
        metavar="FILE",
        help="the bench file; default: PyPTS's bench.ini, beside its config.ini",
    )
    return parser


def main(arguments: list[str]) -> int:
    try:
        options = _build_parser().parse_args(arguments)
    except SystemExit as exc:
        # argparse has printed the usage and the reason; --help exits 0.
        if exc.code == 0:
            return EXIT_OK
        return EXIT_USAGE
    if options.bench is None:
        bench_given = str(default_bench_path())
        print(f"No --bench given; using PyPTS's bench file {bench_given}.")
    else:
        bench_given = options.bench
    bench = checked_bench_path(bench_given)
    if bench is None:
        return EXIT_BAD_BENCH
    pid = running_hal_pid()
    if pid is not None:
        print(
            f"A HAL server is already running on port {DEFAULT_PORT} (pid {pid}); "
            "opening its monitor."
        )
        from pyhal.monitor.__main__ import main as monitor_main

        return monitor_main([])
    from pyhal.client import start_hal

    try:
        pid = start_hal(bench, DEFAULT_PORT, show_window=True)
    except DriverError as exc:
        print(exc, file=sys.stderr)
        return EXIT_START_FAILED
    print(
        f"Started the HAL server on port {DEFAULT_PORT} (pid {pid}) with its window. "
        "It keeps running when the window is closed; stop it with python -m pyhal --stop."
    )
    return EXIT_OK


# The HAL runs in a process of its own (`python -m pyhal`, started by client.start_hal()), so
# its driver processes never import this file; the guard keeps an import (the tests) silent.
if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
