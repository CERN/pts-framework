"""
Instruments in software, one of every device type that has verbs - a power supply, a
multimeter, an oscilloscope, an electronic load and a remote shell - for demos, training and
tests without a bench. Standard library only. (The Other type has the loopback and the weather
driver.)

They behave like the real thing as far as test code can see: the device type's verbs, settings
from their bench.ini section, channel and range checks that raise DriverError, readings with a
little noise, and a teardown that leaves the instrument safe (the supply's outputs off).

**SimulatedPsu** (PSU). Each channel drives a resistive load of `load_ohms`: with its output on,
it delivers the set voltage while the load draws less than the current limit (constant
voltage, CV), and the current limit otherwise, at the voltage the load then sees (constant
current, CC). Keys of its bench.ini section ([<name>], all text):

    channels       default 2
    max_volts      default 30, the highest voltage a channel can be set to
    max_amps       default 5, the highest current limit
    load_ohms      default 10, the load on every channel
    noise_pct      default 0.1, the noise on every reading, in percent of the reading
    seed           optional, a whole number: the same readings on every run

**SimulatedDmm** (DMM). Measures a fixed signal for each function: a DC level, or a sine wave
of `signal_hz` with an RMS value, plus noise. A reading beyond the configured range raises
DriverError, as an overloaded meter shows OL. Keys:

    dc_volts         default 3.3
    ac_volts_rms     default 1.0
    dc_amps          default 0.25
    ac_amps_rms      default 0.1
    resistance_ohms  default 1000
    signal_hz        default 50, the frequency of the AC signals
    noise_pct        default 0.1
    seed             optional

Until configure_waveform_acquisition() is called the meter measures DC_VOLTS on its 10 V range,
100 points at 1000 Hz.

**SimulatedScope** (Scope). Every channel sees a sine wave of `signal_hz` with a peak of
`amplitude_v` on `offset_v`, channel n shifted by (n - 1) x 90 degrees, plus noise. A waveform
spans ten divisions of the timebase and is clipped at four divisions above and below the
middle of the screen, as a real screen clips. Keys:

    channels       default 4
    signal_hz      default 1000
    amplitude_v    default 1.0, the peak of the sine
    offset_v       default 0.0
    noise_pct      default 0.1, in percent of the peak
    seed           optional

Until configured every channel is on 1 V/div, 0.5 ms/div, 1000 points.

**SimulatedLoad** (Load). Sinks from a source of `source_volts` behind `source_ohms`, so the
voltage at its input sags as it draws: CC draws its level in amperes, CV holds its level in
volts, CR is a resistance of its level in ohms, CP draws its level in watts (beyond what the
source can give it draws the most the source can give). The current never exceeds `max_amps`.
Keys:

    source_volts   default 12
    source_ohms    default 0.5, above 0
    max_volts      default 80
    max_amps       default 30
    noise_pct      default 0.1
    seed           optional

A mode starts at the level that draws (next to) nothing: CC 0 A, CV max_volts, CR 1 Mohm,
CP 0 W. Teardown switches the input off.

**SimulatedSsh** (SSH). A remote shell that knows a few commands - echo, hostname, whoami,
uname (-r, -a), pwd, ls, cat, true, false; anything else answers exit code 127 - and keeps the
files put_file() sends in memory, for get_file() and cat to give back. Keys:

    host           default simulated-host
    username       default tester
    kernel         default 6.1.0-simulated, what uname -r answers

Every connect starts with an empty remote disk.

**Logging.** What changes the instrument - a setting, an output or input switched, a command
run, a file copied - is logged at INFO; a reading at DEBUG (user decision 2026-12-03). The HAL
forwards both at their own level, as the driver's module logs them.
"""

import logging
import math
import posixpath
import random
import shlex
from pathlib import Path
from typing import Any

from pyhal.base_driver import DriverError
from pyhal.device_types import DMM, PSU, SSH, Load, Scope

logger = logging.getLogger(__name__)

