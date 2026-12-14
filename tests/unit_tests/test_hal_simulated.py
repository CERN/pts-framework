"""
Unit tests for the simulated instruments (src/pyhal/src/pyhal/drivers/simulated.py).
"""

import logging

import pytest

from pyhal import DMM, PSU, SSH, DriverError, Load, Scope
from pyhal.base_driver import describe_operations, operations_of
from pyhal.drivers.simulated import (
    SimulatedDmm,
    SimulatedLoad,
    SimulatedPsu,
    SimulatedScope,
    SimulatedSsh,
)


@pytest.fixture
def psu():
    driver = SimulatedPsu()
    driver.connect({"noise_pct": "0"})
    yield driver
    driver.teardown()


@pytest.fixture
def dmm():
    driver = SimulatedDmm()
    driver.connect({"noise_pct": "0"})
    yield driver
    driver.teardown()


def test_they_are_of_their_device_types():
    assert issubclass(SimulatedPsu, PSU)
    assert issubclass(SimulatedDmm, DMM)
    assert issubclass(SimulatedScope, Scope)
    assert issubclass(SimulatedLoad, Load)
    assert issubclass(SimulatedSsh, SSH)
    assert "channel_status" in operations_of(SimulatedPsu)
    assert "identify" in operations_of(SimulatedDmm)


def test_every_operation_is_described_with_a_doc():
    for driver_class in (SimulatedPsu, SimulatedDmm, SimulatedScope, SimulatedLoad, SimulatedSsh):
        for description in describe_operations(driver_class):
            assert description["doc"], description["name"]


def test_a_channel_with_its_output_off_delivers_nothing(psu):
    psu.set_voltage(1, 5.0)
    assert psu.measure_voltage(1) == 0.0
    assert psu.measure_current(1) == 0.0
    assert psu.channel_status(1)["mode"] == "OFF"


def test_constant_voltage_below_the_limit(psu):
    psu.set_voltage(1, 5.0)
    psu.set_current_limit(1, 1.0)
    psu.output_on(1)
    assert psu.measure_voltage(1) == 5.0
    assert psu.measure_current(1) == 0.5
    assert psu.channel_status(1)["mode"] == "CV"


def test_constant_current_at_the_limit(psu):
    psu.set_voltage(1, 12.0)
    psu.set_current_limit(1, 0.5)
    psu.output_on(1)
    status = psu.channel_status(1)
    assert status["mode"] == "CC"
    assert status["amps"] == 0.5
    assert status["volts"] == 5.0


def test_teardown_switches_every_output_off(psu):
    psu.set_voltage(2, 3.0)
    psu.output_on(2)
    psu.teardown()
    assert psu._output == {1: False, 2: False}


def test_the_supply_refuses_what_it_cannot_do(psu):
    with pytest.raises(DriverError, match="Channel must be 1 to 2, not 3"):
        psu.output_on(3)
    with pytest.raises(DriverError, match="Channel must be 1 to 2"):
        psu.output_on(True)
    with pytest.raises(DriverError, match=r"Voltage must be 0 to 30.0 V"):
        psu.set_voltage(1, 31.0)
    with pytest.raises(DriverError, match=r"Current limit must be 0 to 5.0 A"):
        psu.set_current_limit(1, -1.0)


def test_the_supply_reads_its_settings():
    driver = SimulatedPsu()
    driver.connect({"channels": "3", "max_volts": "60", "load_ohms": "100"})
    assert driver.identify() == "PyHAL,SimulatedPsu,3ch,60.0V/5.0A"
    driver.set_voltage(3, 50.0)
    assert driver.channel_status(3)["set_volts"] == 50.0
    with pytest.raises(DriverError, match="'load_ohms' must be a number"):
        SimulatedPsu().connect({"load_ohms": "many"})
    with pytest.raises(DriverError, match="load_ohms must be above 0"):
        SimulatedPsu().connect({"load_ohms": "0"})


def test_a_seed_repeats_the_noise():
    readings = []
    for _ in range(2):
        driver = SimulatedPsu()
        driver.connect({"seed": "7"})
        driver.set_voltage(1, 5.0)
        driver.output_on(1)
        readings.append([driver.measure_voltage(1) for _ in range(3)])
    assert readings[0] == readings[1]
    assert readings[0][0] != 5.0


