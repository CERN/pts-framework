"""The Recipe Editor v2's form: generated from the schema, written through the model."""

import pytest
from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QGroupBox, QLineEdit

from pypts.helper_applications.recipe_creator.rc_model import RecipeModel
from pypts.helper_applications.recipe_editor import schema_form
from pypts.helper_applications.recipe_editor.row_map import StepRef
from pypts.helper_applications.recipe_editor.schema_form import (
    INPUTS,
    OUTPUTS,
    SKIP,
    YAML_BOX,
    SchemaForm,
    field_kind,
    input_entry,
    input_kind,
    input_text,
    read_value,
    value_text,
)
from pypts.recipe.recipe_schema import (
    OUTPUT_SCHEMAS,
    STEP_SCHEMAS,
    HeaderSchema,
    SequenceSchema,
    output_types_for,
)

_RECIPE = """\
# A comment the form must not lose.
name: Form test
version: "1.0"
globals:
  port: ''
---
sequence_name: Main
steps:
  - steptype: Wait
    step_name: Settle
    wait_time: 2
  - steptype: PythonModule
    step_name: Measure
    module: my_tests.py
    method_name: measure
    inputs:
      voltage: 5
      channel: {type: global, global_name: port}
    outputs:
      result: {type: range, min: 4.9, max: 5.1}
  - steptype: PythonModule
    step_name: Add
    module: my_tests.py
    method_name: add
    inputs:
      a: {indexed: [1, 2]}
      b: 2
    outputs:
      sum: {type: equals, indexed: [3, 4]}
"""

_ALL_MODELS = [
    *STEP_SCHEMAS.values(),
    *OUTPUT_SCHEMAS.values(),
    HeaderSchema,
    SequenceSchema,
]


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def model(qapp):
    recipe = RecipeModel()
    recipe.load_yaml(_RECIPE)
    return recipe


@pytest.fixture
def form(model):
    widget = SchemaForm(model)
    model.changed.connect(widget.refresh)
    yield widget
    widget.deleteLater()


def _ref(index: int) -> StepRef:
    return StepRef(
        sequence_index=0, list_name="steps", step_index=index, first_line=0, last_line=0
    )


def _field(form: SchemaForm, *path):
    for field in form._fields:
        if field.path[-len(path) :] == path:
            return field
    raise AssertionError(f"no field for {path}: {[f.path for f in form._fields]}")


# -- generated from the schema -------------------------------------------------------


@pytest.mark.parametrize("model_cls", _ALL_MODELS, ids=lambda m: m.__name__)
def test_every_field_gets_a_widget_of_its_own(model_cls):
    # The YAML box is the fallback; a field landing there needs a widget on purpose.
    for name, info in model_cls.model_fields.items():
        kind = field_kind(model_cls, name, info)
        assert kind != YAML_BOX, f"{model_cls.__name__}.{name} has no widget"


def test_refused_keys_and_tags_are_not_fields():
    wait = STEP_SCHEMAS["wait"]
    assert field_kind(wait, "inputs", wait.model_fields["inputs"]) == SKIP
    assert field_kind(wait, "steptype", wait.model_fields["steptype"]) == SKIP
    assert field_kind(SequenceSchema, "steps", SequenceSchema.model_fields["steps"]) == SKIP


def test_inputs_and_outputs_get_their_editors():
    module = STEP_SCHEMAS["pythonmodule"]
    assert field_kind(module, "inputs", module.model_fields["inputs"]) == INPUTS
    assert field_kind(module, "outputs", module.model_fields["outputs"]) == OUTPUTS


def test_a_field_carries_its_schema_description(form):
    form.show_step(_ref(0), 0)
    field = _field(form, "wait_time")
    assert field.editor.toolTip() == STEP_SCHEMAS["wait"].model_fields["wait_time"].description


def test_the_heading_is_the_step_type_and_its_sentence(form):
    from PySide6.QtWidgets import QLabel

    form.show_step(_ref(0), 0)
    texts = [label.text() for label in form.widget().findChildren(QLabel)]
    assert "Wait" in texts
    assert STEP_SCHEMAS["wait"].model_fields["steptype"].description in texts


# -- values -----------------------------------------------------------------------------


def test_a_value_field_reads_text_the_way_yaml_does():
    assert read_value("2") == 2
    assert read_value("[Continue, Abort]") == ["Continue", "Abort"]
    assert read_value("hello") == "hello"
    assert read_value("[unclosed") == "[unclosed"


def test_a_value_is_shown_as_it_would_be_written():
    assert value_text(2) == "2"
    assert value_text(["A", "B"]) == "[A, B]"
    assert value_text("text") == "text"