#: The DMM functions, as the DMM device type names them.
DMM_FUNCTIONS = ("DC_VOLTS", "AC_VOLTS", "DC_CURRENT", "AC_CURRENT", "RESISTANCE")

#: The most points one waveform may have.
MAX_POINTS = 100_000


class SimulatedPsu(PSU):
    """A programmable power supply in software, with a resistive load on every channel."""

    def __init__(self) -> None:
        self._channels = 2
        self._max_volts = 30.0
        self._max_amps = 5.0
        self._load_ohms = 10.0
        self._noise_pct = 0.1
        self._random = random.Random()
        #: Per channel: the set voltage, the current limit, whether the output is on.
        self._set_volts: dict[int, float] = {}
        self._limit_amps: dict[int, float] = {}
        self._output: dict[int, bool] = {}
        self._connected = False

    def connect(self, config: dict[str, str]) -> None:
        self._channels = int(_read_number(config, "channels", 2))
        if self._channels < 1:
            raise DriverError(f"A supply has at least one channel, not {self._channels}.")
        self._max_volts = _read_number(config, "max_volts", 30.0)
        self._max_amps = _read_number(config, "max_amps", 5.0)
        self._load_ohms = _read_number(config, "load_ohms", 10.0)
        if self._load_ohms <= 0:
            raise DriverError(f"load_ohms must be above 0, not {self._load_ohms}.")
        self._noise_pct = _read_number(config, "noise_pct", 0.1)
        self._random = _random_from(config)
        for channel in range(1, self._channels + 1):
            self._set_volts[channel] = 0.0
            self._limit_amps[channel] = 1.0
            self._output[channel] = False
        self._connected = True
        logger.info(
            "Simulated supply: %d channel(s), up to %s V and %s A, %s ohm load.",
            self._channels,
            self._max_volts,
            self._max_amps,
            self._load_ohms,
        )

    def teardown(self) -> None:
        # The safe state: every output off. Harmless when nothing was connected.
        for channel in self._output:
            self._output[channel] = False
        if self._connected:
            logger.info("Simulated supply: every output off.")
        self._connected = False

    def identify(self) -> str:
        """The instrument's identity, as *IDN? would answer it."""
        self._check_connected()
        return f"PyHAL,SimulatedPsu,{self._channels}ch,{self._max_volts}V/{self._max_amps}A"

    def set_voltage(self, channel: int, volts: float) -> None:
        """Set the output voltage of a channel, 0 to max_volts."""
        self._check_channel(channel)
        if not 0.0 <= volts <= self._max_volts:
            raise DriverError(f"Voltage must be 0 to {self._max_volts} V, not {volts}.")
        self._set_volts[channel] = float(volts)
        logger.info("Simulated supply: channel %d set to %s V.", channel, volts)

    def set_current_limit(self, channel: int, amps: float) -> None:
        """Set the current limit of a channel, 0 to max_amps."""
        self._check_channel(channel)
        if not 0.0 <= amps <= self._max_amps:
            raise DriverError(f"Current limit must be 0 to {self._max_amps} A, not {amps}.")
        self._limit_amps[channel] = float(amps)
        logger.info("Simulated supply: channel %d current limit %s A.", channel, amps)

    def output_on(self, channel: int) -> None:
        """Switch a channel's output on."""
        self._check_channel(channel)
        self._output[channel] = True
        logger.info("Simulated supply: channel %d output on.", channel)

    def output_off(self, channel: int) -> None:
        """Switch a channel's output off."""
        self._check_channel(channel)
        self._output[channel] = False
        logger.info("Simulated supply: channel %d output off.", channel)

    def measure_voltage(self, channel: int) -> float:
        """The voltage a channel is delivering, in volts; 0 with its output off."""
        volts, _amps, mode = self._operating_point(channel)
        reading = self._noisy(volts)
        logger.debug("Simulated supply: channel %d reads %.4g V (%s).", channel, reading, mode)
        return reading

    def measure_current(self, channel: int) -> float:
        """The current a channel is delivering, in amperes; 0 with its output off."""
        _volts, amps, mode = self._operating_point(channel)
        reading = self._noisy(amps)
        logger.debug("Simulated supply: channel %d reads %.4g A (%s).", channel, reading, mode)
        return reading

    def channel_status(self, channel: int) -> dict[str, Any]:
        """
        One channel at a glance: {"channel", "output_on", "set_volts", "limit_amps", "volts",
        "amps", "mode"}; mode is "CV", "CC" or "OFF".
        """
        volts, amps, mode = self._operating_point(channel)
        return {
            "channel": channel,
            "output_on": self._output[channel],
            "set_volts": self._set_volts[channel],
            "limit_amps": self._limit_amps[channel],
            "volts": self._noisy(volts),
            "amps": self._noisy(amps),
            "mode": mode,
        }

    def _operating_point(self, channel: int) -> tuple[float, float, str]:
        """(volts, amps, mode) the channel delivers into its load, without noise."""
        self._check_channel(channel)
        if not self._output[channel]:
            return 0.0, 0.0, "OFF"
        volts = self._set_volts[channel]
        amps = volts / self._load_ohms
        limit = self._limit_amps[channel]
        if amps <= limit:
            return volts, amps, "CV"
        return limit * self._load_ohms, limit, "CC"

    def _noisy(self, value: float) -> float:
        return _with_noise(self._random, value, self._noise_pct)

    def _check_connected(self) -> None:
        if not self._connected:
            raise DriverError("The simulated supply is not connected.")

    def _check_channel(self, channel: int) -> None:
        self._check_connected()
        if type(channel) is not int or not 1 <= channel <= self._channels:
            raise DriverError(f"Channel must be 1 to {self._channels}, not {channel!r}.")


