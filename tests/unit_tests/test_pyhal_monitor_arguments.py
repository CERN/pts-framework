"""Unit tests for the device panel's arguments and results (src/pyhal/monitor/arguments.py)."""

import pytest

from pyhal.monitor import arguments
from pyhal.monitor.arguments import (
    ArgumentError,
    build_call,
    field_hint,
    format_result,
    parse_value,
    signature_text,
)


def _parameter(name, annotation="", kind="positional_or_keyword", default=None):
    required = default is None and kind not in ("var_positional", "var_keyword")
    return {
        "name": name,
        "kind": kind,
        "annotation": annotation,
        "default": default,
        "required": required,
    }


@pytest.mark.parametrize(
    ("text", "annotation", "value"),
    [
        ("hello world", "str", "hello world"),
        ("'quoted'", "str", "'quoted'"),
        (" 42 ", "int", 42),
        ("3", "float", 3.0),
        ("2.5e3", "float", 2500.0),
        ("Yes", "bool", True),
        ("off", "bool", False),
        ("None", "float | None", None),
        ("1.5", "float | None", 1.5),
        ("[1, 2.5]", "list[float]", [1, 2.5]),
        ("{'a': 1}", "dict[str, Any]", {"a": 1}),
        ("plain text", "Any", "plain text"),
        ("plain text", "", "plain text"),
        ("[1]", "", [1]),
        ("plain text", "str | None", "plain text"),
    ],
)
def test_parse_value_reads_the_text_by_its_annotation(text, annotation, value):
    assert parse_value(text, annotation) == value


@pytest.mark.parametrize(
    ("text", "annotation", "message"),
    [
        ("4.5", "int", "not a whole number"),
        ("five", "float", "not a number"),
        ("maybe", "bool", "not true or false"),
        ("[1, 2", "list[float]", "not a Python literal"),
        ("text", "dict[str, Any]", "not a Python literal"),
    ],
)
def test_parse_value_refuses_what_does_not_fit(text, annotation, message):
    with pytest.raises(ArgumentError, match=message):
        parse_value(text, annotation)


def test_build_call_passes_filled_fields_by_name_and_leaves_defaults_out():
    parameters = [
        _parameter("channel", "int"),
        _parameter("volts", "float", default="0.0"),
        _parameter("label", "str", kind="keyword_only", default="''"),
    ]
    assert build_call(parameters, {"channel": "1", "volts": "", "label": "x"}) == (
        [],
        {"channel": 1, "label": "x"},
    )


def test_build_call_refuses_an_empty_required_field_and_names_a_bad_one():
    parameters = [_parameter("channel", "int"), _parameter("volts", "float")]
    with pytest.raises(ArgumentError, match="'volts' needs a value"):
        build_call(parameters, {"channel": "1"})
    with pytest.raises(ArgumentError, match="'channel': 'one' is not a whole number"):
        build_call(parameters, {"channel": "one", "volts": "1"})


def test_build_call_spreads_var_positional_and_var_keyword():
    parameters = [
        _parameter("first", "int", kind="positional_only"),
        _parameter("rest", kind="var_positional"),
        _parameter("extra", kind="var_keyword"),
    ]
    assert build_call(parameters, {"first": "1", "rest": "[2, 3]", "extra": "{'a': 4}"}) == (
        [1, 2, 3],
        {"a": 4},
    )
    with pytest.raises(ArgumentError, match=r"'rest': \*args takes a list"):
        build_call(parameters, {"first": "1", "rest": "5"})


def test_build_call_refuses_a_positional_only_after_an_empty_one():
    parameters = [
        _parameter("a", "int", kind="positional_only", default="0"),
        _parameter("b", "int", kind="positional_only", default="0"),
    ]
    with pytest.raises(ArgumentError, match="'b': it cannot be given while 'a' is left empty"):
        build_call(parameters, {"b": "2"})


def test_signature_text_and_field_hint():
    description = {
        "name": "execute",
        "returns": "dict[str, Any]",
        "parameters": [
            _parameter("command", "str"),
            _parameter("timeout_s", "float | None", default="None"),
            _parameter("rest", kind="var_positional"),
        ],
    }
    assert signature_text(description) == (
        "execute(command: str, timeout_s: float | None = None, *rest) -> dict[str, Any]"
    )
    assert field_hint(description["parameters"][0]) == "str"
    assert field_hint(description["parameters"][1]) == "float | None, empty for None"
    assert field_hint(_parameter("x")) == "any literal"


def test_format_result_lays_out_values_and_cuts_long_ones(monkeypatch):
    assert format_result(None) == "None"
    assert format_result("text") == "text"
    assert format_result({"a": 1}) == "{'a': 1}"
    monkeypatch.setattr(arguments, "RESULT_MAX_CHARS", 10)
    text = format_result(list(range(100)))
    assert text.startswith("[0, 1, 2, ")
    assert "more characters not shown" in text
