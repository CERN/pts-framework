"""
A simulated power supply and a simulated multimeter: instruments in software, for demos,
training and tests without a bench. Standard library only.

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
"""

import logging
import math
import random
from typing import Any

from pyhal.base_driver import DriverError
from pyhal.device_types import DMM, PSU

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

    def set_current_limit(self, channel: int, amps: float) -> None:
        """Set the current limit of a channel, 0 to max_amps."""
        self._check_channel(channel)
        if not 0.0 <= amps <= self._max_amps:
            raise DriverError(f"Current limit must be 0 to {self._max_amps} A, not {amps}.")
        self._limit_amps[channel] = float(amps)

    def output_on(self, channel: int) -> None:
        """Switch a channel's output on."""
        self._check_channel(channel)
        self._output[channel] = True

    def output_off(self, channel: int) -> None:
        """Switch a channel's output off."""
        self._check_channel(channel)
        self._output[channel] = False

    def measure_voltage(self, channel: int) -> float:
        """The voltage a channel is delivering, in volts; 0 with its output off."""
        volts, _amps, _mode = self._operating_point(channel)
        return self._noisy(volts)

    def measure_current(self, channel: int) -> float:
        """The current a channel is delivering, in amperes; 0 with its output off."""
        _volts, amps, _mode = self._operating_point(channel)
        return self._noisy(amps)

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
        return {"x_origin": 0.0, "x_increment": increment, "samples": samples}

    def measure_point(self) -> float:
        """One reading, however the meter is configured: the DC level or the AC RMS value."""
        self._check_connected()
        level = self._levels[self._function]
        return self._in_range(_with_noise(self._random, level, self._noise_pct))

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
