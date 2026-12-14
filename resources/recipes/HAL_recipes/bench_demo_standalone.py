# SPDX-FileCopyrightText: 2026 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
The bench demo without PyPTS: the hardware layer from a plain Python script.

    python resources/recipes/HAL_recipes/bench_demo_standalone.py [--bench FILE] [--window]

It connects to the HAL server on this machine - starting one when none runs - and calls the
same test functions bench_demo.yml runs in PyPTS (bench_demo_tests.py), printing what each
returns. The only HAL code a script needs is `with pyhal.connect(bench):`; inside it,
get_device() works exactly as in test code PyPTS runs.

- `--bench FILE`: the bench file; PyPTS's own bench.ini when not given (it needs the [psu1],
  [dmm1] and [meteo_Meyrin] sections of bench_demo.yml's header).
- `--window`: when this script starts the HAL, start it with its monitor window. A HAL that
  is already running (python src/pyhal/run_hal.py) is used as it is, window or not.

At the end the connection closes: a HAL this script started is stopped, and one it found
running is asked to close every open device (`close_all`) - also a device a monitor panel
opened.
"""

import argparse
import sys
from pathlib import Path

# bench_demo_tests.py sits beside this file: running the file puts this folder on sys.path.
import bench_demo_tests

import pyhal
from pyhal import DriverError

#: The demo's steps, in order: (what it shows, the test function).
STEPS = [
    ("Supply identity", bench_demo_tests.psu_identify),
    ("Supply power up", bench_demo_tests.psu_power_up),
    ("Supply current limit", bench_demo_tests.psu_current_limit),
    ("Supply power down", bench_demo_tests.psu_power_down),
    ("Meter DC volts", bench_demo_tests.dmm_dc_volts),
    ("Meter AC waveform", bench_demo_tests.dmm_ac_waveform),
    ("Weather at CERN", bench_demo_tests.weather_at_cern),
]


def default_bench() -> str:
    """PyPTS's bench.ini, beside config.ini (the HAL itself never needs PyPTS)."""
    from pypts.config_handler.bench_config import bench_config

    return str(bench_config().path)


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description="The bench demo, without PyPTS.")
    parser.add_argument("--bench", help="the bench file; default: PyPTS's bench.ini")
    parser.add_argument(
        "--window", action="store_true", help="start the HAL with its monitor window"
    )
    options = parser.parse_args(arguments)
    bench = options.bench or default_bench()
    if not Path(bench).is_file():
        print(f"No bench file at {bench}.", file=sys.stderr)
        return 1
    print(f"Bench file: {bench}")

    failures = 0
    with pyhal.connect(bench, show_window=options.window) as hal:
        if hal.started_hal:
            print("Started a HAL server for this script; it stops when the script ends.")
        else:
            print("Using the HAL server that is already running.")
        for title, function in STEPS:
            try:
                result = function()
            except DriverError as exc:
                failures = failures + 1
                print(f"  {title:<22} FAILED: {exc}")
                continue
            values = ", ".join(f"{key} = {_shown(value)}" for key, value in result.items())
            print(f"  {title:<22} {values}")
    if failures:
        print(f"{failures} step(s) failed.")
        return 1
    print("Every step ran.")
    return 0


def _shown(value: object) -> str:
    if isinstance(value, float):
        return f"{value:.4g}"
    return str(value)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