def test_editing_a_value_writes_a_number_as_one_undo_entry(model, form):
    form.show_step(_ref(0), 0)
    edit = _field(form, "wait_time").editor
    assert isinstance(edit, QLineEdit)
    edit.setText("7.5")
    edit.editingFinished.emit()
    assert model.steps(0)[0]["wait_time"] == 7.5
    assert model.undo_stack.count() == 1
    assert "# A comment the form must not lose." in model.to_yaml()


def test_a_refill_keeps_the_same_editor(model, form):
    form.show_step(_ref(0), 0)
    edit = _field(form, "wait_time").editor
    edit.setText("3")
    edit.editingFinished.emit()
    assert _field(form, "wait_time").editor is edit
    model.undo_stack.undo()
    assert edit.text() == "2"


def test_emptying_an_optional_text_field_removes_the_key(model, form):
    form.show_step(_ref(0), 0)
    edit = _field(form, "description").editor
    edit.setText("Let it settle")
    edit.editingFinished.emit()
    assert model.steps(0)[0]["description"] == "Let it settle"
    edit.setText("")
    edit.editingFinished.emit()
    assert "description" not in model.steps(0)[0]


def test_a_checkbox_writes_a_bool(model, form):
    form.show_step(_ref(0), 0)
    box = _field(form, "skip").editor
    assert isinstance(box, QCheckBox)
    box.setChecked(True)
    assert model.steps(0)[0]["skip"] is True


def _container(field):
    """The widget holding a field's row: its editor sits one level inside it."""
    return field.editor.parentWidget().parentWidget()


def test_graph_sits_under_more_beside_image_path(model, form):
    form.show_step(_ref(0), 0)
    graph = _container(_field(form, "graph"))
    assert graph is _container(_field(form, "image_path"))
    assert graph is _container(_field(form, "skip"))
    assert graph is not _container(_field(form, "step_name"))


def test_an_output_row_writes_its_type_and_fields(model, form):
    form.show_step(_ref(1), 0)
    field = _field(form, "outputs")
    edits = field.editor.findChildren(QLineEdit)
    min_edit = next(e for e in edits if e.placeholderText() == "min")
    min_edit.setText("4.5")
    min_edit.editingFinished.emit()
    assert schema_form.plain(model.steps(0)[1]["outputs"]["result"]) == {
        "type": "range",
        "min": 4.5,
        "max": 5.1,
    }


def test_a_global_input_keeps_its_kind(model, form):
    form.show_step(_ref(1), 0)
    field = _field(form, "inputs")
    edits = field.editor.findChildren(QLineEdit)
    edits[0].editingFinished.emit()
    assert schema_form.plain(model.steps(0)[1]["inputs"]["channel"]) == {
        "type": "global",
        "global_name": "port",
    }


_OPERATOR_RECIPE = """\
name: Operator test
version: "1.0"
---
sequence_name: Main
steps:
  - steptype: UserWrite
    step_name: Serial
    message: Type it.
    outputs:
      answer: {type: equals, value: ok}
  - steptype: UserWrite
    step_name: Wrong
    message: Type it.
    outputs:
      answer: {type: passfail}
"""


@pytest.fixture
def operator_form(qapp):
    recipe = RecipeModel()
    recipe.load_yaml(_OPERATOR_RECIPE)
    widget = SchemaForm(recipe)
    yield widget
    widget.deleteLater()


def _output_combo(form: SchemaForm) -> QComboBox:
    return _field(form, "outputs").editor.findChildren(QComboBox)[0]


def test_an_operator_step_is_offered_no_passfail_output(operator_form):
    operator_form.show_step(_ref(0), 0)
    combo = _output_combo(operator_form)
    items = [combo.itemText(i) for i in range(combo.count())]
    assert "passfail" not in items
    assert sorted(items) == sorted(output_types_for("userwrite"))


def test_a_pythonmodule_step_is_offered_every_output_type(form):
    form.show_step(_ref(1), 0)
    combo = _output_combo(form)
    items = {combo.itemText(i) for i in range(combo.count())}
    assert items == set(OUTPUT_SCHEMAS)


def test_a_refused_output_type_already_in_the_recipe_stays_shown(operator_form):
    operator_form.show_step(_ref(1), 0)
    combo = _output_combo(operator_form)
    items = [combo.itemText(i) for i in range(combo.count())]
    assert combo.currentText() == "passfail"
    assert items.count("passfail") == 1


def test_adding_an_output_rebuilds_the_form_with_it(model, form):
    # Step 1, the PythonModule: a Wait refuses outputs and its form has no group.
    form.show_step(_ref(1), 0)
    form._add_entry(1, ("steps", 1, "outputs"), "result", {"type": "pass"})
    assert schema_form.plain(model.steps(0)[1]["outputs"]) == {
        "result": {"type": "range", "min": 4.9, "max": 5.1},
        "result_1": {"type": "pass"},
    }
    titles = [group.title() for group in form.widget().findChildren(QGroupBox)]
    assert "Outputs (2)" in titles