def test_a_disconnected_supply_refuses_calls():
    with pytest.raises(DriverError, match="not connected"):
        SimulatedPsu().identify()


def test_the_meter_measures_dc_until_configured(dmm):
    assert dmm.configuration() == {
        "function": "DC_VOLTS",
        "range": 10.0,
        "sample_rate_hz": 1000.0,
        "points": 100,
    }
    assert dmm.measure_point() == 3.3
    assert dmm.get_frequency() == 0.0


def test_an_ac_waveform_is_a_sine_of_the_signal(dmm):
    dmm.configure_waveform_acquisition("AC_VOLTS", 10.0, 5000.0, 200)
    waveform = dmm.read_waveform()
    assert waveform["x_origin"] == 0.0
    assert waveform["x_increment"] == pytest.approx(0.0002)
    samples = waveform["samples"]
    assert len(samples) == 200
    assert max(samples) == pytest.approx(2**0.5)
    assert samples[0] == pytest.approx(0.0)
    assert dmm.get_frequency() == 50.0
    assert dmm.measure_point() == 1.0


def test_over_range_is_an_error(dmm):
    dmm.configure_waveform_acquisition("RESISTANCE", 100.0, 10.0, 1)
    with pytest.raises(DriverError, match="Over range"):
        dmm.measure_point()


def test_the_meter_refuses_a_bad_configuration(dmm):
    with pytest.raises(DriverError, match="Function must be one of"):
        dmm.configure_waveform_acquisition("OHMS", 1.0, 1.0, 1)
    with pytest.raises(DriverError, match="Range must be above 0"):
        dmm.configure_waveform_acquisition("DC_VOLTS", 0.0, 1.0, 1)
    with pytest.raises(DriverError, match="Points must be 1 to"):
        dmm.configure_waveform_acquisition("DC_VOLTS", 1.0, 1.0, 0)


@pytest.fixture
def scope():
    driver = SimulatedScope()
    driver.connect({"noise_pct": "0"})
    yield driver
    driver.teardown()


@pytest.fixture
def load():
    driver = SimulatedLoad()
    driver.connect({"noise_pct": "0", "source_volts": "12", "source_ohms": "1"})
    yield driver
    driver.teardown()


@pytest.fixture
def ssh():
    driver = SimulatedSsh()
    driver.connect({})
    yield driver
    driver.teardown()


def test_the_scope_shows_a_sine_a_quarter_period_apart(scope):
    assert scope.configuration(1) == {
        "channel": 1,
        "volts_per_division": 1.0,
        "seconds_per_division": 0.0005,
        "points": 1000,
    }
    first = scope.read_waveform(1)
    second = scope.read_waveform(2)
    assert first["x_increment"] == pytest.approx(10 * 0.0005 / 1000)
    assert len(first["samples"]) == 1000
    assert first["samples"][0] == pytest.approx(0.0)
    assert second["samples"][0] == pytest.approx(1.0)
    assert max(first["samples"]) == pytest.approx(1.0, abs=1e-3)
    assert scope.measure_point(1) == pytest.approx(2**-0.5)


def test_the_scope_clips_at_the_screen_edge(scope):
    scope.configure_waveform_acquisition(1, 0.1, 0.0005, 1000)
    samples = scope.read_waveform(1)["samples"]
    assert max(samples) == pytest.approx(0.4)
    assert min(samples) == pytest.approx(-0.4)


def test_the_scope_refuses_what_it_cannot_do(scope):
    with pytest.raises(DriverError, match="Channel must be 1 to 4, not 5"):
        scope.read_waveform(5)
    with pytest.raises(DriverError, match="Volts per division must be above 0"):
        scope.configure_waveform_acquisition(1, 0.0, 0.001, 10)
    with pytest.raises(DriverError, match="Seconds per division must be above 0"):
        scope.configure_waveform_acquisition(1, 1.0, 0.0, 10)
    with pytest.raises(DriverError, match="Points must be 1 to"):
        scope.configure_waveform_acquisition(1, 1.0, 0.001, 0)
    with pytest.raises(DriverError, match="not connected"):
        SimulatedScope().identify()


def test_the_load_draws_nothing_with_its_input_off(load):
    assert load.measure_current() == 0.0
    assert load.measure_voltage() == 12.0


