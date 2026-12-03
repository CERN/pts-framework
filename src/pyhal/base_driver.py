"""
The base every driver derives from, and the error the hardware layer raises.

Standard library only: this module is imported inside the driver's own process
(connection_driver.py) as well as in PyPTS.
"""

import inspect
from abc import ABC, abstractmethod
from typing import Any, ClassVar

#: The three methods every driver has. The hardware layer calls them; they are
#: not offered to test code as operations of the device.
LIFECYCLE_METHODS = ("connect", "teardown", "recover")


class DriverError(Exception):
    """A device could not be reached, or an operation on it failed."""


class BaseDriver(ABC):
    """
    One instrument, or one remote connection, as a plain class.

    No IPC and no framework import: connection_driver.py wraps it. `connect()`
    receives the device's bench.ini section (`[<name>]`) keys as text, minus the
    one key the hardware layer reads itself (`driver`).

    Derive from a device type in device_types.py, never from BaseDriver directly - a
    driver that belongs to no device type is refused. Every public method becomes
    an operation test code can call; return values and arguments must be what
    pickle can carry.
    """

    #: The device type this driver belongs to. Set by each device-type base.
    DEVICE_TYPE: ClassVar[str] = ""

    @abstractmethod
    def connect(self, config: dict[str, str]) -> None:
        """Open the connection `config` describes."""

    @abstractmethod
    def teardown(self) -> None:
        """Close the connection. Must not raise when nothing is open."""

    def recover(self, config: dict[str, str]) -> None:
        """Bring a misbehaving device back: teardown, then connect again."""
        self.teardown()
        self.connect(config)


def operations_of(driver_class: type) -> list[str]:
    """
    The public methods test code may call on a device of this class, sorted.

    Read from the class rather than an instance, so a property is never
    evaluated just to find out what it is.
    """
    names = []
    for name, member in inspect.getmembers(driver_class):
        if name.startswith("_"):
            continue
        if name in LIFECYCLE_METHODS:
            continue
        if callable(member):
            names.append(name)
    return names


def describe_operations(driver_class: type) -> list[dict[str, Any]]:
    """
    One description per operation of `operations_of(driver_class)`, in the same order: what
    a generic front end (the HAL monitor's device panel) needs to offer the call to a person.

    Each is `{"name", "doc", "returns", "parameters"}`; each parameter is `{"name", "kind",
    "annotation", "default", "required"}`. Everything is text, so it crosses the Pipe and the
    wire as it is: `annotation` and `returns` are the annotation as written (`"float"`,
    `"dict[str, Any]"`, `""` when there is none), `default` is the `repr()` of the default
    (None when the parameter has none), `kind` is `positional_only`, `positional_or_keyword`,
    `var_positional`, `keyword_only` or `var_keyword`. `doc` is the method's docstring, the
    device type's when the driver's own method has none (`inspect.getdoc`).

    A method whose signature cannot be read is described as taking `*args, **kwargs`.
    """
    descriptions = []
    for name in operations_of(driver_class):
        descriptions.append(_describe(driver_class, name))
    return descriptions


def _describe(driver_class: type, name: str) -> dict[str, Any]:
    member = getattr(driver_class, name)
    doc = inspect.getdoc(member) or ""
    try:
        signature = inspect.signature(member)
    except (TypeError, ValueError):
        return {
            "name": name,
            "doc": doc,
            "returns": "",
            "parameters": [
                _parameter_text("args", "var_positional", "", None),
                _parameter_text("kwargs", "var_keyword", "", None),
            ],
        }
    parameters = list(signature.parameters.values())
    # A plain method read from the class still has its `self`; a staticmethod has none and a
    # classmethod read from the class is bound already.
    if inspect.isfunction(inspect.getattr_static(driver_class, name)) and parameters:
        parameters = parameters[1:]
    described = []
    for parameter in parameters:
        default = None
        if parameter.default is not inspect.Parameter.empty:
            default = repr(parameter.default)
        described.append(
            _parameter_text(
                parameter.name,
                parameter.kind.name.lower(),
                _annotation_text(parameter.annotation),
                default,
            )
        )
    return {
        "name": name,
        "doc": doc,
        "returns": _annotation_text(signature.return_annotation),
        "parameters": described,
    }


def _parameter_text(
    name: str, kind: str, annotation: str, default: str | None
) -> dict[str, Any]:
    required = default is None and kind not in ("var_positional", "var_keyword")
    return {
        "name": name,
        "kind": kind,
        "annotation": annotation,
        "default": default,
        "required": required,
    }


def _annotation_text(annotation: Any) -> str:
    """An annotation as written; "" when there is none."""
    if annotation is inspect.Parameter.empty or annotation is inspect.Signature.empty:
        return ""
    if isinstance(annotation, str):
        return annotation
    # formatannotation() drops "typing." only at the top: dict[str, typing.Any] keeps it.
    return inspect.formatannotation(annotation).replace("typing.", "")
