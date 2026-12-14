# SPDX-FileCopyrightText: 2026 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
The test functions of the bench demo: a power supply, a multimeter and a weather station,
each reached by logical name through get_device().

The same functions run two ways, unchanged:

- in PyPTS, step by step, from bench_demo.yml (each returns a dict whose keys the recipe's
  `outputs` judge);
- in a plain script, bench_demo_standalone.py, with no PyPTS at all.

Nothing here knows that psu1 and dmm1 are simulated
(src/pyhal/src/pyhal/drivers/simulated.py): swap their bench.ini sections for a real supply
and meter whose drivers offer the same device-type verbs, and these functions do not change.
The bench.ini sections are in bench_demo.yml's header.
"""

from pyhal import get_device

#: The supply channel the demo uses.
CHANNEL = 1


def psu_identify():
    """Who the supply says it is."""
    return {"identity": get_device("psu1").identify()}


def psu_power_up():
    """5 V with a 1 A limit into the 10 ohm load: constant voltage, about 0.5 A."""
    psu = get_device("psu1")
    psu.set_voltage(CHANNEL, 5.0)
    psu.set_current_limit(CHANNEL, 1.0)
    psu.output_on(CHANNEL)
    return {
        "volts": psu.measure_voltage(CHANNEL),
        "amps": psu.measure_current(CHANNEL),
    }


def psu_current_limit():
    """12 V asked with a 0.5 A limit: the supply limits the current (CC) at about 5 V."""
    psu = get_device("psu1")
    psu.set_current_limit(CHANNEL, 0.5)
    psu.set_voltage(CHANNEL, 12.0)
    status = psu.channel_status(CHANNEL)
    return {"volts": status["volts"], "amps": status["amps"], "mode": status["mode"]}


def psu_power_down():
    """Output off: nothing delivered."""
    psu = get_device("psu1")
    psu.output_off(CHANNEL)
    return {"volts": psu.measure_voltage(CHANNEL)}


def dmm_dc_volts():
    """One DC reading on the 10 V range: the simulated 3.3 V rail."""
    dmm = get_device("dmm1")
    dmm.configure_waveform_acquisition("DC_VOLTS", 10.0, 1000.0, 100)
    return {"dc_volts": dmm.measure_point()}


def dmm_ac_waveform():
    """A 200-point AC waveform at 5 kHz: its peak and the signal's frequency."""
    dmm = get_device("dmm1")
    dmm.configure_waveform_acquisition("AC_VOLTS", 10.0, 5000.0, 200)
    waveform = dmm.read_waveform()
    samples = waveform["samples"]
    return {
        "points": len(samples),
        "peak_volts": max(abs(sample) for sample in samples),
        "frequency_hz": dmm.get_frequency(),
    }


def weather_at_cern():
    """The air temperature and wind at CERN now (needs internet)."""
    reading = get_device("meteo_Meyrin").current_conditions()
    return {
        "temperature_c": reading["temperature_c"],
        "wind_speed_kmh": reading["wind_speed_kmh"],
    }
