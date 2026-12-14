"""
Unit tests for src/pyhal/run_hal.py: it reads the bench file given with --bench, or PyPTS's
bench.ini without it, and starts a HAL with its window (the HAL opens and owns it), or, when a
HAL answers already, opens the monitor on that one. The start and the monitor are replaced, so
no window opens and no HAL starts.
"""

import importlib.util
import pathlib

from pyhal import client
from pyhal.base_driver import DriverError
from pyhal.monitor import __main__ as monitor_main_module
from pypts.config_handler import file_locations

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
RUN_HAL = REPO_ROOT / "src" / "pyhal" / "run_hal.py"

LOOPBACK_BENCH = "[loop1]\ndriver = pyhal.drivers.loopback.LoopbackDriver\n"


def _run_hal_module():
    spec = importlib.util.spec_from_file_location("run_hal", RUN_HAL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _record(monkeypatch, run_hal, running_pid=None, start_error=None):
    """Replace the HAL check, the start and the monitor; what each was called with."""
    calls: dict[str, list] = {"start": [], "monitor": []}

    def fake_start_hal(bench, port, **options):
        calls["start"].append((bench, port, options))
        if start_error is not None:
            raise start_error
        return 4242

    def fake_monitor(argv):
        calls["monitor"].append(list(argv))
        return 0

    monkeypatch.setattr(run_hal, "running_hal_pid", lambda: running_pid)
    monkeypatch.setattr(client, "start_hal", fake_start_hal)
    monkeypatch.setattr(monitor_main_module, "main", fake_monitor)
    return calls


def test_the_launcher_never_imports_pypts():
    source = RUN_HAL.read_text(encoding="utf-8")
    assert "import pypts" not in source
    assert "from pypts" not in source


def test_the_bench_given_starts_a_hal_with_its_window(capsys, monkeypatch, tmp_path):
    run_hal = _run_hal_module()
    calls = _record(monkeypatch, run_hal)
    bench_path = tmp_path / "bench.ini"
    bench_path.write_text(LOOPBACK_BENCH)

    assert run_hal.main(["--bench", str(bench_path)]) == run_hal.EXIT_OK

    assert calls["start"] == [
        (str(bench_path.resolve()), client.DEFAULT_PORT, {"show_window": True})
    ]
    assert calls["monitor"] == []
    printed = capsys.readouterr().out
    assert "devices: loop1." in printed
    assert "pid 4242" in printed
    assert "keeps running when the window is closed" in printed


def test_a_running_hal_gets_only_the_monitor(capsys, monkeypatch, tmp_path):
    run_hal = _run_hal_module()
    calls = _record(monkeypatch, run_hal, running_pid=777)
    bench_path = tmp_path / "bench.ini"
    bench_path.write_text(LOOPBACK_BENCH)

    assert run_hal.main(["--bench", str(bench_path)]) == 0

    assert calls["start"] == []
    assert calls["monitor"] == [[]]
    assert "already running" in capsys.readouterr().out


def test_a_failed_start_says_why(capsys, monkeypatch, tmp_path):
    run_hal = _run_hal_module()
    error = DriverError("The HAL server could not be started: x")
    _record(monkeypatch, run_hal, start_error=error)
    bench_path = tmp_path / "bench.ini"
    bench_path.write_text(LOOPBACK_BENCH)

    assert run_hal.main(["--bench", str(bench_path)]) == run_hal.EXIT_START_FAILED

    assert "The HAL server could not be started: x" in capsys.readouterr().err


def test_the_default_bench_is_pypts_bench_file():
    # Worked out without pypts; it must stay where PyPTS keeps it. (The conftest moves
    # bench_file_path() to a temporary folder, so the comparison is with its parts.)
    run_hal = _run_hal_module()

    expected = file_locations.config_dir() / file_locations.BENCH_FILE_NAME
    assert run_hal.default_bench_path() == expected


def test_no_bench_given_uses_the_default(capsys, monkeypatch, tmp_path):
    run_hal = _run_hal_module()
    calls = _record(monkeypatch, run_hal)
    bench_path = tmp_path / "bench.ini"
    bench_path.write_text(LOOPBACK_BENCH)
    monkeypatch.setattr(run_hal, "default_bench_path", lambda: bench_path)

    assert run_hal.main([]) == run_hal.EXIT_OK

    assert calls["start"] == [
        (str(bench_path.resolve()), client.DEFAULT_PORT, {"show_window": True})
    ]
    printed = capsys.readouterr().out
    assert "No --bench given; using PyPTS's bench file" in printed
    assert "devices: loop1." in printed


def test_no_bench_given_and_no_default_file_stops_with_the_reason(capsys, monkeypatch, tmp_path):
    run_hal = _run_hal_module()
    calls = _record(monkeypatch, run_hal)
    monkeypatch.setattr(run_hal, "default_bench_path", lambda: tmp_path / "bench.ini")

    assert run_hal.main([]) == run_hal.EXIT_BAD_BENCH

    assert calls == {"start": [], "monitor": []}
    assert "cannot be used" in capsys.readouterr().err
    assert not (tmp_path / "bench.ini").exists()


def test_an_unknown_argument_is_a_usage_error(capsys, monkeypatch):
    run_hal = _run_hal_module()
    calls = _record(monkeypatch, run_hal)

    assert run_hal.main(["--port", "29601"]) == run_hal.EXIT_USAGE

    assert calls == {"start": [], "monitor": []}
    assert "unrecognized arguments" in capsys.readouterr().err


def test_a_missing_bench_stops_with_the_reason(capsys, monkeypatch, tmp_path):
    run_hal = _run_hal_module()
    calls = _record(monkeypatch, run_hal)

    assert run_hal.main(["--bench", str(tmp_path / "nowhere.ini")]) == run_hal.EXIT_BAD_BENCH

    assert calls == {"start": [], "monitor": []}
    assert "cannot be used" in capsys.readouterr().err


def test_an_unusable_bench_stops_with_the_reason(capsys, monkeypatch, tmp_path):
    run_hal = _run_hal_module()
    calls = _record(monkeypatch, run_hal)
    bench_path = tmp_path / "bench.ini"
    bench_path.write_text("this is not an INI file\n")

    assert run_hal.main(["--bench", str(bench_path)]) == run_hal.EXIT_BAD_BENCH

    assert calls == {"start": [], "monitor": []}
    assert "cannot be used" in capsys.readouterr().err