def test_the_load_in_each_mode(load):
    load.input_on()
    load.set_mode("CC")
    load.set_level(2.0)
    assert load.measure_current() == 2.0
    assert load.measure_voltage() == 10.0
    load.set_mode("CV")
    load.set_level(9.0)
    assert load.measure_voltage() == 9.0
    assert load.measure_current() == 3.0
    load.set_mode("CR")
    load.set_level(5.0)
    assert load.measure_current() == pytest.approx(2.0)
    load.set_mode("CP")
    load.set_level(20.0)
    status = load.status()
    assert status["volts"] * status["amps"] == pytest.approx(20.0)
    assert status["mode"] == "CP"
    assert status["input_on"] is True
    # Beyond the most the source can give (12^2 / 4 = 36 W): it draws that most.
    load.set_level(100.0)
    assert load.measure_current() == pytest.approx(6.0)


def test_a_new_mode_starts_drawing_next_to_nothing(load):
    load.input_on()
    load.set_mode("CV")
    assert load.measure_current() == 0.0
    load.set_mode("CR")
    assert load.measure_current() == pytest.approx(12.0 / 1_000_001.0)


def test_the_load_refuses_what_it_cannot_do(load):
    with pytest.raises(DriverError, match="Mode must be one of CC, CV, CR, CP"):
        load.set_mode("XX")
    with pytest.raises(DriverError, match=r"Current must be 0 to 30.0 A"):
        load.set_level(31.0)
    load.set_mode("CR")
    with pytest.raises(DriverError, match="Resistance must be above 0"):
        load.set_level(0.0)
    with pytest.raises(DriverError, match="source_ohms must be above 0"):
        SimulatedLoad().connect({"source_ohms": "0"})


def test_teardown_switches_the_load_input_off(load):
    load.input_on()
    load.teardown()
    assert load._input is False


def test_the_shell_answers_its_commands(ssh):
    assert ssh.execute("echo hello  world") == {
        "stdout": "hello world\n",
        "stderr": "",
        "exit_code": 0,
    }
    assert ssh.execute("hostname")["stdout"] == "simulated-host\n"
    assert ssh.execute("whoami")["stdout"] == "tester\n"
    assert ssh.execute("uname -r")["stdout"] == "6.1.0-simulated\n"
    assert ssh.execute("pwd")["stdout"] == "/home/tester\n"
    assert ssh.execute("false")["exit_code"] == 1
    unknown = ssh.execute("reboot now")
    assert unknown["exit_code"] == 127
    assert "command not found" in unknown["stderr"]


def test_the_shell_reads_its_settings():
    driver = SimulatedSsh()
    driver.connect({"host": "dut1", "username": "op", "kernel": "5.10"})
    assert driver.execute("uname -a")["stdout"] == "Linux dut1 5.10 x86_64 GNU/Linux\n"
    assert driver.execute("pwd")["stdout"] == "/home/op\n"


def test_the_shell_keeps_the_files_it_is_sent(ssh, tmp_path):
    local = tmp_path / "a.txt"
    local.write_text("content", encoding="utf-8")
    ssh.put_file(str(local), "data/a.txt")
    assert ssh.execute("ls")["stdout"] == "data\n"
    assert ssh.execute("ls data")["stdout"] == "a.txt\n"
    assert ssh.execute("cat /home/tester/data/a.txt")["stdout"] == "content"
    back = tmp_path / "back.txt"
    ssh.get_file("data/a.txt", str(back))
    assert back.read_text(encoding="utf-8") == "content"
    assert ssh.execute("cat missing")["exit_code"] == 1
    with pytest.raises(DriverError, match="There is no file 'missing'"):
        ssh.get_file("missing", str(back))
    with pytest.raises(DriverError, match="on this machine"):
        ssh.put_file(str(tmp_path / "nothing"), "x")


def test_changes_are_info_and_readings_debug(psu, load, ssh, caplog):
    caplog.set_level(logging.DEBUG, logger="pyhal.drivers.simulated")
    psu.set_voltage(1, 5.0)
    psu.output_on(1)
    psu.measure_voltage(1)
    load.input_on()
    ssh.execute("hostname")
    info = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    debug = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    assert info == [
        "Simulated supply: channel 1 set to 5.0 V.",
        "Simulated supply: channel 1 output on.",
        "Simulated load: input on.",
        "Simulated shell: 'hostname' exited with 0.",
    ]
    assert debug == ["Simulated supply: channel 1 reads 5 V (CV)."]
