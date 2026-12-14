"""
The device panel's arguments and results, without Qt: what a person typed into an operation's
fields becomes the call's (args, kwargs), and a result becomes text to show.

The panel is generic: it knows an operation only from its description (`describe_operations()`
in base_driver.py, carried by the HAL's `opened`), so the typed text is read by the
parameter's annotation as written:

- `str`: the text itself, no quotes needed;
- `int`, `float`: a number (`float` takes `3` too);
- `bool`: `true` / `false`, `yes` / `no`, `1` / `0`, `on` / `off`, in any case;
- no annotation, `Any`, or a union with `str` or `Any` in it: a Python literal, and the text
  itself when it is not one;
- anything else (`float | None`, `list[float]`, `dict[str, Any]`, ...): a Python literal
  (`ast.literal_eval`: `None`, `1.5`, `[1, 2]`, `{"a": 1}`, `'text'`).

A field left empty is not passed, so the driver's default applies; an empty field of a
required parameter is refused. `*args` takes a list literal, `**kwargs` a dict literal.
"""

import ast
import pprint
from typing import Any

#: The longest result text the panel shows; longer text is cut, saying how much was cut.
RESULT_MAX_CHARS = 20000

_TRUE_WORDS = ("true", "yes", "1", "on")
_FALSE_WORDS = ("false", "no", "0", "off")


class ArgumentError(ValueError):
    """A field's text cannot be read as its parameter's value."""


def parse_value(text: str, annotation: str) -> Any:
    """The value `text` stands for, read by the annotation as written. Raises ArgumentError."""
    kind = annotation.strip()
    if kind == "str":
        return text
    stripped = text.strip()
    if kind == "int":
        try:
            return int(stripped)
        except ValueError:
            raise ArgumentError(f"'{text}' is not a whole number.") from None
    if kind == "float":
        try:
            return float(stripped)
        except ValueError:
            raise ArgumentError(f"'{text}' is not a number.") from None
    if kind == "bool":
        word = stripped.lower()
        if word in _TRUE_WORDS:
            return True
        if word in _FALSE_WORDS:
            return False
        raise ArgumentError(f"'{text}' is not true or false.")
    try:
        return ast.literal_eval(stripped)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        if _text_allowed(kind):
            return text
        raise ArgumentError(
            f"'{text}' is not a Python literal (a number, None, a quoted text, a list "
            "or a dict)."
        ) from None


def build_call(
    parameters: list[dict[str, Any]], texts: dict[str, str]
) -> tuple[list[Any], dict[str, Any]]:
    """
    The (args, kwargs) of a call, from the operation's parameter descriptions and the text of
    each field by parameter name. Raises ArgumentError naming the parameter.
    """
    args: list[Any] = []
    kwargs: dict[str, Any] = {}
    # A positional-only parameter left empty ends the positional ones: a later one cannot be
    # given without it.
    skipped_positional = ""
    for parameter in parameters:
        name = str(parameter.get("name", ""))
        kind = str(parameter.get("kind", "positional_or_keyword"))
        annotation = str(parameter.get("annotation", ""))
        text = texts.get(name, "")
        if text.strip() == "":
            if parameter.get("required"):
                raise ArgumentError(f"'{name}' needs a value.")
            if kind == "positional_only":
                skipped_positional = name
            continue
        try:
            if kind == "var_positional":
                value = parse_value(text, "list")
                if not isinstance(value, (list, tuple)):
                    raise ArgumentError("*args takes a list, such as [1, 2].")
                args.extend(value)
            elif kind == "var_keyword":
                value = parse_value(text, "dict")
                if not isinstance(value, dict):
                    raise ArgumentError("**kwargs takes a dict, such as {'a': 1}.")
                kwargs.update(value)
            elif kind == "positional_only":
                if skipped_positional:
                    raise ArgumentError(
                        f"it cannot be given while '{skipped_positional}' is left empty."
                    )
                args.append(parse_value(text, annotation))
            else:
                kwargs[name] = parse_value(text, annotation)
        except ArgumentError as exc:
            raise ArgumentError(f"'{name}': {exc}") from None
    return args, kwargs


def signature_text(description: dict[str, Any]) -> str:
    """An operation as a line of Python: `set_voltage(channel: int, volts: float) -> None`."""
    parts = []
    for parameter in description.get("parameters", []):
        name = str(parameter.get("name", ""))
        kind = parameter.get("kind")
        if kind == "var_positional":
            name = "*" + name
        elif kind == "var_keyword":
            name = "**" + name
        annotation = parameter.get("annotation") or ""
        part = name
        if annotation:
            part = f"{part}: {annotation}"
        default = parameter.get("default")
        if default is not None:
            part = f"{part} = {default}"
        parts.append(part)
    text = f"{description.get('name', '')}({', '.join(parts)})"
    returns = description.get("returns") or ""
    if returns:
        text = f"{text} -> {returns}"
    return text


def field_hint(parameter: dict[str, Any]) -> str:
    """The grey text an empty field shows: the annotation, and the default when there is one."""
    annotation = parameter.get("annotation") or "any literal"
    kind = parameter.get("kind")
    if kind == "var_positional":
        return "a list of further arguments, e.g. [1, 2]"
    if kind == "var_keyword":
        return "a dict of further keyword arguments, e.g. {'a': 1}"
    default = parameter.get("default")
    if default is not None:
        return f"{annotation}, empty for {default}"
    return str(annotation)


def format_result(value: Any) -> str:
    """A result as the panel shows it: Python's own layout, cut at RESULT_MAX_CHARS."""
    if value is None:
        return "None"
    if isinstance(value, str):
        text = value
    else:
        text = pprint.pformat(value, width=100, compact=True, sort_dicts=False)
    if len(text) > RESULT_MAX_CHARS:
        cut = len(text) - RESULT_MAX_CHARS
        text = text[:RESULT_MAX_CHARS] + f"\n... ({cut} more characters not shown)"
    return text


def _text_allowed(annotation: str) -> bool:
    """Whether text that is not a literal may be taken as plain text."""
    if annotation in ("", "Any"):
        return True
    members = [member.strip() for member in annotation.split("|")]
    return "str" in members or "Any" in members