class SimulatedDmm(DMM):
    """A digital multimeter in software, measuring a fixed DC level or AC sine per function."""

    def __init__(self) -> None:
        self._levels: dict[str, float] = {}
        self._signal_hz = 50.0
        self._noise_pct = 0.1
        self._random = random.Random()
        self._function = "DC_VOLTS"
        self._range = 10.0
        self._sample_rate_hz = 1000.0
        self._points = 100
        self._connected = False

    def connect(self, config: dict[str, str]) -> None:
        self._levels = {
            "DC_VOLTS": _read_number(config, "dc_volts", 3.3),
            "AC_VOLTS": _read_number(config, "ac_volts_rms", 1.0),
            "DC_CURRENT": _read_number(config, "dc_amps", 0.25),
            "AC_CURRENT": _read_number(config, "ac_amps_rms", 0.1),
            "RESISTANCE": _read_number(config, "resistance_ohms", 1000.0),
        }
        self._signal_hz = _read_number(config, "signal_hz", 50.0)
        if self._signal_hz <= 0:
            raise DriverError(f"signal_hz must be above 0, not {self._signal_hz}.")
        self._noise_pct = _read_number(config, "noise_pct", 0.1)
        self._random = _random_from(config)
        self._connected = True
        logger.info("Simulated multimeter: AC signals at %s Hz.", self._signal_hz)

    def teardown(self) -> None:
        self._connected = False

    def identify(self) -> str:
        """The instrument's identity, as *IDN? would answer it."""
        self._check_connected()
        return "PyHAL,SimulatedDmm,6.5 digits"

    def configure_waveform_acquisition(
        self, function: str, range: float, sample_rate_hz: float, points: int
    ) -> None:
        """
        Set what is measured and how a waveform is taken. `function` is one of
        "DC_VOLTS", "AC_VOLTS", "DC_CURRENT", "AC_CURRENT", "RESISTANCE";
        `range` is in the unit of the function (V, A or ohm).
        """
        self._check_connected()
        if function not in DMM_FUNCTIONS:
            known = ", ".join(DMM_FUNCTIONS)
            raise DriverError(f"Function must be one of {known}, not {function!r}.")
        if range <= 0:
            raise DriverError(f"Range must be above 0, not {range}.")
        if sample_rate_hz <= 0:
            raise DriverError(f"Sample rate must be above 0 Hz, not {sample_rate_hz}.")
        if not 1 <= points <= MAX_POINTS:
            raise DriverError(f"Points must be 1 to {MAX_POINTS}, not {points}.")
        self._function = function
        self._range = float(range)
        self._sample_rate_hz = float(sample_rate_hz)
        self._points = int(points)
        logger.info(
            "Simulated multimeter: %s on the %g range, %d point(s) at %g Hz.",
            function,
            range,
            points,
            sample_rate_hz,
        )

    def configuration(self) -> dict[str, Any]:
        """What the meter is set to: {"function", "range", "sample_rate_hz", "points"}."""
        self._check_connected()
        return {
            "function": self._function,
            "range": self._range,
            "sample_rate_hz": self._sample_rate_hz,
            "points": self._points,
        }

    def read_waveform(self) -> dict[str, Any]:
        """
        One acquisition as configured:
        {"x_origin": float, "x_increment": float, "samples": list[float]}.
        """
        self._check_connected()
        level = self._levels[self._function]
        is_ac = self._function.startswith("AC_")
        increment = 1.0 / self._sample_rate_hz
        samples = []
        for index in range(self._points):
            value = level
            if is_ac:
                angle = 2.0 * math.pi * self._signal_hz * index * increment
                value = level * math.sqrt(2.0) * math.sin(angle)
            samples.append(self._in_range(_with_noise(self._random, value, self._noise_pct)))
        logger.debug("Simulated multimeter: a waveform of %d point(s).", len(samples))
        return {"x_origin": 0.0, "x_increment": increment, "samples": samples}

    def measure_point(self) -> float:
        """One reading, however the meter is configured: the DC level or the AC RMS value."""
        self._check_connected()
        level = self._levels[self._function]
        reading = self._in_range(_with_noise(self._random, level, self._noise_pct))
        logger.debug("Simulated multimeter: %s reads %.6g.", self._function, reading)
        return reading

    def get_frequency(self) -> float:
        """The frequency of the signal at the input, in hertz; 0 for a DC function."""
        self._check_connected()
        if self._function.startswith("AC_"):
            return _with_noise(self._random, self._signal_hz, self._noise_pct / 10.0)
        return 0.0

    def _in_range(self, value: float) -> float:
        if abs(value) > self._range:
            raise DriverError(
                f"Over range: {value:.4g} on the {self._range:g} range of {self._function}."
            )
        return value

    def _check_connected(self) -> None:
        if not self._connected:
            raise DriverError("The simulated multimeter is not connected.")