def test_editing_one_input_leaves_an_indexed_input_alone(model, form):
    form.show_step(_ref(2), 0)
    field = _field(form, "inputs")
    edits = field.editor.findChildren(QLineEdit)
    # rows: name, value for each input; the second row is "b".
    edits[3].setText("7")
    edits[3].editingFinished.emit()
    inputs = schema_form.plain(model.steps(0)[2]["inputs"])
    assert inputs == {"a": {"indexed": [1, 2]}, "b": 7}


def test_a_local_input_keeps_its_kind(qapp):
    recipe = RecipeModel()
    recipe.load_yaml(
        """name: L
version: "1.0"
---
sequence_name: Main
parameters: [slot]
steps:
  - steptype: PythonModule
    step_name: S
    module: m.py
    method_name: f
    inputs:
      a: {type: local, local_name: slot}
"""
    )
    widget = SchemaForm(recipe)
    widget.show_step(_ref(0), 0)
    edits = _field(widget, "inputs").editor.findChildren(QLineEdit)
    edits[0].editingFinished.emit()
    assert schema_form.plain(recipe.steps(0)[0]["inputs"]["a"]) == {
        "type": "local",
        "local_name": "slot",
    }
    widget.deleteLater()


@pytest.mark.parametrize(
    ("entry", "kind", "text"),
    [
        (2, "value", "2"),
        ({"type": "global", "global_name": "v"}, "global", "v"),
        ({"type": "local", "local_name": "slot"}, "local", "slot"),
        ({"indexed": [1, 2, 4]}, "indexed", "[1, 2, 4]"),
    ],
)
def test_every_input_form_round_trips(entry, kind, text):
    assert input_kind(entry) == kind
    assert input_text(entry) == text
    assert input_entry(kind, text) == entry


@pytest.mark.parametrize(
    ("entry", "kind", "text"),
    [
        ({"Indexed": [1, 2, 4]}, "indexed", "[1, 2, 4]"),
        ({"INDEXED": [3]}, "indexed", "[3]"),
        ({"type": "Local", "local_name": "slot"}, "local", "slot"),
        ({"Type": "LOCAL", "Local_Name": "slot"}, "local", "slot"),
        ({"type": "Global", "global_name": "v"}, "global", "v"),
        ({"TYPE": "global", "GLOBAL_NAME": "v"}, "global", "v"),
    ],
)
def test_a_case_variant_input_is_read_as_the_parser_reads_it(entry, kind, text):
    """The parser lowercases keys and `type`, so these are valid; the editor
    shows their kind and value instead of an empty global."""
    assert input_kind(entry) == kind
    assert input_text(entry) == text


def test_an_equals_output_shows_its_indexed_list(form):
    form.show_step(_ref(2), 0)
    edits = _field(form, "outputs").editor.findChildren(QLineEdit)
    indexed_edit = next(e for e in edits if e.placeholderText() == "indexed")
    assert indexed_edit.text() == "[3, 4]"


def test_the_sequence_fields_have_their_editors():
    parameters = SequenceSchema.model_fields["parameters"]
    assert field_kind(SequenceSchema, "parameters", parameters) == schema_form.NAME_LIST
    sequence_step = STEP_SCHEMAS["sequence"]
    inputs = sequence_step.model_fields["inputs"]
    assert field_kind(sequence_step, "inputs", inputs) == INPUTS


# -- header and sequence ----------------------------------------------------------------


def test_with_nothing_selected_the_header_and_sequence_are_edited(model, form):
    form.show_step(None, 0)
    name = _field(form, "name").editor
    assert name.text() == "Form test"
    name.setText("Renamed")
    name.editingFinished.emit()
    assert model.header()["name"] == "Renamed"
    sequence_name = [f for f in form._fields if f.document == 1 and f.path == ("sequence_name",)]
    assert sequence_name[0].editor.text() == "Main"


def test_report_metadata_is_one_comma_separated_field(model, form):
    form.show_step(None, 0)
    edit = _field(form, "report_metadata").editor
    edit.setText("serial_number, operator")
    edit.editingFinished.emit()
    assert schema_form.plain(model.header()["report_metadata"]) == ["serial_number", "operator"]


# -- problems on fields -------------------------------------------------------------------


def test_a_problem_outlines_its_field(form):
    from pypts.helper_applications.recipe_creator.issue import ValidationIssue

    form.show_step(_ref(1), 0)
    issue = ValidationIssue(
        "error",
        "sequence 'Main', steps[2] 'Measure'",
        "outputs -> result -> max: Field required",
        "hint",
        12,
        document=1,
        path=("steps", 1, "outputs", "result", "max"),
    )
    form.set_issues([issue])
    field = _field(form, "outputs")
    assert field.editor.property("problem") is True
    assert "Field required" in field.problem_label.text()
