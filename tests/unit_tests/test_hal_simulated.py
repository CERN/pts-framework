"""Unit tests for the simulated supply and multimeter (src/pyhal/drivers/simulated.py)."""

import pytest

from pyhal import DMM, PSU, DriverError
from pyhal.base_driver import describe_operations, operations_of
from pyhal.drivers.simulated import SimulatedDmm, SimulatedPsu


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
    assert "channel_status" in operations_of(SimulatedPsu)
    assert "identify" in operations_of(SimulatedDmm)


def test_every_operation_is_described_with_a_doc():
    for driver_class in (SimulatedPsu, SimulatedDmm):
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