#: The divisions of a scope's screen: across (the timebase) and above or below the middle.
SCOPE_DIVISIONS_ACROSS = 10
SCOPE_DIVISIONS_UP = 4


class SimulatedScope(Scope):
    """An oscilloscope in software: a sine wave on every channel, a quarter period apart."""

    def __init__(self) -> None:
        self._channels = 4
        self._signal_hz = 1000.0
        self._amplitude_v = 1.0
        self._offset_v = 0.0
        self._noise_pct = 0.1
        self._random = random.Random()
        #: Per channel: (volts per division, seconds per division, points).
        self._setup: dict[int, tuple[float, float, int]] = {}
        self._connected = False

    def connect(self, config: dict[str, str]) -> None:
        self._channels = int(_read_number(config, "channels", 4))
        if self._channels < 1:
            raise DriverError(f"A scope has at least one channel, not {self._channels}.")
        self._signal_hz = _read_number(config, "signal_hz", 1000.0)
        if self._signal_hz <= 0:
            raise DriverError(f"signal_hz must be above 0, not {self._signal_hz}.")
        self._amplitude_v = _read_number(config, "amplitude_v", 1.0)
        self._offset_v = _read_number(config, "offset_v", 0.0)
        self._noise_pct = _read_number(config, "noise_pct", 0.1)
        self._random = _random_from(config)
        for channel in range(1, self._channels + 1):
            self._setup[channel] = (1.0, 0.0005, 1000)
        self._connected = True
        logger.info(
            "Simulated scope: %d channel(s), a %s V sine at %s Hz.",
            self._channels,
            self._amplitude_v,
            self._signal_hz,
        )

    def teardown(self) -> None:
        self._connected = False

    def identify(self) -> str:
        """The instrument's identity, as *IDN? would answer it."""
        self._check_connected()
        return f"PyHAL,SimulatedScope,{self._channels}ch"

    def configure_waveform_acquisition(
        self, channel: int, volts_per_division: float, seconds_per_division: float, points: int
    ) -> None:
        """Set a channel's vertical scale, the timebase and how many points a waveform has."""
        self._check_channel(channel)
        if volts_per_division <= 0:
            raise DriverError(f"Volts per division must be above 0, not {volts_per_division}.")
        if seconds_per_division <= 0:
            raise DriverError(
                f"Seconds per division must be above 0, not {seconds_per_division}."
            )
        if not 1 <= points <= MAX_POINTS:
            raise DriverError(f"Points must be 1 to {MAX_POINTS}, not {points}.")
        self._setup[channel] = (float(volts_per_division), float(seconds_per_division), points)
        logger.info(
            "Simulated scope: channel %d at %g V/div, %g s/div, %d point(s).",
            channel,
            volts_per_division,
            seconds_per_division,
            points,
        )

    def configuration(self, channel: int) -> dict[str, Any]:
        """
        A channel's set-up: {"channel", "volts_per_division", "seconds_per_division",
        "points"}.
        """
        self._check_channel(channel)
        volts_per_division, seconds_per_division, points = self._setup[channel]
        return {
            "channel": channel,
            "volts_per_division": volts_per_division,
            "seconds_per_division": seconds_per_division,
            "points": points,
        }

    def read_waveform(self, channel: int) -> dict[str, Any]:
        """
        One acquisition of a channel, as configured, clipped at the screen's edges:
        {"x_origin": float, "x_increment": float, "samples": list[float]}.
        """
        self._check_channel(channel)
        volts_per_division, seconds_per_division, points = self._setup[channel]
        increment = SCOPE_DIVISIONS_ACROSS * seconds_per_division / points
        limit = SCOPE_DIVISIONS_UP * volts_per_division
        samples = []
        for index in range(points):
            value = self._signal(channel, index * increment)
            if value > limit:
                value = limit
            elif value < -limit:
                value = -limit
            samples.append(value)
        logger.debug("Simulated scope: channel %d, a waveform of %d point(s).", channel, points)
        return {"x_origin": 0.0, "x_increment": increment, "samples": samples}

    def measure_point(self, channel: int) -> float:
        """The RMS value of a channel's signal, in volts, whatever the scale is."""
        self._check_channel(channel)
        rms = math.sqrt(self._offset_v**2 + self._amplitude_v**2 / 2.0)
        reading = _with_noise(self._random, rms, self._noise_pct)
        logger.debug("Simulated scope: channel %d reads %.4g V RMS.", channel, reading)
        return reading

    def _signal(self, channel: int, seconds: float) -> float:
        phase = (channel - 1) * math.pi / 2.0
        angle = 2.0 * math.pi * self._signal_hz * seconds + phase
        value = self._offset_v + self._amplitude_v * math.sin(angle)
        if self._noise_pct > 0:
            sigma = abs(self._amplitude_v) * self._noise_pct / 100.0
            value = value + self._random.gauss(0.0, sigma)
        return value

    def _check_connected(self) -> None:
        if not self._connected:
            raise DriverError("The simulated scope is not connected.")

    def _check_channel(self, channel: int) -> None:
        self._check_connected()
        if type(channel) is not int or not 1 <= channel <= self._channels:
            raise DriverError(f"Channel must be 1 to {self._channels}, not {channel!r}.")


#: The electronic load's modes, as the Load device type names them.
LOAD_MODES = ("CC", "CV", "CR", "CP")


class SimulatedLoad(Load):
    """An electronic load in software, sinking from a source with an internal resistance."""

    def __init__(self) -> None:
        self._source_volts = 12.0
        self._source_ohms = 0.5
        self._max_volts = 80.0
        self._max_amps = 30.0
        self._noise_pct = 0.1
        self._random = random.Random()
        self._mode = "CC"
        self._level = 0.0
        self._input = False
        self._connected = False

    def connect(self, config: dict[str, str]) -> None:
        self._source_volts = _read_number(config, "source_volts", 12.0)
        if self._source_volts < 0:
            raise DriverError(f"source_volts must be 0 or above, not {self._source_volts}.")
        self._source_ohms = _read_number(config, "source_ohms", 0.5)
        if self._source_ohms <= 0:
            raise DriverError(f"source_ohms must be above 0, not {self._source_ohms}.")
        self._max_volts = _read_number(config, "max_volts", 80.0)
        self._max_amps = _read_number(config, "max_amps", 30.0)
        self._noise_pct = _read_number(config, "noise_pct", 0.1)
        self._random = _random_from(config)
        self._mode = "CC"
        self._level = _idle_level("CC", self._max_volts)
        self._input = False
        self._connected = True
        logger.info(
            "Simulated load: on a %s V source behind %s ohm, up to %s A.",
            self._source_volts,
            self._source_ohms,
            self._max_amps,
        )

    def teardown(self) -> None:
        # The safe state: the input off. Harmless when nothing was connected.
        self._input = False
        if self._connected:
            logger.info("Simulated load: input off.")
        self._connected = False

    def identify(self) -> str:
        """The instrument's identity, as *IDN? would answer it."""
        self._check_connected()
        return f"PyHAL,SimulatedLoad,{self._max_volts}V/{self._max_amps}A"

    def set_mode(self, mode: str) -> None:
        """
        Constant current, voltage, resistance or power: "CC", "CV", "CR" or "CP". The level
        goes back to one that draws (next to) nothing: 0 A, max_volts, 1 Mohm or 0 W.
        """
        self._check_connected()
        if mode not in LOAD_MODES:
            known = ", ".join(LOAD_MODES)
            raise DriverError(f"Mode must be one of {known}, not {mode!r}.")
        self._mode = mode
        self._level = _idle_level(mode, self._max_volts)
        logger.info("Simulated load: mode %s, level back to %g.", mode, self._level)

    def set_level(self, value: float) -> None:
        """The set point, in the unit of the mode: A, V, ohm or W."""
        self._check_connected()
        most_watts = self._max_volts * self._max_amps
        if self._mode == "CC" and not 0.0 <= value <= self._max_amps:
            raise DriverError(f"Current must be 0 to {self._max_amps} A, not {value}.")
        if self._mode == "CV" and not 0.0 <= value <= self._max_volts:
            raise DriverError(f"Voltage must be 0 to {self._max_volts} V, not {value}.")
        if self._mode == "CR" and value <= 0:
            raise DriverError(f"Resistance must be above 0 ohm, not {value}.")
        if self._mode == "CP" and not 0.0 <= value <= most_watts:
            raise DriverError(f"Power must be 0 to {most_watts} W, not {value}.")
        self._level = float(value)
        logger.info("Simulated load: %s level %g.", self._mode, value)

    def input_on(self) -> None:
        """Start sinking."""
        self._check_connected()
        self._input = True
        logger.info("Simulated load: input on.")

    def input_off(self) -> None:
        """Stop sinking."""
        self._check_connected()
        self._input = False
        logger.info("Simulated load: input off.")

    def measure_voltage(self) -> float:
        """The voltage at the input, in volts."""
        volts, _amps = self._operating_point()
        reading = _with_noise(self._random, volts, self._noise_pct)
        logger.debug("Simulated load: reads %.4g V.", reading)
        return reading

    def measure_current(self) -> float:
        """The current through the input, in amperes; 0 with the input off."""
        _volts, amps = self._operating_point()
        reading = _with_noise(self._random, amps, self._noise_pct)
        logger.debug("Simulated load: reads %.4g A.", reading)
        return reading

    def status(self) -> dict[str, Any]:
        """The load at a glance: {"mode", "level", "input_on", "volts", "amps"}."""
        volts, amps = self._operating_point()
        return {
            "mode": self._mode,
            "level": self._level,
            "input_on": self._input,
            "volts": _with_noise(self._random, volts, self._noise_pct),
            "amps": _with_noise(self._random, amps, self._noise_pct),
        }

    def _operating_point(self) -> tuple[float, float]:
        """(volts, amps) at the input, without noise."""
        self._check_connected()
        source = self._source_volts
        ohms = self._source_ohms
        if not self._input:
            return source, 0.0
        if self._mode == "CC":
            amps = self._level
        elif self._mode == "CV":
            amps = max(source - self._level, 0.0) / ohms
        elif self._mode == "CR":
            amps = source / (ohms + self._level)
        else:
            # CP: V * I = P with V = source - I * ohms; the smaller root. Beyond the most the
            # source can give (source^2 / 4 ohms) it draws that most.
            discriminant = source * source - 4.0 * ohms * self._level
            if discriminant < 0:
                discriminant = 0.0
            amps = (source - math.sqrt(discriminant)) / (2.0 * ohms)
        # Never more than the source's short-circuit current, nor the load's own maximum.
        amps = min(amps, source / ohms, self._max_amps)
        return source - amps * ohms, amps

    def _check_connected(self) -> None:
        if not self._connected:
            raise DriverError("The simulated load is not connected.")


def _idle_level(mode: str, max_volts: float) -> float:
    """The level of a mode that draws (next to) nothing."""
    if mode == "CV":
        return max_volts
    if mode == "CR":
        return 1_000_000.0
    return 0.0


#: The exit code SimulatedSsh answers for a command it does not know, as a shell does.
COMMAND_NOT_FOUND = 127


class SimulatedSsh(SSH):
    """A remote shell in software: a handful of commands and a remote disk in memory."""

    def __init__(self) -> None:
        self._host = "simulated-host"
        self._username = "tester"
        self._kernel = "6.1.0-simulated"
        #: The remote disk: absolute path -> content.
        self._files: dict[str, bytes] = {}
        self._connected = False

    def connect(self, config: dict[str, str]) -> None:
        self._host = config.get("host", "").strip() or "simulated-host"
        self._username = config.get("username", "").strip() or "tester"
        self._kernel = config.get("kernel", "").strip() or "6.1.0-simulated"
        self._files = {}
        self._connected = True
        logger.info("Simulated shell: %s@%s.", self._username, self._host)

    def teardown(self) -> None:
        self._connected = False

    def execute(self, command: str, timeout_s: float | None = None) -> dict[str, Any]:
        """
        Run one command: {"stdout": str, "stderr": str, "exit_code": int}. Known: echo,
        hostname, whoami, uname [-r | -a], pwd, ls [dir], cat FILE, true, false.
        """
        self._check_connected()
        answer = self._run(command)
        logger.info(
            "Simulated shell: '%s' exited with %d.", command, answer["exit_code"]
        )
        return answer

    def _run(self, command: str) -> dict[str, Any]:
        try:
            words = shlex.split(command)
        except ValueError as exc:
            return _shell_answer("", f"sh: {exc}\n", 2)
        if not words:
            return _shell_answer("", "", 0)
        name = words[0]
        arguments = words[1:]
        if name == "echo":
            return _shell_answer(" ".join(arguments) + "\n", "", 0)
        if name == "hostname":
            return _shell_answer(self._host + "\n", "", 0)
        if name == "whoami":
            return _shell_answer(self._username + "\n", "", 0)
        if name == "pwd":
            return _shell_answer(self._home() + "\n", "", 0)
        if name == "true":
            return _shell_answer("", "", 0)
        if name == "false":
            return _shell_answer("", "", 1)
        if name == "uname":
            return self._uname(arguments)
        if name == "ls":
            return self._ls(arguments)
        if name == "cat":
            return self._cat(arguments)
        return _shell_answer("", f"sh: {name}: command not found\n", COMMAND_NOT_FOUND)

    def put_file(self, local_path: str, remote_path: str) -> None:
        """Copy a file from this machine to the remote one (kept in memory)."""
        self._check_connected()
        source = Path(local_path)
        if not source.is_file():
            raise DriverError(f"There is no file {local_path!r} on this machine.")
        content = source.read_bytes()
        self._files[self._absolute(remote_path)] = content
        logger.info(
            "Simulated shell: put %s to %s (%d bytes).",
            local_path,
            self._absolute(remote_path),
            len(content),
        )

    def get_file(self, remote_path: str, local_path: str) -> None:
        """Copy a file from the remote machine to this one."""
        self._check_connected()
        content = self._files.get(self._absolute(remote_path))
        if content is None:
            raise DriverError(f"There is no file {remote_path!r} on {self._host}.")
        Path(local_path).write_bytes(content)
        logger.info(
            "Simulated shell: got %s to %s (%d bytes).",
            self._absolute(remote_path),
            local_path,
            len(content),
        )

    def _uname(self, arguments: list[str]) -> dict[str, Any]:
        if not arguments:
            return _shell_answer("Linux\n", "", 0)
        if arguments == ["-r"]:
            return _shell_answer(self._kernel + "\n", "", 0)
        if arguments == ["-a"]:
            text = f"Linux {self._host} {self._kernel} x86_64 GNU/Linux\n"
            return _shell_answer(text, "", 0)
        options = " ".join(arguments)
        return _shell_answer("", f"uname: invalid option {options}\n", 1)

    def _ls(self, arguments: list[str]) -> dict[str, Any]:
        folder = self._home()
        if arguments:
            folder = self._absolute(arguments[0])
        prefix = folder.rstrip("/") + "/"
        names = set()
        for path in self._files:
            if path.startswith(prefix):
                names.add(path[len(prefix):].split("/", 1)[0])
        if not names:
            return _shell_answer("", "", 0)
        return _shell_answer("\n".join(sorted(names)) + "\n", "", 0)

    def _cat(self, arguments: list[str]) -> dict[str, Any]:
        out: list[str] = []
        for argument in arguments:
            content = self._files.get(self._absolute(argument))
            if content is None:
                error = f"cat: {argument}: No such file or directory\n"
                return _shell_answer("".join(out), error, 1)
            out.append(content.decode("utf-8", errors="replace"))
        return _shell_answer("".join(out), "", 0)

    def _home(self) -> str:
        return f"/home/{self._username}"

    def _absolute(self, remote_path: str) -> str:
        """A remote path made absolute (relative to the home folder) and normalised."""
        return posixpath.normpath(posixpath.join(self._home(), remote_path))

    def _check_connected(self) -> None:
        if not self._connected:
            raise DriverError("The simulated shell is not connected.")


def _shell_answer(stdout: str, stderr: str, exit_code: int) -> dict[str, Any]:
    return {"stdout": stdout, "stderr": stderr, "exit_code": exit_code}


def _read_number(config: dict[str, str], key: str, default: float) -> float:
    text = config.get(key, "").strip()
    if not text:
        return default
    try:
        return float(text)
    except ValueError:
        raise DriverError(f"'{key}' must be a number, not {text!r}.") from None


def _random_from(config: dict[str, str]) -> random.Random:
    text = config.get("seed", "").strip()
    if not text:
        return random.Random()
    try:
        return random.Random(int(text))
    except ValueError:
        raise DriverError(f"'seed' must be a whole number, not {text!r}.") from None


def _with_noise(generator: random.Random, value: float, noise_pct: float) -> float:
    """The value with Gaussian noise of noise_pct percent of it (none on 0)."""
    if noise_pct <= 0 or value == 0:
        return value
    return value + generator.gauss(0.0, abs(value) * noise_pct / 100.0)
