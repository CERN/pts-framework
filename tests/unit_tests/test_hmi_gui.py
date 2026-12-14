# SPDX-FileCopyrightText: 2025 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
Unit tests for the GUI HMI (src/pypts/hmi/gui/).

GUI tests run offscreen: tests/conftest.py sets QT_QPA_PLATFORM=offscreen unless
it is already set, so no window reaches the screen. pytest-qt is already a test
dependency.

The GUI holds its widgets rather than inheriting from one. That is not a style
choice: PySide6's QWidget.__init__ cooperatively calls the next __init__ in the
MRO, so `class GUI(QWidget, HmiClient)` would call HmiClient.__init__ with no
arguments and fail at construction.

What is *not* tested here is the message handling, because the GUI does not
implement any: it inherits the whole protocol from HmiClient, and
test_messages.py asserts that both frontends leave it inherited. These tests
cover the presentation half - the four panel contents and the assembler wiring
between them.
"""

import logging
import queue
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from pypts.config_handler import file_locations
from pypts.messages import QueueWrapper
from pypts.messages.common_messages import ErrorSeverity, ModuleError, ResultType, StepOutcome
from pypts.messages.core_hmi_communication import (
    HmiStopped,
    ModuleErrorReported,
    ShutdownRequested,
    StartSequence,
    StatusChanged,
    StopHmi,
)
from pypts.messages.run_events import (
    PauseSequence,
    RecipeLoaded,
    ResumeSequence,
    RunFinished,
    RunMetadata,
    RunPaused,
    RunResumed,
    RunStarted,
    SequenceSummary,
    StepFinished,
    StepStarted,
    StepSummary,
    StopSequence,
    UserPathRequest,
    UserPathResponse,
    UserPromptRequest,
    UserPromptResponse,
    UserTextRequest,
    UserTextResponse,
)

pytest.importorskip("PySide6", reason="the GUI is an optional extra")


def a_recipe_loaded():
    """A two-sequence recipe summary, the shape every table test needs."""
    main_steps = (
        StepSummary(step_id=uuid4(), step_name="First wait", description="Pause briefly."),
        StepSummary(step_id=uuid4(), step_name="Second wait", description="Pause again."),
    )
    extra_steps = (
        StepSummary(step_id=uuid4(), step_name="Only wait", description="One pause."),
    )
    return RecipeLoaded(
        recipe_name="Wait demo",
        recipe_version="1.0.0",
        main_sequence="Main",
        sequences=(
            SequenceSummary(sequence_name="Main", steps=main_steps),
            SequenceSummary(sequence_name="Extra", steps=extra_steps),
        ),
    )


@pytest.fixture(autouse=True)
def isolated_recent_recipes(tmp_path, monkeypatch):
    """No GUI test may read or write the operator's real recent-recipes list."""
    monkeypatch.setattr(
        file_locations,
        "recent_recipes_path",
        lambda: tmp_path / "state" / "recent_recipes.json",
    )


@pytest.fixture(autouse=True)
def isolated_configuration(tmp_path, monkeypatch):
    """
    No GUI test may read the operator's real config.ini: its [gui] theme and
    window size would decide what every test here sees.

    Pointed at a file that does not exist, so a GUI opens with the template's
    defaults - and a test that wants a configuration writes one there with
    `a_config_file()`. The operating system's theme, which the default theme
    follows, is pinned to light for the same reason.
    """
    from pypts.hmi.gui import gui as gui_module

    monkeypatch.setattr(
        file_locations, "config_file_path", lambda: tmp_path / "config" / "config.ini"
    )
    monkeypatch.setattr(gui_module, "detect_system_dark_mode", lambda app=None: False)
    yield


@pytest.fixture
def gui(qapp):
    """A constructed GUI with both wrappers wired to plain queues.

    `qapp` comes from pytest-qt and gives the widgets the QApplication they
    need. Yields (gui, outbox, inbox) where outbox holds what the GUI sent to
    CORE.
    """
    from PySide6.QtCore import QCoreApplication, QEvent

    from pypts.hmi.gui.gui import GUI

    outbox: queue.Queue = queue.Queue()
    inbox: queue.Queue = queue.Queue()
    instance = GUI(QueueWrapper(outbox), QueueWrapper(inbox))
    yield instance, outbox, QueueWrapper(inbox)
    instance.timer.stop()
    instance.log_timer.stop()
    # closeEvent redirects [X] to a shutdown request; the teardown must really
    # close, or every test leaks an offscreen window into the next one.
    instance.window.allow_close = True
    instance.window.close()
    # Closing only hides it. Delete it too: every window left alive made each
    # next GUI slower to build, and the whole file took about ten minutes.
    instance.window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def drain(a_queue):
    """Everything waiting on a queue right now, as a list."""
    messages = []
    while True:
        try:
            messages.append(a_queue.get_nowait())
        except queue.Empty:
            return messages


def load_demo_recipe(instance, inbox):
    event = a_recipe_loaded()
    inbox.send(event)
    instance.poll_core()
    return event


def result_column_texts(table):
    return [table.item(row, 2).text() for row in range(table.rowCount())]


def test_theme_detection_returns_a_bool(qapp):
    """detect_system_dark_mode is always callable and returns a bool."""
    from pypts.hmi.gui.gui_theme import detect_system_dark_mode

    result = detect_system_dark_mode(qapp)

    assert isinstance(result, bool)


# --------------------------------------------------------------------------
# The status line and the shutdown handshake (pre-rebuild contract, kept)
# --------------------------------------------------------------------------


def test_gui_starts_offscreen(gui):
    """Construction alone is worth asserting - it is where the MRO trap fires."""
    instance, _outbox, _inbox = gui
    instance.show()

    assert instance.window.isVisible()
    assert instance.status_label.text() == "Status: Idle"


def test_status_label_follows_update_status_events(gui):
    instance, _outbox, inbox = gui

    inbox.send(StatusChanged(text="Running Main"))
    instance.poll_core()

    assert instance.status_label.text() == "Status: Running Main"


def test_module_errors_are_shown_to_the_operator(gui):
    """Before ModuleErrorReported existed, an error could only reach the log file."""
    instance, _outbox, inbox = gui

    inbox.send(
        ModuleErrorReported(
            error=ModuleError(
                source="pypts.sequencer.sequencer",
                severity=ErrorSeverity.ERROR,
                message="instrument did not respond",
            )
        )
    )
    instance.poll_core()

    assert "instrument did not respond" in instance.status_label.text()


def test_stop_button_asks_core_to_shut_down(gui):
    """The button asks; it does not leave.

    A frontend that stopped itself would orphan the Sequencer and the Report,
    which is what used to happen when the window was simply closed.
    """
    instance, outbox, _inbox = gui

    instance.request_shutdown()

    assert isinstance(outbox.get_nowait(), ShutdownRequested)
    assert instance.running is True


def test_stop_from_core_closes_the_window_and_acknowledges(gui):
    """The GUI half of the shutdown handshake CORE waits for."""
    instance, outbox, inbox = gui
    instance.show()

    inbox.send(StopHmi())
    instance.poll_core()

    assert instance.running is False
    assert not instance.window.isVisible()
    assert isinstance(outbox.get_nowait(), HmiStopped)


def test_window_close_asks_core_first_then_closes_on_stop_hmi(gui):
    """[X] is a shutdown *request* - the window only really closes when CORE
    answers StopHmi, so nothing is ever orphaned by closing the window."""
    instance, outbox, inbox = gui
    instance.show()

    instance.window.close()

    assert isinstance(outbox.get_nowait(), ShutdownRequested)
    assert instance.window.isVisible(), "the window must outlive its own [X] click"

    inbox.send(StopHmi())
    instance.poll_core()

    assert not instance.window.isVisible()
    assert isinstance(outbox.get_nowait(), HmiStopped)


# --------------------------------------------------------------------------
# The step table
# --------------------------------------------------------------------------


def test_recipe_loaded_prefills_the_step_table(gui):
    instance, _outbox, inbox = gui
    event = load_demo_recipe(instance, inbox)

    table = instance.step_table.table
    assert table.rowCount() == 2
    assert [table.item(row, 0).text() for row in range(2)] == ["First wait", "Second wait"]
    assert [table.item(row, 1).text() for row in range(2)] == ["Pause briefly.", "Pause again."]
    assert result_column_texts(table) == ["Pending", "Pending"]
    from PySide6.QtCore import Qt

    stored = [table.item(row, 0).data(Qt.ItemDataRole.UserRole) for row in range(2)]
    assert stored == [str(step.step_id) for step in event.sequences[0].steps]


def test_step_started_marks_the_row_running(gui):
    instance, _outbox, inbox = gui
    event = load_demo_recipe(instance, inbox)

    second = event.sequences[0].steps[1]
    inbox.send(StepStarted(step_id=second.step_id, step_name=second.step_name))
    instance.poll_core()

    assert result_column_texts(instance.step_table.table) == ["Pending", "Running..."]


def test_step_finished_writes_the_colored_verdict(gui):
    instance, _outbox, inbox = gui
    event = load_demo_recipe(instance, inbox)
    first, second = event.sequences[0].steps

    inbox.send(
        StepFinished(
            outcome=StepOutcome(
                step_id=first.step_id, step_name=first.step_name, result=ResultType.PASS
            )
        )
    )
    inbox.send(
        StepFinished(
            outcome=StepOutcome(
                step_id=second.step_id,
                step_name=second.step_name,
                result=ResultType.FAIL,
                error_info="expected 45, got 44",
            )
        )
    )
    instance.poll_core()

    # The chips the table paints with, from the one file allowed to own the
    # colours. The fixtures pin the light theme, so get_palette(False) is what
    # _state_item() reads; a palette retune must not fail this test.
    from PySide6.QtGui import QColor

    from pypts.hmi.gui.palette import get_palette

    verdicts = get_palette(False).verdicts
    table = instance.step_table.table
    assert result_column_texts(table) == ["PASS", "FAIL"]
    assert table.item(0, 2).background().color() == QColor(verdicts["PASS"].background)
    assert table.item(0, 2).foreground().color() == QColor(verdicts["PASS"].text)
    assert table.item(1, 2).background().color() == QColor(verdicts["FAIL"].background)
    assert "expected 45" in table.item(1, 2).toolTip()


def test_a_run_restart_resets_the_verdicts_to_pending(gui):
    instance, _outbox, inbox = gui
    event = load_demo_recipe(instance, inbox)
    first = event.sequences[0].steps[0]

    inbox.send(
        StepFinished(
            outcome=StepOutcome(
                step_id=first.step_id, step_name=first.step_name, result=ResultType.PASS
            )
        )
    )
    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description=""))
    instance.poll_core()

    assert result_column_texts(instance.step_table.table) == ["Pending", "Pending"]


def test_showing_another_sequence_refills_the_table(gui):
    instance, _outbox, inbox = gui
    load_demo_recipe(instance, inbox)

    instance.show_sequence("Extra")

    table = instance.step_table.table
    assert table.rowCount() == 1
    assert table.item(0, 0).text() == "Only wait"


# --------------------------------------------------------------------------
# The run progress bar - GUI only, counted from the summary and StepFinished
# --------------------------------------------------------------------------


def a_nested_recipe_loaded():
    """Main: a step, a call (group row) with two steps inside, and a teardown step."""
    rows = (
        StepSummary(step_id=uuid4(), step_name="Setup", description=""),
        StepSummary(step_id=uuid4(), step_name="Sub", description="", is_group=True),
        StepSummary(step_id=uuid4(), step_name="Inner one", description="", depth=1),
        StepSummary(step_id=uuid4(), step_name="Inner two", description="", depth=1),
        StepSummary(step_id=uuid4(), step_name="Teardown", description=""),
    )
    return RecipeLoaded(
        recipe_name="Nested demo",
        recipe_version="1.0.0",
        main_sequence="Main",
        sequences=(SequenceSummary(sequence_name="Main", steps=rows),),
    )


def test_step_numbers_follow_the_call_tree():
    from pypts.hmi.gui.step_table import step_numbers

    assert step_numbers([0, 0, 1, 1, 2, 1, 0]) == ["1", "2", "2.1", "2.2", "2.2.1", "2.3", "3"]
    assert step_numbers([0, 1, 2, 0]) == ["1", "1.1", "1.1.1", "2"]
    assert step_numbers([]) == []


def test_the_step_table_numbers_rows_by_sequence(gui):
    """Top-level rows count 1, 2, 3 whatever is folded inside; a group's rows are 2.1, 2.2."""
    instance, _outbox, inbox = gui
    inbox.send(a_nested_recipe_loaded())
    instance.poll_core()
    table = instance.step_table.table

    numbers = [table.verticalHeaderItem(row).text() for row in range(table.rowCount())]

    assert numbers == ["1", "2", "2.1", "2.2", "3"]


def test_fold_all_and_unfold_all_sit_right_of_the_tabs_and_act_on_every_group(gui):
    """Greyed with no recipe; a recipe opens folded; the buttons fold and unfold it all."""
    instance, _outbox, inbox = gui
    window = instance.window
    table = instance.step_table.table
    assert window.fold_all_button.isEnabled() is False
    assert window.unfold_all_button.isEnabled() is False

    inbox.send(a_nested_recipe_loaded())
    instance.poll_core()

    assert window.fold_all_button.isEnabled() is True
    assert table.isRowHidden(2) is True, "a recipe still opens folded"

    window.unfold_all_button.click()
    assert [table.isRowHidden(row) for row in range(5)] == [False] * 5

    window.fold_all_button.click()
    assert table.isRowHidden(2) is True
    assert table.isRowHidden(3) is True

    layout = window.view_tabs.parentWidget().layout().itemAt(0).layout()
    order = [layout.indexOf(window.view_tabs), layout.indexOf(window.fold_all_button)]
    assert order[0] < order[1]
    assert layout.indexOf(window.fold_all_button) < layout.indexOf(window.unfold_all_button)


def finished(step, result=ResultType.PASS):
    return StepFinished(
        outcome=StepOutcome(step_id=step.step_id, step_name=step.step_name, result=result)
    )


def test_progress_text_counts_and_rounds_the_percentage_down():
    from pypts.hmi.gui.run_progress import progress_text

    assert progress_text(6, 15) == "6 / 15 (40 %)"
    assert progress_text(2, 3) == "2 / 3 (66 %)"
    assert progress_text(0, 0) == "0 / 0 (0 %)"


def test_the_progress_bar_is_hidden_until_a_recipe_is_loaded(gui):
    instance, _outbox, inbox = gui
    progress = instance.window.run_progress
    assert progress.isHidden()

    load_demo_recipe(instance, inbox)

    assert not progress.isHidden()
    assert progress.label.text() == "0 / 2 (0 %)"


def test_the_progress_bar_sits_over_the_right_hand_pane(gui):
    """Above the center content, in the same pane - not in the recipe label's row."""
    instance, _outbox, _inbox = gui
    progress = instance.window.run_progress
    right_pane = instance.center.parentWidget()

    assert progress.parentWidget() is right_pane
    layout = right_pane.layout()
    assert layout.indexOf(progress) < layout.indexOf(instance.center)


def test_the_log_folds_away_to_its_header_and_comes_back(gui):
    from pypts.hmi.gui.center_view import LOG_PIN_TOOLTIP, LOG_UNPIN_TOOLTIP

    instance, _outbox, _inbox = gui
    center = instance.center
    pin = center.log_collapse_button
    assert center.is_log_collapsed() is False
    assert pin.text() == "", "an icon only"
    assert pin.icon().isNull() is False
    assert pin.toolTip() == LOG_PIN_TOOLTIP

    pin.click()

    assert center.is_log_collapsed() is True
    assert pin.isChecked() is True
    assert pin.toolTip() == LOG_UNPIN_TOOLTIP
    assert pin.isHidden() is False, "the way back stays"

    pin.click()

    assert center.is_log_collapsed() is False
    assert pin.isChecked() is False
    assert pin.toolTip() == LOG_PIN_TOOLTIP


def test_a_pinned_log_drops_to_the_bottom_of_the_pane(qapp):
    """The picture area takes the room the log had, not a gap; unpinning gives it back."""
    from pypts.hmi.gui.center_view import CenterContent

    center = CenterContent()
    center.resize(500, 700)
    center.show()
    qapp.processEvents()
    sizes_before = center.log_splitter.sizes()

    center.log_collapse_button.click()
    qapp.processEvents()

    header_height = center.log_section.height()
    assert header_height < 60, "only the header row is left"
    assert center.log_section.geometry().bottom() >= center.height() - 2
    gap = center.log_splitter.handleWidth() + 2
    assert center.interaction.height() >= center.height() - header_height - gap

    center.log_collapse_button.click()
    qapp.processEvents()

    assert center.log_splitter.sizes() == sizes_before
    center.close()


def test_the_log_boundary_can_be_dragged(gui):
    """A vertical splitter between the picture area and the log section."""
    from PySide6.QtCore import Qt

    instance, _outbox, _inbox = gui
    splitter = instance.center.log_splitter

    assert splitter.orientation() == Qt.Orientation.Vertical
    assert splitter.widget(0) is instance.center.interaction
    assert splitter.widget(1) is instance.center.log_section


def test_the_progress_bar_counts_nested_steps_but_not_call_rows(gui):
    instance, _outbox, inbox = gui
    event = a_nested_recipe_loaded()
    inbox.send(event)
    instance.poll_core()
    setup, call, inner_one, inner_two, teardown = event.sequences[0].steps
    progress = instance.window.run_progress
    assert progress.label.text() == "0 / 4 (0 %)"

    inbox.send(RunStarted(recipe_name="Nested demo", recipe_description=""))
    inbox.send(finished(setup))
    inbox.send(finished(inner_one))
    inbox.send(finished(inner_two, ResultType.SKIP))
    inbox.send(finished(call))
    instance.poll_core()

    assert progress.label.text() == "3 / 4 (75 %)"
    assert progress.bar.value() == 3
    assert progress.bar.maximum() == 4

    inbox.send(finished(teardown, ResultType.STOP))
    instance.poll_core()
    assert progress.label.text() == "4 / 4 (100 %)"


def test_a_step_finished_twice_is_counted_once(gui):
    instance, _outbox, inbox = gui
    event = load_demo_recipe(instance, inbox)
    first = event.sequences[0].steps[0]

    inbox.send(finished(first))
    inbox.send(finished(first))
    instance.poll_core()

    assert instance.window.run_progress.label.text() == "1 / 2 (50 %)"


def test_the_progress_bar_empties_on_run_start_and_on_a_new_selection(gui):
    instance, _outbox, inbox = gui
    event = load_demo_recipe(instance, inbox)
    progress = instance.window.run_progress

    inbox.send(finished(event.sequences[0].steps[0]))
    inbox.send(RunFinished(result=ResultType.PASS, outcomes=()))
    instance.poll_core()
    assert progress.label.text() == "1 / 2 (50 %)"

    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description=""))
    instance.poll_core()
    assert progress.label.text() == "0 / 2 (0 %)"

    instance.show_sequence("Extra")
    assert progress.label.text() == "0 / 1 (0 %)"


# --------------------------------------------------------------------------
# The top bar - commands out, state machine
# --------------------------------------------------------------------------


def test_run_lifecycle_drives_the_button_states(gui):
    instance, _outbox, inbox = gui
    top = instance.top_bar

    assert top.open_button.isEnabled()
    assert not top.start_button.isEnabled()
    assert not top.stop_button.isEnabled()

    load_demo_recipe(instance, inbox)
    assert top.start_button.isEnabled()
    assert not top.stop_button.isEnabled()

    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description=""))
    instance.poll_core()
    assert not top.open_button.isEnabled()
    assert not top.start_button.isEnabled()
    assert top.stop_button.isEnabled()

    inbox.send(RunFinished(result=ResultType.DONE))
    instance.poll_core()
    assert top.open_button.isEnabled()
    assert top.start_button.isEnabled()
    assert not top.stop_button.isEnabled()


def test_start_sends_the_main_sequence(gui, qtbot):
    instance, outbox, inbox = gui
    load_demo_recipe(instance, inbox)
    top = instance.top_bar

    top.start_button.click()

    sent = drain(outbox)
    assert StartSequence(sequence_name="Main") in sent


def test_there_is_no_sequence_chooser(gui):
    from PySide6.QtWidgets import QComboBox

    instance, _outbox, _inbox = gui

    assert not hasattr(instance.top_bar, "sequence_combo")
    assert instance.top_bar.findChildren(QComboBox) == []


def test_start_is_labelled_resume_while_paused(gui):
    instance, _outbox, inbox = gui
    load_demo_recipe(instance, inbox)
    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description=""))
    instance.poll_core()
    top = instance.top_bar

    top.set_paused(True)
    assert top.start_button.text() == "Resume"

    top.set_paused(False)
    assert top.start_button.text() == "Start"


def test_stop_button_sends_stop_sequence(gui):
    instance, outbox, inbox = gui
    load_demo_recipe(instance, inbox)
    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description=""))
    instance.poll_core()

    instance.top_bar.stop_button.click()

    assert StopSequence() in drain(outbox)


# --------------------------------------------------------------------------
# The center view - prompts
# --------------------------------------------------------------------------


def test_ask_user_shows_the_prompt_and_answers_once(gui):
    instance, outbox, _inbox = gui
    request = UserPromptRequest(
        request_id=uuid4(), message="Connect the DUT", options=("yes", "no")
    )

    instance.ask_user(request)

    center = instance.center
    assert not center.interaction.is_idle()
    assert "Connect the DUT" in center.prompt_message.text()
    # Cancel is appended to every prompt, after the recipe's own options, so
    # the operator is never stuck in front of a question they cannot answer.
    assert [b.text() for b in center.option_buttons] == ["yes", "no", "Cancel"]

    center.option_buttons[0].click()

    assert UserPromptResponse(request_id=request.request_id, choice="yes") in drain(outbox)
    assert center.interaction.is_idle()


def test_the_cancel_button_declines_the_prompt(gui):
    """Cancel answers None, which the step that asked turns into an ERROR."""
    instance, outbox, _inbox = gui
    request = UserPromptRequest(
        request_id=uuid4(), message="Connect the DUT", options=("yes", "no")
    )

    instance.ask_user(request)
    instance.center.option_buttons[-1].click()

    assert UserPromptResponse(request_id=request.request_id, choice=None) in drain(outbox)
    assert instance.center.interaction.is_idle()


def test_a_second_cancel_click_answers_nothing(gui):
    """The exactly-once gate covers Cancel like any other answer."""
    instance, outbox, _inbox = gui
    request = UserPromptRequest(request_id=uuid4(), message="Well?", options=("ok",))

    instance.ask_user(request)
    cancel = instance.center.option_buttons[-1]
    cancel.click()
    drain(outbox)
    cancel.click()

    assert drain(outbox) == []


def test_a_new_prompt_declines_the_unanswered_one(gui):
    """A step waiting on the old request must be released, not stranded."""
    instance, outbox, _inbox = gui
    first = UserPromptRequest(request_id=uuid4(), message="First?", options=("ok",))
    second = UserPromptRequest(request_id=uuid4(), message="Second?", options=("ok",))

    instance.ask_user(first)
    instance.ask_user(second)

    assert UserPromptResponse(request_id=first.request_id, choice=None) in drain(outbox)
    assert "Second?" in instance.center.prompt_message.text()


def test_run_finished_cancels_a_pending_prompt(gui):
    instance, outbox, inbox = gui
    request = UserPromptRequest(request_id=uuid4(), message="Still there?", options=("ok",))
    instance.ask_user(request)

    inbox.send(RunFinished(result=ResultType.STOP))
    instance.poll_core()

    assert UserPromptResponse(request_id=request.request_id, choice=None) in drain(outbox)
    # After run finishes the center returns to the idle interaction panel.
    assert instance.center.interaction.is_idle()


def test_ask_user_text_round_trip(gui):
    instance, outbox, _inbox = gui
    request = UserTextRequest(
        request_id=uuid4(), message="Scan or type the serial number"
    )

    instance.ask_user_text(request)
    center = instance.center
    panel = center.interaction
    assert not panel.is_idle()
    assert "serial number" in center.prompt_message.text()
    # No empty answers: OK stays disabled until something is typed, which is
    # why no recipe has to spell an `allow_empty` out.
    assert not panel.text_ok_button.isEnabled()
    panel.text_input.setText("SN-0042")
    assert panel.text_ok_button.isEnabled()
    panel.text_ok_button.click()

    assert UserTextResponse(request_id=request.request_id, text="SN-0042") in drain(outbox)
    assert panel.is_idle()

    # And the cancel path answers None rather than leaving the step waiting.
    request2 = UserTextRequest(request_id=uuid4(), message="Again?")
    instance.ask_user_text(request2)
    panel.text_cancel_button.click()
    assert UserTextResponse(request_id=request2.request_id, text=None) in drain(outbox)


def test_a_text_request_supersedes_an_unanswered_prompt(gui):
    """The two questions share one panel, so the exactly-once gate spans both."""
    instance, outbox, _inbox = gui
    prompt = UserPromptRequest(request_id=uuid4(), message="Well?", options=("ok",))
    text_request = UserTextRequest(request_id=uuid4(), message="Type it")

    instance.ask_user(prompt)
    instance.ask_user_text(text_request)

    assert UserPromptResponse(request_id=prompt.request_id, choice=None) in drain(outbox)
    assert "Type it" in instance.center.prompt_message.text()


# --------------------------------------------------------------------------
# The center view - the path prompt (UserLoading)
# --------------------------------------------------------------------------


def a_path_request(select="file", message="Select the calibration file for this unit."):
    return UserPathRequest(request_id=uuid4(), message=message, select=select)


def no_real_file_dialog(monkeypatch, chosen_file="", chosen_folder=""):
    """Replace both choosers the path page can open, so no real dialog appears.
    Returns the list of calls, each (kind, start_folder)."""
    from pypts.hmi.gui import interaction_panel

    calls = []

    def fake_open_file_name(parent, caption="", start_folder=""):
        calls.append(("file", start_folder))
        return chosen_file, ""

    def fake_existing_directory(parent, caption="", start_folder=""):
        calls.append(("folder", start_folder))
        return chosen_folder

    monkeypatch.setattr(interaction_panel.QFileDialog, "getOpenFileName", fake_open_file_name)
    monkeypatch.setattr(
        interaction_panel.QFileDialog, "getExistingDirectory", fake_existing_directory
    )
    return calls


def test_a_path_request_shows_the_path_page(gui):
    instance, _outbox, inbox = gui

    request = a_path_request()
    inbox.send(request)
    instance.poll_core()

    center = instance.center
    panel = center.interaction
    assert not panel.is_idle()
    assert "calibration file" in center.prompt_message.text()
    assert panel.path_input.text() == ""
    assert panel.path_browse_button.text() == "Browse..."
    assert not panel.path_ok_button.isEnabled()


def test_path_ok_is_disabled_until_the_path_is_an_existing_file(gui, tmp_path):
    instance, _outbox, _inbox = gui
    instance.ask_user_path(a_path_request(select="file"))
    panel = instance.center.interaction

    assert not panel.path_ok_button.isEnabled()
    assert panel.path_hint_label.text() != ""

    panel.path_input.setText(str(tmp_path / "missing.csv"))
    assert not panel.path_ok_button.isEnabled()
    assert panel.path_hint_label.text() == "No such file."

    panel.path_input.setText(str(tmp_path))
    assert not panel.path_ok_button.isEnabled()
    assert panel.path_hint_label.text() == "That is a folder - a file is asked for."

    calibration = tmp_path / "unit42.csv"
    calibration.write_text("1,2,3")
    panel.path_input.setText(str(calibration))
    assert panel.path_ok_button.isEnabled()
    assert panel.path_hint_label.text() == ""


def test_path_ok_is_disabled_until_the_path_is_an_existing_folder(gui, tmp_path):
    instance, _outbox, _inbox = gui
    instance.ask_user_path(a_path_request(select="folder", message="Pick the dump folder"))
    panel = instance.center.interaction

    panel.path_input.setText(str(tmp_path / "no_such_folder"))
    assert not panel.path_ok_button.isEnabled()
    assert panel.path_hint_label.text() == "No such folder."

    a_file = tmp_path / "a_file.txt"
    a_file.write_text("x")
    panel.path_input.setText(str(a_file))
    assert not panel.path_ok_button.isEnabled()
    assert panel.path_hint_label.text() == "That is a file - a folder is asked for."

    panel.path_input.setText(str(tmp_path))
    assert panel.path_ok_button.isEnabled()
    assert panel.path_hint_label.text() == ""


def test_path_ok_sends_the_absolute_path_to_core(gui, tmp_path):
    instance, outbox, _inbox = gui
    request = a_path_request()
    instance.ask_user_path(request)
    panel = instance.center.interaction
    calibration = tmp_path / "unit42.csv"
    calibration.write_text("1,2,3")

    panel.path_input.setText(f"  {calibration}  ")
    panel.path_ok_button.click()

    expected = UserPathResponse(request_id=request.request_id, path=str(calibration.resolve()))
    assert expected in drain(outbox)
    assert panel.is_idle()


def test_a_relative_path_is_sent_absolute(gui, tmp_path, monkeypatch):
    """CORE would resolve a relative path against its own working directory."""
    instance, outbox, _inbox = gui
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cal").mkdir()
    request = a_path_request(select="folder")
    instance.ask_user_path(request)
    panel = instance.center.interaction

    panel.path_input.setText("cal")
    assert panel.path_ok_button.isEnabled()
    panel.path_ok_button.click()

    sent = drain(outbox)
    expected = str((tmp_path / "cal").resolve())
    assert UserPathResponse(request_id=request.request_id, path=expected) in sent
    assert Path(expected).is_absolute()


def test_return_in_the_path_field_answers_only_when_valid(gui, tmp_path):
    instance, outbox, _inbox = gui
    request = a_path_request()
    instance.ask_user_path(request)
    panel = instance.center.interaction

    panel.path_input.setText(str(tmp_path / "missing.csv"))
    panel.path_input.returnPressed.emit()
    assert drain(outbox) == []
    assert not panel.is_idle()

    calibration = tmp_path / "unit42.csv"
    calibration.write_text("1,2,3")
    panel.path_input.setText(str(calibration))
    panel.path_input.returnPressed.emit()
    expected = UserPathResponse(request_id=request.request_id, path=str(calibration.resolve()))
    assert expected in drain(outbox)


def test_browse_fills_the_path_field_from_the_file_chooser(gui, tmp_path, monkeypatch):
    instance, _outbox, _inbox = gui
    calibration = tmp_path / "unit42.csv"
    calibration.write_text("1,2,3")
    # Qt hands paths out with forward slashes.
    calls = no_real_file_dialog(monkeypatch, chosen_file=calibration.as_posix())
    instance.ask_user_path(a_path_request(select="file"))
    panel = instance.center.interaction

    panel.path_browse_button.click()

    assert calls == [("file", "")]
    assert panel.path_input.text() == str(calibration)
    assert panel.path_ok_button.isEnabled()


def test_browse_uses_the_folder_chooser_and_starts_where_the_field_points(
    gui, tmp_path, monkeypatch
):
    instance, _outbox, _inbox = gui
    start = tmp_path / "start"
    start.mkdir()
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    calls = no_real_file_dialog(monkeypatch, chosen_folder=str(chosen))
    instance.ask_user_path(a_path_request(select="folder"))
    panel = instance.center.interaction
    panel.path_input.setText(str(start))

    panel.path_browse_button.click()

    assert calls == [("folder", str(start.resolve()))]
    assert panel.path_input.text() == str(chosen)


def test_a_cancelled_chooser_leaves_the_path_field_unchanged(gui, tmp_path, monkeypatch):
    instance, outbox, _inbox = gui
    calibration = tmp_path / "unit42.csv"
    calibration.write_text("1,2,3")
    calls = no_real_file_dialog(monkeypatch, chosen_file="")
    instance.ask_user_path(a_path_request(select="file"))
    panel = instance.center.interaction
    panel.path_input.setText(str(calibration))

    panel.path_browse_button.click()

    # A file in the field: the chooser starts in the folder that holds it.
    assert calls == [("file", str(tmp_path.resolve()))]
    assert panel.path_input.text() == str(calibration)
    assert drain(outbox) == []
    assert not panel.is_idle()


def test_the_cancel_button_declines_the_path_prompt(gui):
    instance, outbox, _inbox = gui
    request = a_path_request()
    instance.ask_user_path(request)

    instance.center.interaction.path_cancel_button.click()

    assert UserPathResponse(request_id=request.request_id, path=None) in drain(outbox)
    assert instance.center.interaction.is_idle()


def test_run_finished_cancels_a_pending_path_prompt(gui):
    instance, outbox, inbox = gui
    request = a_path_request()
    instance.ask_user_path(request)

    inbox.send(RunFinished(result=ResultType.STOP))
    instance.poll_core()

    assert UserPathResponse(request_id=request.request_id, path=None) in drain(outbox)
    assert instance.center.interaction.is_idle()


def test_a_path_request_supersedes_an_unanswered_text_request(gui):
    """Three questions, one panel: the exactly-once gate spans all of them."""
    instance, outbox, _inbox = gui
    text_request = UserTextRequest(request_id=uuid4(), message="Type it")
    path_request = a_path_request(message="Pick it")

    instance.ask_user_text(text_request)
    instance.ask_user_path(path_request)

    assert UserTextResponse(request_id=text_request.request_id, text=None) in drain(outbox)
    panel = instance.center.interaction
    assert "Pick it" in instance.center.prompt_message.text()
    assert not panel._text_row.isVisibleTo(panel)
    assert panel._path_page.isVisibleTo(panel)


# --------------------------------------------------------------------------
# The report button
# --------------------------------------------------------------------------


def test_the_report_button_is_greyed_until_there_is_a_report(gui, tmp_path):
    """Greyed when the window opens; ReportReady makes it live and points it at
    the report; the next run greys it again until its own report is written."""
    from pypts.messages.core_hmi_communication import ReportReady

    instance, _outbox, inbox = gui
    button = instance.top_bar.report_button
    assert button.isEnabled() is False
    assert "No report yet" in button.toolTip()
    assert instance.report_path is None

    run_dir = tmp_path / "run_1"
    report = run_dir / "report.html"
    inbox.send(ReportReady(report_path=str(report), report_dir=str(run_dir)))
    instance.poll_core()

    assert button.isEnabled() is True
    assert instance.report_path == str(report)

    inbox.send(RunStarted(recipe_name="demo", recipe_description="d"))
    instance.poll_core()

    assert button.isEnabled() is False
    assert instance.report_path is None


def test_the_folder_button_opens_the_run_folder_once_there_is_one(
    gui, tmp_path, monkeypatch
):
    """Never greyed; the reports root first, then the folder ReportReady names."""
    from pypts.hmi.gui import gui as gui_module
    from pypts.messages.core_hmi_communication import ReportReady

    instance, _outbox, inbox = gui
    button = instance.top_bar.report_folder_button
    opened = []
    monkeypatch.setattr(
        gui_module.QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile())
    )
    reports_root = tmp_path / "reports"
    reports_root.mkdir()

    class ReportsRootOnly:
        def get_parameter(self, name):
            assert name == "paths.reports_dir"
            return str(reports_root)

    monkeypatch.setattr(gui_module, "ConfigHandler", ReportsRootOnly)
    assert button.isEnabled() is True

    button.click()

    run_dir = tmp_path / "run_1"
    run_dir.mkdir()
    inbox.send(ReportReady(report_path=str(run_dir / "report.html"), report_dir=str(run_dir)))
    instance.poll_core()
    button.click()

    assert [Path(path) for path in opened] == [reports_root, run_dir]


def test_the_report_button_opens_the_html_report(gui, tmp_path, monkeypatch):
    """After a run the button opens the report itself, not the folder holding it."""
    from pypts.hmi.gui import gui as gui_module
    from pypts.messages.core_hmi_communication import ReportReady

    instance, _outbox, inbox = gui
    run_dir = tmp_path / "run_1"
    run_dir.mkdir()
    report = run_dir / "report.html"
    report.write_text("<html></html>", encoding="utf-8")
    opened = []
    monkeypatch.setattr(
        gui_module.QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile())
    )
    inbox.send(ReportReady(report_path=str(report), report_dir=str(run_dir)))
    instance.poll_core()

    instance.top_bar.report_button.click()

    assert [Path(path) for path in opened] == [report]

# --------------------------------------------------------------------------
# The LOG OUTPUT panel
# --------------------------------------------------------------------------


def a_record(level: str, message: str, clock: str = "12:04:31") -> str:
    """One line in the shape log.LOG_FORMAT writes: time;LEVEL;process;where;message."""
    return f"2026-09-01 {clock}.123;{level};Core;core.py:handle_message;{message}"


def test_format_record_shows_level_time_and_message():
    """Level first, because that is what LogPanel colours on; date and origin dropped."""
    from pypts.hmi.gui.log_tail import format_record

    line = format_record(a_record("INFO", "Recipe 'demo' (v1.0) loaded."))

    assert line is not None
    assert line.startswith("INFO")
    assert "12:04:31" in line
    assert line.endswith("Recipe 'demo' (v1.0) loaded.")
    # Developer detail stays out of the operator's panel.
    assert "core.py" not in line
    assert "2026-09-01" not in line


def test_format_record_keeps_a_message_containing_semicolons():
    """The message is the last field, so it is split off with a maxsplit, not naively."""
    from pypts.hmi.gui.log_tail import format_record

    line = format_record(a_record("INFO", "values: a;b;c"))

    assert line is not None
    assert line.endswith("values: a;b;c")


def test_format_record_drops_records_below_the_panel_level():
    """config.ini ships TRACE, so the file carries the whole message trace."""
    from pypts.hmi.gui.log_tail import format_record

    assert format_record(a_record("TRACE", "send hmi->core LoadRecipe(...)")) is None
    # DEBUG reaches the panel, which hides it unless its DEBUG button is on.
    assert format_record(a_record("DEBUG", "HMI->CORE send: LoadRecipe(...)")) is not None
    assert format_record(a_record("WARNING", "unknown log level")) is not None
    assert format_record(a_record("ERROR", "it broke")) is not None


def test_log_tail_knows_trace_without_the_message_layer_loaded():
    """
    An unknown level is shown, not hidden - so log_tail must know TRACE itself.

    Run in a fresh interpreter: in this one the message layer has long since
    registered the name, which would hide the gap.
    """
    import subprocess
    import sys

    probe = (
        "from pypts.hmi.gui.log_tail import format_record; "
        "print(format_record('2026-10-09 10:26:25.376;TRACE;Core;queue_wrapper.py:send;"
        "send core->hmi X()'))"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )

    assert result.stdout.strip() == "None"


def test_log_tail_reads_only_what_is_new(tmp_path):
    """Each call returns the records written since the last one."""
    from pypts.hmi.gui.log_tail import LogTail

    log_file = tmp_path / "run.log"
    log_file.write_text(a_record("INFO", "first") + "\n", encoding="utf-8")

    tail = LogTail(log_file)
    tail.open()
    try:
        assert [line.endswith("first") for line in tail.new_lines()] == [True]
        assert tail.new_lines() == []

        with log_file.open("a", encoding="utf-8") as handle:
            handle.write(a_record("INFO", "second") + "\n")

        assert [line.endswith("second") for line in tail.new_lines()] == [True]
    finally:
        tail.close()


def test_log_tail_holds_back_a_torn_record(tmp_path):
    """A read can land between the write and the flush; half a record is never shown."""
    from pypts.hmi.gui.log_tail import LogTail

    log_file = tmp_path / "run.log"
    whole = a_record("INFO", "complete record")
    log_file.write_text(whole[:20], encoding="utf-8")

    tail = LogTail(log_file)
    tail.open()
    try:
        assert tail.new_lines() == []

        with log_file.open("a", encoding="utf-8") as handle:
            handle.write(whole[20:] + "\n")

        lines = tail.new_lines()
        assert len(lines) == 1
        assert lines[0].endswith("complete record")
    finally:
        tail.close()


def test_log_tail_keeps_traceback_lines_with_their_record(tmp_path):
    """A traceback is written under its record and has to travel with it."""
    from pypts.hmi.gui.log_tail import LogTail

    log_file = tmp_path / "run.log"
    log_file.write_text(
        a_record("ERROR", "it broke") + "\n"
        + "Traceback (most recent call last):" + "\n"
        + "  ValueError: nope" + "\n"
        + a_record("TRACE", "trace") + "\n"
        + "  dropped continuation" + "\n",
        encoding="utf-8",
    )

    tail = LogTail(log_file)
    tail.open()
    try:
        lines = tail.new_lines()
    finally:
        tail.close()

    assert lines[0].startswith("ERROR")
    assert lines[1] == "Traceback (most recent call last):"
    assert lines[2] == "  ValueError: nope"
    # The TRACE record was dropped, so what hangs under it goes with it.
    assert len(lines) == 3


def test_the_panel_is_filled_from_the_run_log(gui, tmp_path, monkeypatch):
    """The operator's panel shows the run, which happens in CORE, not in the GUI."""
    from pypts.hmi.gui import gui as gui_module

    instance, _outbox, _inbox = gui

    log_file = tmp_path / "run.log"
    log_file.write_text(
        a_record("INFO", "Recipe 'demo' (v1.0) loaded.") + "\n"
        + a_record("DEBUG", "HMI->CORE send: LoadRecipe(...)") + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(gui_module, "get_log_path", lambda: str(log_file))

    instance.start_log_tail()
    instance.poll_log()

    shown = instance.center.log_panel.toPlainText()
    assert "Recipe 'demo' (v1.0) loaded." in shown
    # Read, but hidden: the DEBUG button ships off.
    assert "HMI->CORE send" not in shown
    instance.center.set_log_filter({"DEBUG": True})
    assert "HMI->CORE send" in instance.center.log_panel.toPlainText()

    instance.stop_log_tail()


def test_a_gui_without_a_run_log_says_so_and_does_not_poll(gui):
    """A frontend started by hand, or a test, has no log file to follow."""
    instance, _outbox, _inbox = gui

    # The fixture's GUI was built with no path - init_logging() was never told one.
    assert instance.log_follower.session_tail is None
    assert instance.log_timer.isActive() is False
    assert "No run log to follow." in instance.center.log_panel.toPlainText()


# --------------------------------------------------------------------------
# Open Recent
# --------------------------------------------------------------------------


def a_recipe_file(tmp_path, name="wait_demo.yml"):
    path = tmp_path / name
    path.write_text("name: wait demo", encoding="utf-8")
    return path


def recent_menu_labels(instance):
    """What the submenu shows right now, rebuilt the way Qt rebuilds it."""
    instance._rebuild_recent_menu()
    return [action.text() for action in instance.window.recent_menu.actions()]


def test_a_loaded_recipe_is_remembered(gui, tmp_path):
    """The entry is written when CORE confirms the parse, not when it is chosen."""
    instance, _outbox, inbox = gui
    recipe = a_recipe_file(tmp_path)

    instance.open_recipe(str(recipe))
    load_demo_recipe(instance, inbox)

    entries = instance.recent_recipes.entries()
    assert len(entries) == 1
    assert entries[0].recipe_name == "Wait demo"
    assert entries[0].path == str(recipe.resolve())


def test_a_recipe_that_never_loaded_is_not_remembered(gui, tmp_path):
    """Chosen in the dialog, rejected by CORE: not something to offer again."""
    instance, _outbox, _inbox = gui

    instance.open_recipe(str(a_recipe_file(tmp_path, "broken.yml")))

    assert instance.recent_recipes.entries() == []


def test_the_submenu_lists_recipes_most_recent_first(gui, tmp_path):
    instance, _outbox, inbox = gui
    for name in ("first.yml", "second.yml"):
        instance.open_recipe(str(a_recipe_file(tmp_path, name)))
        load_demo_recipe(instance, inbox)

    labels = recent_menu_labels(instance)

    assert labels[0] == "second.yml"
    assert labels[1] == "first.yml"
    assert "Clear list" in labels


def test_the_full_path_is_the_tooltip(gui, tmp_path):
    """Two recipes of the same name in different folders have to be tellable apart."""
    instance, _outbox, inbox = gui
    recipe = a_recipe_file(tmp_path)
    instance.open_recipe(str(recipe))
    load_demo_recipe(instance, inbox)

    instance._rebuild_recent_menu()

    assert instance.window.recent_menu.actions()[0].toolTip() == str(recipe.resolve())


def test_opening_a_recent_recipe_asks_core_to_load_it(gui, tmp_path):
    instance, outbox, inbox = gui
    recipe = a_recipe_file(tmp_path)
    instance.open_recipe(str(recipe))
    load_demo_recipe(instance, inbox)
    drain(outbox)

    instance._rebuild_recent_menu()
    instance.window.recent_menu.actions()[0].trigger()

    sent = drain(outbox)
    assert [type(message).__name__ for message in sent] == ["LoadRecipe"]
    assert sent[0].recipe_path == str(recipe.resolve())


def test_a_recent_recipe_that_is_gone_is_reported_and_forgotten(gui, tmp_path):
    """The only place the store checks the disk: one stat, on an explicit click."""
    instance, outbox, inbox = gui
    recipe = a_recipe_file(tmp_path)
    instance.open_recipe(str(recipe))
    load_demo_recipe(instance, inbox)
    drain(outbox)
    recipe.unlink()

    instance._rebuild_recent_menu()
    instance.window.recent_menu.actions()[0].trigger()

    assert instance.recent_recipes.entries() == []
    sent = drain(outbox)
    assert [type(message).__name__ for message in sent] == ["ModuleError"]
    assert sent[0].severity is ErrorSeverity.WARNING
    assert sent[0].operation == "open_recent"


def test_clear_list_empties_the_submenu(gui, tmp_path):
    instance, _outbox, inbox = gui
    instance.open_recipe(str(a_recipe_file(tmp_path)))
    load_demo_recipe(instance, inbox)

    instance._rebuild_recent_menu()
    actions = instance.window.recent_menu.actions()
    clear_action = next(a for a in actions if a.text() == "Clear list")
    clear_action.trigger()

    assert instance.recent_recipes.entries() == []


# --------------------------------------------------------------------------
# The colour palette - one file for every colour the GUI uses
# --------------------------------------------------------------------------


def test_both_themes_define_every_token():
    """LIGHT and DARK are the same dataclass, so a token added to one exists in
    the other by construction - this pins that none is left empty."""
    from pypts.hmi.gui.palette import DARK, LIGHT, token_names

    for palette in (LIGHT, DARK):
        assert palette.verdicts, f"{palette.name} has no verdict chips"
        for token in token_names():
            value = getattr(palette, token)
            # logo_tint is None in the light theme: the artwork is already the
            # right blue there, and tinting it would be a no-op with a cost.
            if token == "logo_tint" and value is None:
                continue
            assert value, f"{palette.name}.{token} is empty"


def test_every_token_is_a_hex_colour():
    """A typo'd colour is silently ignored by Qt, so it is caught here instead."""
    import re

    from pypts.hmi.gui.palette import DARK, LIGHT, token_names

    hex_colour = re.compile(r"^#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?$")
    for palette in (LIGHT, DARK):
        for token in token_names():
            value = getattr(palette, token)
            if token == "logo_tint" and value is None:
                continue
            assert hex_colour.match(value), f"{palette.name}.{token} = {value!r}"
        for name, chip in palette.verdicts.items():
            assert hex_colour.match(chip.background), f"{palette.name} {name} background"
            assert hex_colour.match(chip.text), f"{palette.name} {name} text"


def test_every_result_type_has_a_verdict_chip_in_both_themes():
    """A new ResultType with no colour would paint as the white-on-black
    fallback in the step table and the results panel."""
    from pypts.hmi.gui.palette import DARK, LIGHT

    for palette in (LIGHT, DARK):
        for result in ResultType:
            assert result.name in palette.verdicts, f"no {palette.name} chip for {result.name}"
        for state in ("PENDING", "RUNNING"):
            assert state in palette.verdicts, f"no {palette.name} chip for {state}"


def test_the_two_themes_agree_on_which_verdicts_exist():
    """The hue is what an operator reads, so both themes must cover the same
    set - a verdict coloured in one theme and not the other is a bug waiting."""
    from pypts.hmi.gui.palette import DARK, LIGHT

    assert set(LIGHT.verdicts) == set(DARK.verdicts)


def test_the_step_table_paints_the_verdict_chip(gui):
    """The Result cell carries the chip's background, not only its text colour -
    a stylesheet ::item rule used to suppress exactly this (gui.md section 9)."""
    from PySide6.QtGui import QColor

    from pypts.hmi.gui.palette import LIGHT

    instance, _outbox, inbox = gui
    event = load_demo_recipe(instance, inbox)
    step = event.sequences[0].steps[0]

    inbox.send(
        StepFinished(
            outcome=StepOutcome(
                step_id=step.step_id, step_name=step.step_name,
                result=ResultType.PASS, error_info="",
            )
        )
    )
    instance.poll_core()

    table = instance.step_table.table
    cell = table.item(0, 2)
    expected = LIGHT.verdicts["PASS"]
    assert cell.background().color() == QColor(expected.background)
    assert cell.foreground().color() == QColor(expected.text)


def test_no_colour_literal_lives_outside_the_palette():
    """The whole point of palette.py: one file to edit. A hex anywhere else in
    hmi/gui/ means the next colour change misses it."""
    import re
    from pathlib import Path

    gui_package = Path(__file__).parents[2] / "src" / "pypts" / "hmi" / "gui"
    offenders = {}
    for source in gui_package.glob("*.py"):
        if source.name == "palette.py":
            continue
        found = re.findall(r"#[0-9a-fA-F]{3,8}\b", source.read_text(encoding="utf-8"))
        if found:
            offenders[source.name] = sorted(set(found))

    assert not offenders, f"colour literals outside palette.py: {offenders}"


def test_the_window_title_names_the_loaded_recipe(gui):
    """Several bench windows are often open at once, and the taskbar shows only the title."""
    instance, _outbox, inbox = gui
    assert instance.window.windowTitle() == "pyPTS"

    load_demo_recipe(instance, inbox)

    assert instance.window.windowTitle() == "pyPTS: Wait demo"


def test_open_recipe_and_start_starts_the_main_sequence_once_it_has_loaded(gui):
    from pypts.messages.core_hmi_communication import LoadRecipe, StartSequence

    instance, outbox, inbox = gui

    instance.open_recipe_and_start("bench.yml")
    assert drain(outbox) == [LoadRecipe("bench.yml")]

    load_demo_recipe(instance, inbox)

    assert drain(outbox) == [StartSequence("Main")]


def test_open_recipe_and_start_starts_the_sequence_it_names(gui):
    from pypts.messages.core_hmi_communication import StartSequence

    instance, outbox, inbox = gui

    instance.open_recipe_and_start("bench.yml", "Extra")
    drain(outbox)
    load_demo_recipe(instance, inbox)

    assert drain(outbox) == [StartSequence("Extra")]
    assert instance.step_table.table.item(0, 0).text() == "Only wait"


def test_open_recipe_and_start_refuses_a_sequence_the_recipe_does_not_have(gui):
    from pypts.messages.common_messages import ModuleError
    from pypts.messages.core_hmi_communication import StartSequence

    instance, outbox, inbox = gui

    instance.open_recipe_and_start("bench.yml", "Nope")
    drain(outbox)
    load_demo_recipe(instance, inbox)

    sent = drain(outbox)
    assert not [message for message in sent if isinstance(message, StartSequence)]
    errors = [message for message in sent if isinstance(message, ModuleError)]
    assert len(errors) == 1
    assert "Nope" in errors[0].message


def test_another_open_cancels_a_pending_start(gui):
    from pypts.messages.core_hmi_communication import StartSequence

    instance, outbox, inbox = gui

    instance.open_recipe_and_start("bench.yml")
    instance.open_recipe("other.yml")
    drain(outbox)
    load_demo_recipe(instance, inbox)

    assert not [message for message in drain(outbox) if isinstance(message, StartSequence)]


def test_a_start_happens_once_not_on_every_later_load(gui):
    from pypts.messages.core_hmi_communication import StartSequence

    instance, outbox, inbox = gui

    instance.open_recipe_and_start("bench.yml")
    load_demo_recipe(instance, inbox)
    drain(outbox)
    load_demo_recipe(instance, inbox)

    assert not [message for message in drain(outbox) if isinstance(message, StartSequence)]


def test_the_file_menu_cannot_open_a_recipe_during_a_run(inbox_run_started):
    """The toolbar button is not the only way in: File -> Open Recipe and
    File -> Open Recent would repaint the step table under the running sequence."""
    instance, _outbox, _inbox = inbox_run_started

    assert instance.window.open_recipe_action.isEnabled() is False
    assert instance.window.recent_menu.menuAction().isEnabled() is False


def test_the_file_menu_can_open_a_recipe_again_when_the_run_finishes(inbox_run_started):
    instance, _outbox, inbox = inbox_run_started

    inbox.send(RunFinished(result=ResultType.PASS, outcomes=()))
    instance.poll_core()

    assert instance.window.open_recipe_action.isEnabled() is True
    assert instance.window.recent_menu.menuAction().isEnabled() is True


@pytest.fixture
def inbox_run_started(gui):
    instance, outbox, inbox = gui
    inbox.send(RunStarted(recipe_name="demo", recipe_description="d"))
    instance.poll_core()
    return instance, outbox, inbox


def test_switching_theme_repaints_the_verdicts(gui):
    """The chips are set per item, so no stylesheet can restyle them: the step
    table has to repaint them itself or the run keeps the old theme's colours."""
    from PySide6.QtGui import QColor

    from pypts.hmi.gui.palette import DARK

    instance, _outbox, inbox = gui
    event = load_demo_recipe(instance, inbox)
    step = event.sequences[0].steps[0]
    inbox.send(
        StepFinished(
            outcome=StepOutcome(
                step_id=step.step_id, step_name=step.step_name,
                result=ResultType.FAIL, error_info="it broke",
            )
        )
    )
    instance.poll_core()

    instance._apply_theme(True)

    cell = instance.step_table.table.item(0, 2)
    assert cell.background().color() == QColor(DARK.verdicts["FAIL"].background)
    assert cell.foreground().color() == QColor(DARK.verdicts["FAIL"].text)
    # The tooltip survives the repaint - it carries the failure text.
    assert cell.toolTip() == "it broke"


def a_measured_outcome(step_id=None, result=ResultType.PASS):
    from uuid import uuid4

    return StepOutcome(
        step_id=step_id or uuid4(),
        step_name="Measure voltage",
        result=result,
        inputs=(("channel", "1"),),
        outputs=(("voltage", "12.1"),),
        expectations=(("voltage", "range 11 .. 13"),),
    )


def test_a_passing_rows_tooltip_lists_its_values(gui):
    """M-3: a PASS row says what was measured, not only a FAIL row."""
    instance, _outbox, inbox = gui
    event = load_demo_recipe(instance, inbox)
    step = event.sequences[0].steps[0]

    inbox.send(StepFinished(outcome=a_measured_outcome(step.step_id)))
    instance.poll_core()

    tooltip = instance.step_table.table.item(0, 2).toolTip()
    assert tooltip == "inputs: channel = 1\noutputs: voltage = 12.1 (range 11 .. 13)"


def test_pending_rows_are_repainted_too(gui):
    """A theme switch before a run must not leave the Pending column behind."""
    from PySide6.QtGui import QColor

    from pypts.hmi.gui.palette import DARK

    instance, _outbox, inbox = gui
    load_demo_recipe(instance, inbox)

    instance._apply_theme(True)

    cell = instance.step_table.table.item(0, 2)
    assert cell.text() == "Pending"
    assert cell.background().color() == QColor(DARK.verdicts["PENDING"].background)


def test_the_log_panel_redraws_its_backlog_on_a_theme_change(gui):
    """Lines already on screen keep the QTextCharFormat they were written with,
    so without a redraw the whole backlog stays in the old theme's grey."""
    instance, _outbox, _inbox = gui
    panel = instance.center.log_panel
    panel.append_line("INFO      12:04:31  Recipe loaded.")
    panel.append_line("plain continuation line")

    instance._apply_theme(True)

    # Same text, redrawn - not cleared, not duplicated.
    shown = panel.toPlainText()
    assert shown.count("Recipe loaded.") == 1
    assert "plain continuation line" in shown


# --------------------------------------------------------------------------
# Top bar descriptions
# --------------------------------------------------------------------------


def test_every_top_bar_control_describes_itself(gui):
    """Tooltip and the accessible pair, on every control."""
    instance, _outbox, _inbox = gui
    top = instance.top_bar

    controls = (
        top.open_button,
        top.unload_button,
        top.preview_button,
        top.start_button,
        top.pause_button,
        top.stop_button,
        top.report_button,
        top.report_folder_button,
    )
    for control in controls:
        assert control.toolTip() != ""
        assert control.accessibleName() != ""
        assert control.accessibleDescription() != ""


def test_a_disabled_control_says_why_it_is_disabled(gui):
    """The greyed button nobody can explain is the one that gets filed as a bug."""
    instance, _outbox, _inbox = gui
    top = instance.top_bar

    assert top.start_button.isEnabled() is False
    assert "Open a recipe first" in top.start_button.toolTip()
    assert "Nothing is running" in top.stop_button.toolTip()


def test_loading_a_recipe_rewrites_the_start_description(gui, inbox_recipe_loaded):
    instance, _outbox, _inbox = inbox_recipe_loaded

    assert instance.top_bar.start_button.isEnabled() is True
    assert "Run the recipe from its first step" in instance.top_bar.start_button.toolTip()


@pytest.fixture
def inbox_recipe_loaded(gui):
    instance, outbox, inbox = gui
    load_demo_recipe(instance, inbox)
    return instance, outbox, inbox


def test_during_a_run_open_says_it_must_wait(gui, inbox_run_started):
    instance, _outbox, _inbox = inbox_run_started

    assert "stop the run first" in instance.top_bar.open_button.toolTip()
    assert "A run is already in progress" in instance.top_bar.start_button.toolTip()


# --------------------------------------------------------------------------
# Pause and Resume (gui.md section 13)
# --------------------------------------------------------------------------


def test_clicking_pause_asks_the_engine_and_says_it_is_pausing(gui, inbox_run_started):
    """The hold begins only when the current step ends, so the window has to
    say something is coming - and Start already resumes, which is also how a
    pause that has not begun is cancelled."""
    instance, outbox, _inbox = inbox_run_started
    top = instance.top_bar
    drain(outbox)
    assert top.pause_button.isEnabled() is True
    assert top.start_button.isEnabled() is False
    assert "current step has finished" in top.pause_button.toolTip()

    top.pause_button.click()

    assert PauseSequence() in drain(outbox)
    assert top.pause_button.isEnabled() is False
    assert top.start_button.isEnabled() is True
    assert top.start_button.accessibleName() == "Resume"
    assert "Continue the run" in top.start_button.toolTip()
    assert "Start resumes it" in top.pause_button.toolTip()
    assert instance.window.recipe_label.text() == "Pausing after the current step..."
    assert instance.status_label.text() == "Status: Pausing"


def test_run_paused_names_the_step_the_run_is_held_before(gui, inbox_run_started):
    instance, _outbox, inbox = inbox_run_started
    instance.top_bar.pause_button.click()

    inbox.send(RunPaused(step_name="measure", position=4, total=10))
    instance.poll_core()

    assert instance.window.recipe_label.text() == "Paused before step 4/10 'measure'"
    assert instance.status_label.text() == "Status: Paused"
    assert instance.top_bar.pause_button.isEnabled() is False
    assert instance.top_bar.start_button.accessibleName() == "Resume"


def test_clicking_start_while_paused_resumes_and_shows_the_run_moving(gui, inbox_run_started):
    """Resume does not wait for a confirmation before the label changes: a
    cancelled pause that never began gets no RunResumed at all."""
    instance, outbox, inbox = inbox_run_started
    top = instance.top_bar
    top.pause_button.click()
    inbox.send(RunPaused(step_name="measure", position=4, total=10))
    instance.poll_core()
    drain(outbox)

    top.start_button.click()

    # Resume, never a second StartSequence.
    assert drain(outbox) == [ResumeSequence()]
    assert top.pause_button.isEnabled() is True
    assert top.start_button.isEnabled() is False
    assert top.start_button.accessibleName() == "Start"
    assert instance.window.recipe_label.text() == "Running demo..."
    assert instance.status_label.text() == "Status: Running"


def test_run_resumed_puts_the_running_label_and_the_pause_button_back(gui, inbox_run_started):
    """A RunPaused that crosses a Resume click leaves "Paused..." showing; the
    RunResumed the engine sends for that hold is what corrects it."""
    instance, _outbox, inbox = inbox_run_started
    instance.top_bar.pause_button.click()
    instance.top_bar.start_button.click()
    inbox.send(RunPaused(step_name="measure", position=4, total=10))
    instance.poll_core()

    inbox.send(RunResumed())
    instance.poll_core()

    assert instance.window.recipe_label.text() == "Running demo..."
    assert instance.top_bar.pause_button.isEnabled() is True
    assert instance.top_bar.start_button.isEnabled() is False


def test_a_finished_run_forgets_it_was_paused(gui, inbox_run_started):
    """A pause that lapsed gets no RunPaused - only the RunFinished."""
    instance, _outbox, inbox = inbox_run_started
    instance.top_bar.pause_button.click()

    inbox.send(RunFinished(result=ResultType.PASS, outcomes=()))
    instance.poll_core()

    top = instance.top_bar
    assert instance._run_state.paused is False
    assert top.pause_button.isEnabled() is False
    assert top.start_button.isEnabled() is True
    assert top.start_button.accessibleName() == "Start"
    assert instance.window.recipe_label.text() == "Done - demo"


def an_outcome(result):
    return StepOutcome(step_id=uuid4(), step_name="step", result=result)


def test_a_finished_run_leaves_its_summary_above_the_table(gui, inbox_run_started):
    instance, _outbox, inbox = inbox_run_started
    outcomes = (
        an_outcome(ResultType.PASS),
        an_outcome(ResultType.PASS),
        an_outcome(ResultType.FAIL),
        an_outcome(ResultType.SKIP),
    )

    inbox.send(RunFinished(result=ResultType.FAIL, outcomes=outcomes))
    instance.poll_core()

    assert instance.window.recipe_label.text() == "Done - demo"
    assert instance.status_label.text() == "Status: Finished"


def test_a_run_stopped_while_paused_shows_its_summary_not_running(gui, inbox_run_started):
    """Stop during a hold sends RunResumed, then RunFinished(STOP); the label
    must end on the summary, not on the "Running..." the RunResumed put back."""
    instance, _outbox, inbox = inbox_run_started
    instance.top_bar.pause_button.click()
    inbox.send(RunPaused(step_name="measure", position=2, total=3))
    inbox.send(RunResumed())
    inbox.send(RunFinished(result=ResultType.STOP, outcomes=(an_outcome(ResultType.PASS),)))
    instance.poll_core()

    assert instance.window.recipe_label.text() == "Stopped - demo"
    assert instance.status_label.text() == "Status: Stopped"


def test_the_report_status_line_does_not_hide_the_run_state(gui, inbox_run_started):
    """CORE sends "Report generated: <path>" and then ReportReady, right after
    RunFinished; the status bar goes back to how the run ended."""
    from pypts.messages.core_hmi_communication import ReportReady

    instance, _outbox, inbox = inbox_run_started
    inbox.send(RunFinished(result=ResultType.PASS, outcomes=(an_outcome(ResultType.PASS),)))
    inbox.send(StatusChanged(text="Report generated: C:/r/report.html"))
    inbox.send(ReportReady(report_path="C:/r/report.html", report_dir="C:/r"))
    instance.poll_core()

    assert instance.status_label.text() == "Status: Finished"
    assert instance.window.recipe_label.text() == "Done - demo"


def test_a_new_run_starts_unpaused(gui, inbox_run_started):
    instance, outbox, inbox = inbox_run_started
    instance.top_bar.pause_button.click()
    inbox.send(RunPaused(step_name="measure", position=4, total=10))
    instance.poll_core()

    inbox.send(RunStarted(recipe_name="second", recipe_description="d"))
    instance.poll_core()
    drain(outbox)

    assert instance.top_bar.pause_button.accessibleName() == "Pause"
    assert instance.window.recipe_label.text() == "Running second..."
    # Unpaused for real: the next click pauses rather than resumes.
    instance.top_bar.pause_button.click()
    assert drain(outbox) == [PauseSequence()]


def test_stop_still_works_while_the_run_is_pausing(gui, inbox_run_started):
    instance, outbox, _inbox = inbox_run_started
    instance.top_bar.pause_button.click()
    drain(outbox)

    assert instance.top_bar.stop_button.isEnabled() is True
    instance.top_bar.stop_button.click()

    assert drain(outbox) == [StopSequence()]


def test_a_prompt_stays_answerable_while_the_run_is_pausing(gui, inbox_run_started):
    """The step running when Pause is pressed may be this very question, and
    the hold cannot begin until it is answered - so nothing may block it."""
    from PySide6.QtCore import Qt

    instance, outbox, _inbox = inbox_run_started
    instance.top_bar.pause_button.click()
    request = UserPromptRequest(request_id=uuid4(), message="Connect the DUT", options=("ok",))

    instance.ask_user(request)

    interaction = instance.center.interaction
    for row in (interaction._button_row, interaction._text_row, interaction._path_page):
        assert not row.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    for button in instance.center.option_buttons:
        assert not button.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    drain(outbox)
    instance.center.option_buttons[0].click()
    assert drain(outbox) == [UserPromptResponse(request_id=request.request_id, choice="ok")]


def test_the_toolbar_answers_tooltips_for_disabled_buttons(gui, qapp):
    """Qt gives a disabled widget no mouse events, so the toolbar answers instead."""
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QHelpEvent

    instance, _outbox, _inbox = gui
    top = instance.top_bar
    assert top.start_button.isEnabled() is False

    # Widgets in an unshown window have no laid-out geometry, and childAt()
    # needs real coordinates.
    instance.window.show()
    qapp.processEvents()
    centre = top.start_button.mapTo(top, top.start_button.rect().center())

    # tooltip_at() is the branch worth asserting: event() cannot be, because the
    # base QWidget accepts a ToolTip event either way.
    assert "Open a recipe first" in top.tooltip_at(centre)

    # Nothing to say there: no text, so event() falls through to the base class.
    top.start_button.setToolTip("")
    assert top.tooltip_at(centre) == ""

    # And the handler itself runs without raising on a real event.
    top.setToolTip("")
    top.event(QHelpEvent(QEvent.Type.ToolTip, centre, top.mapToGlobal(centre)))


# --- The step table's YAML click panel ----------------------------------------
#
# What the operator gets between runs: a click on a step's name or description,
# and the whole sequence that step is in beside the pointer, the step picked out.
# The sources themselves are the recipe layer's (step_source.py, covered in
# test_recipe.py); these tests own the wiring, the idle gate, the gesture, the
# row highlight and the theme.


A_FRAGMENT = "steptype: Wait\nstep_name: First wait\nwait_time: '0.01'"

#: A sequence document long enough to scroll, its second step on lines 40-42.
A_LONG_SEQUENCE = "\n".join(
    ["sequence_name: Main", "steps:"]
    + [f"  # filler {n}" for n in range(38)]
    + ["  - steptype: Wait", "    step_name: Deep step", "    wait_time: '0'"]
    + [f"  # tail {n}" for n in range(60)]
)


def a_source(text=A_FRAGMENT, first_line=0, last_line=2):
    from pypts.recipe.step_source import StepSource

    return StepSource(text=text, first_line=first_line, last_line=last_line)


def a_table_with_yaml(qapp):
    """A step table filled from a sequence, every row carrying a source."""
    from pypts.hmi.gui.step_table import StepTableContent

    content = StepTableContent()
    sequence = a_recipe_loaded().sequences[0]
    sources = tuple(
        a_source(f"{A_FRAGMENT}\n# row {row}", 0, 2) for row in range(len(sequence.steps))
    )
    content.show_sequence(sequence, sources)
    return content, sources


def band_lines(popup):
    """The block numbers the panel's step band covers."""
    return sorted({s.cursor.blockNumber() for s in popup.text_view.extraSelections()})


def test_each_row_carries_its_own_source(qapp):
    from pypts.hmi.gui.step_table import _YAML_ROLE

    content, sources = a_table_with_yaml(qapp)

    stored = [
        content.table.item(row, 0).data(_YAML_ROLE)
        for row in range(content.table.rowCount())
    ]
    assert stored == list(sources)


def test_a_sequence_without_sources_still_fills_the_table(qapp):
    """A recipe the GUI could not read back off disk costs the panel, not the
    table - show_sequence's second argument is optional on purpose."""
    from pypts.hmi.gui.step_table import _YAML_ROLE, StepTableContent

    content = StepTableContent()
    content.show_sequence(a_recipe_loaded().sequences[0])

    assert content.table.rowCount() == 2
    assert content.table.item(0, 0).data(_YAML_ROLE) is None

    content.open_yaml_popup(0)
    assert content.yaml_popup.isVisible() is False


def test_clicking_a_row_shows_its_sequence_with_the_step_picked_out(qapp):
    content, sources = a_table_with_yaml(qapp)

    content.open_yaml_popup(1)

    assert content.yaml_popup.isVisible() is True
    assert content.yaml_popup.text_view.toPlainText() == sources[1].text
    assert band_lines(content.yaml_popup) == [0, 1, 2]
    content.hide_yaml_popup()


def test_with_the_click_panel_off_a_click_selects_the_row_instead(qapp):
    """Recipe Editor v2 shows the YAML beside the table: a click highlights the
    row and says which, and the panel stays shut. pypts never turns it off."""
    content, _sources = a_table_with_yaml(qapp)
    clicked: list[int] = []
    content.row_clicked.connect(clicked.append)
    content.set_click_panel_enabled(False)

    content._clicked_cell(1, 0)

    assert content.yaml_popup.isVisible() is False
    assert clicked == [1]
    assert content._active_row == 1


def test_the_result_column_can_be_hidden_and_pypts_shows_it(qapp):
    content, _sources = a_table_with_yaml(qapp)
    assert not content.table.isColumnHidden(2)
    content.set_result_column_visible(False)
    assert content.table.isColumnHidden(2)


def test_a_tool_can_add_entries_to_the_right_click_menu(qapp):
    content, _sources = a_table_with_yaml(qapp)
    seen: list[int] = []

    def extend(menu, row):
        seen.append(row)
        menu.addAction("Tool entry")

    content.context_menu_extender = extend
    menu = content._build_context_menu(1)
    assert seen == [1]
    assert "Tool entry" in [action.text() for action in menu.actions()]


def test_a_click_anywhere_on_a_row_asks_for_the_step_and_never_opens_the_panel(qapp):
    """Name, description or Result: a click shows the step on the right
    (gui.md §19), and closes the panel if it was open."""
    content, _sources = a_table_with_yaml(qapp)
    asked: list = []
    content.step_clicked.connect(asked.append)
    content.open_yaml_popup(0)

    content._clicked_cell(0, 1)
    assert content.yaml_popup.isVisible() is False
    content._clicked_cell(0, 2)
    content._clicked_cell(1, 0)

    assert content.yaml_popup.isVisible() is False
    first, second = content._row_step_id(0), content._row_step_id(1)
    assert asked == [first, first, second]


def test_resting_on_a_name_or_description_starts_the_half_second_rest(qapp):
    from pypts.hmi.gui.step_table import HOVER_DELAY_MS

    content, _sources = a_table_with_yaml(qapp)
    assert HOVER_DELAY_MS == 500
    assert content.table.hasMouseTracking()

    content._entered_cell(0, 0)
    assert content._hover_timer.isActive()
    assert content._hover_timer.interval() == HOVER_DELAY_MS
    assert content._hover_row == 0

    content._entered_cell(0, 2)
    assert not content._hover_timer.isActive(), "the Result has its own tooltip"

    content._entered_cell(1, 1)
    assert content._hover_row == 1
    content._clicked_cell(1, 1)
    assert not content._hover_timer.isActive(), "a click cancels the rest"


def test_the_rest_opens_the_panel_only_if_the_pointer_is_still_there(qapp, monkeypatch):
    from PySide6.QtCore import QRect

    content, sources = a_table_with_yaml(qapp)

    monkeypatch.setattr(content, "_row_rect", lambda _row: QRect())
    content._entered_cell(1, 0)
    content._hover_rested()
    assert content.yaml_popup.isVisible() is False, "the pointer left the row"

    monkeypatch.setattr(content, "_row_rect", lambda _row: QRect(-100000, -100000, 200000, 200000))
    content._entered_cell(1, 0)
    content._hover_rested()
    assert content.yaml_popup.isVisible() is True
    assert content.yaml_popup.text_view.toPlainText() == sources[1].text
    assert content._active_row == 1
    content.hide_yaml_popup()


def test_no_rest_in_engineering_mode_or_with_the_panel_off(qapp):
    content, _sources = a_table_with_yaml(qapp)

    content.set_click_panel_enabled(False)
    content._entered_cell(0, 0)
    assert not content._hover_timer.isActive()

    content.set_click_panel_enabled(True)
    content.set_engineering_mode(True)
    content._entered_cell(0, 0)
    assert not content._hover_timer.isActive()


def test_a_group_name_still_folds_and_asks_for_nothing(qapp):
    content, _sequence = a_folding_table(qapp)
    asked: list = []
    content.step_clicked.connect(asked.append)

    content._clicked_cell(1, 0)

    assert content.is_expanded(1) is True
    assert asked == []


def test_the_table_goes_grey_for_a_run_and_the_chips_keep_their_colours(qapp):
    content, _sources = a_table_with_yaml(qapp)
    chip_before = content.table.item(0, 2).background().color().name()

    content.set_running(True)
    assert content.table.property("running") is True
    assert content.table.item(0, 2).background().color().name() == chip_before

    content.set_running(False)
    assert content.table.property("running") is False


def test_both_themes_style_the_running_table_grey():
    from pypts.hmi.gui.palette import get_palette
    from pypts.hmi.gui.styles import get_stylesheet

    for dark in (False, True):
        qss = get_stylesheet(dark)
        palette = get_palette(dark)
        rule = qss.split('QTableWidget#stepTable[running="true"]', 1)[1].split("}", 1)[0]
        assert palette.table_background_running in rule
        assert palette.row_alternate_running in rule


def test_nothing_opens_without_a_click(qapp):
    """Moving the pointer over the table shows nothing: the panel opens on a
    click, never on a crossing."""
    from PySide6.QtCore import QPoint

    content, _sources = a_table_with_yaml(qapp)

    content.pointer_moved_to(QPoint(5, 5))

    assert content.yaml_popup.isVisible() is False


def test_the_clicked_row_is_highlighted_and_the_verdict_chip_is_not(qapp):
    """The row goes the row-number column's blue - but only the two prose
    cells, so a PASS chip keeps the colour the palette gave it."""
    from pypts.hmi.gui.palette import get_palette

    content, _sources = a_table_with_yaml(qapp)
    chip_before = content.table.item(0, 2).background().color().name()

    content.open_yaml_popup(0)

    tint = get_palette(False).header_background.lower()
    assert content.table.item(0, 0).background().color().name().lower() == tint
    assert content.table.item(0, 1).background().color().name().lower() == tint
    assert content.table.item(0, 2).background().color().name() == chip_before
    content.hide_yaml_popup()


def shown_table_with_yaml(qapp):
    """A table on screen, so its cells have global geometry, row 0 clicked."""
    content, sources = a_table_with_yaml(qapp)
    content.resize(600, 300)
    content.show()
    qapp.processEvents()
    content.open_yaml_popup(0)
    return content, sources


def global_centre_of(content, row, column):
    item = content.table.item(row, column)
    cell = content.table.visualItemRect(item)
    return content.table.viewport().mapToGlobal(cell.center())


def test_the_panel_stays_while_the_pointer_is_on_the_clicked_row(qapp):
    """Name to description is still the same field: one step, one panel."""
    content, _sources = shown_table_with_yaml(qapp)

    content.pointer_moved_to(global_centre_of(content, 0, 1))

    assert content.yaml_popup.isVisible() is True
    content.hide()
    content.hide_yaml_popup()


def test_the_panel_stays_while_the_pointer_is_on_the_panel(qapp):
    """Moving onto the panel is how its text gets scrolled with the wheel."""
    content, _sources = shown_table_with_yaml(qapp)

    content.pointer_moved_to(content.yaml_popup.frameGeometry().center())

    assert content.yaml_popup.isVisible() is True
    content.hide()
    content.hide_yaml_popup()


def test_moving_to_another_row_hides_the_panel_and_the_highlight(qapp):
    """Reading down the table does not drag the panel along."""
    from PySide6.QtCore import Qt

    content, _sources = shown_table_with_yaml(qapp)
    far_away = content.yaml_popup.frameGeometry().bottomRight()
    far_away.setX(far_away.x() + 500)
    far_away.setY(far_away.y() + 500)

    content.pointer_moved_to(far_away)

    assert content.yaml_popup.isVisible() is False
    assert content._active_row == -1
    assert content.table.item(0, 0).background().style() == Qt.BrushStyle.NoBrush
    content.hide()


def test_hiding_the_panel_drops_the_highlight_and_stops_watching(qapp):
    """A tint left behind would mark a row for no reason once the panel is gone."""
    from PySide6.QtCore import Qt

    content, _sources = a_table_with_yaml(qapp)
    content.open_yaml_popup(0)
    assert content._active_row == 0
    assert content._pointer_timer.isActive() is True

    content.hide_yaml_popup()

    assert content._active_row == -1
    assert content._pointer_timer.isActive() is False
    assert content.table.item(0, 0).background().style() == Qt.BrushStyle.NoBrush


def test_the_panel_opens_while_a_recipe_runs(qapp):
    """The start of a run closes an open panel - every row is reset - but a
    click during the run opens it, highlight and all."""
    content, _sources = a_table_with_yaml(qapp)
    content.open_yaml_popup(0)
    assert content.yaml_popup.isVisible() is True

    content.set_running(True)
    assert content.yaml_popup.isVisible() is False

    content.open_yaml_popup(1)
    assert content.yaml_popup.isVisible() is True
    assert content._active_row == 1
    content.hide_yaml_popup()


def test_a_verdict_arriving_keeps_the_panel_and_its_highlight(qapp):
    """A run writes the Result column only; the clicked row stays marked."""
    from PySide6.QtCore import Qt

    content, _sources = a_table_with_yaml(qapp)
    content.set_running(True)
    content.open_yaml_popup(0)
    step_id = content._row_step_id(0)

    content.mark_running(StepStarted(step_id=step_id, step_name="x"))
    content.show_outcome(StepOutcome(step_id=step_id, step_name="x", result=ResultType.PASS))

    assert content.yaml_popup.isVisible() is True
    assert content._active_row == 0
    assert content.table.item(0, 0).background().style() != Qt.BrushStyle.NoBrush
    content.hide_yaml_popup()


def test_a_long_sequence_scrolls_to_the_clicked_step(qapp):
    """A whole sequence is taller than the panel may be: it scrolls, and opens
    with the clicked step in view rather than at the top of the document."""
    from PySide6.QtGui import QGuiApplication

    from pypts.hmi.gui.step_yaml_popup import _CONTEXT_LINES, StepYamlPopup

    popup = StepYamlPopup()
    area = QGuiApplication.primaryScreen().availableGeometry()
    popup.show_for(A_LONG_SEQUENCE, 40, 42, area.left() + 20, area.top() + 20)

    assert popup.text_view.toPlainText() == A_LONG_SEQUENCE
    assert popup.height() <= area.height()
    assert band_lines(popup) == [40, 41, 42]
    bar = popup.text_view.verticalScrollBar()
    if bar.maximum() > 0:
        assert bar.value() == min(40 - _CONTEXT_LINES, bar.maximum())
    popup.hide()


def test_a_whole_sequence_shows_with_nothing_picked_out_from_the_top(qapp):
    """A call's row shows the sequence it calls: no band, and the top of it."""
    from pypts.hmi.gui.step_yaml_popup import StepYamlPopup

    popup = StepYamlPopup()
    popup.show_for(A_LONG_SEQUENCE, -1, -1, 20, 20)

    assert popup.isVisible() is True
    assert popup.text_view.extraSelections() == []
    assert popup.text_view.verticalScrollBar().value() == 0
    popup.hide()


def test_an_empty_text_shows_nothing(qapp):
    from pypts.hmi.gui.step_yaml_popup import StepYamlPopup

    popup = StepYamlPopup()
    popup.show_for("   \n  ", 0, 0, 10, 10)

    assert popup.isVisible() is False


def test_switching_theme_recolours_the_yaml_and_the_step_band(qapp):
    """Syntax colours and the band are per-character and per-line formats, which
    no stylesheet can reach - the same contract the log panel's backlog has."""
    from pypts.hmi.gui.palette import DARK, LIGHT
    from pypts.hmi.gui.step_yaml_popup import StepYamlPopup

    popup = StepYamlPopup()
    popup.show_for(A_FRAGMENT, 1, 1, 10, 10)

    def key_colour():
        # Every step held in a local: a highlighter's formats hang off the
        # block's layout, and reading through a chain of temporaries lets
        # PySide free the QTextCharFormat before the colour is read off it.
        block = popup.text_view.document().firstBlock()
        layout = block.layout()
        ranges = layout.formats()
        return ranges[0].format.foreground().color().name()

    def band_colour():
        selection = popup.text_view.extraSelections()[0]
        return selection.format.background().color().name()

    assert key_colour().lower() == LIGHT.yaml_key.lower()
    assert band_colour().lower() == LIGHT.yaml_step_highlight.lower()

    popup.set_dark(True)
    assert key_colour().lower() == DARK.yaml_key.lower()
    assert band_colour().lower() == DARK.yaml_step_highlight.lower()
    popup.hide()


def test_the_step_table_carries_the_theme_into_the_panel(qapp):
    content, _sources = a_table_with_yaml(qapp)

    content.set_dark(True)

    assert content.yaml_popup._dark is True


def test_the_gui_reads_the_recipe_back_for_the_click_panel(gui, tmp_path, monkeypatch):
    """The assembler's half: the path it asked CORE to open is the path it
    reads the sources from, once, when the recipe loads."""
    from pypts.hmi.gui import gui as gui_module
    from pypts.hmi.gui.step_table import _YAML_ROLE

    asked = []
    first = a_source("sequence_name: Main\nsteps: []", 1, 1)

    def fake_sources(path):
        asked.append(path)
        return {"Main": (first, a_source())}

    monkeypatch.setattr(gui_module.step_source, "step_sources_by_sequence", fake_sources)

    instance, _outbox, inbox = gui
    instance._requested_recipe_path = str(tmp_path / "demo.yml")
    load_demo_recipe(instance, inbox)

    assert asked == [str(tmp_path / "demo.yml")]
    table = instance.step_table.table
    assert table.item(0, 0).data(_YAML_ROLE) == first


def test_the_preview_button_is_greyed_until_a_recipe_can_be_shown(gui):
    instance, _outbox, _inbox = gui
    button = instance.top_bar.preview_button

    assert button.isEnabled() is False
    assert "Open a recipe first" in button.toolTip()

    instance.top_bar.set_preview_available(True)

    assert button.isEnabled() is True
    assert "Click anywhere outside it to close it" in button.toolTip()


def test_the_preview_button_shows_the_whole_recipe_in_a_popup(gui, tmp_path, monkeypatch):
    """The whole file, as written, in a Qt.Popup window - which Qt itself closes
    on a click outside it, so nothing in pypts has to watch for that click."""
    from PySide6.QtCore import Qt

    from pypts.hmi.gui import gui as gui_module

    recipe_text = "name: Wait demo\nversion: 0.2\n---\nsequence_name: Main\nsteps: []\n"
    monkeypatch.setattr(gui_module.step_source, "step_sources_by_sequence", lambda path: {})
    monkeypatch.setattr(gui_module.step_source, "recipe_file_text", lambda path: recipe_text)

    instance, _outbox, inbox = gui
    instance._requested_recipe_path = str(tmp_path / "demo.yml")
    load_demo_recipe(instance, inbox)
    assert instance.top_bar.preview_button.isEnabled() is True

    instance.top_bar.preview_button.click()

    preview = instance.recipe_preview
    assert preview.isVisible() is True
    assert preview.text_view.toPlainText() == recipe_text
    assert preview.text_view.extraSelections() == []
    assert preview.windowType() == Qt.WindowType.Popup
    preview.hide()


def test_a_recipe_that_cannot_be_read_back_has_no_preview(gui, tmp_path, monkeypatch):
    from pypts.hmi.gui import gui as gui_module

    monkeypatch.setattr(gui_module.step_source, "step_sources_by_sequence", lambda path: {})
    monkeypatch.setattr(gui_module.step_source, "recipe_file_text", lambda path: "")

    instance, _outbox, inbox = gui
    instance._requested_recipe_path = str(tmp_path / "demo.yml")
    load_demo_recipe(instance, inbox)

    assert instance.top_bar.preview_button.isEnabled() is False
    instance.show_recipe_preview()
    assert instance.recipe_preview.isVisible() is False


def test_the_theme_reaches_the_recipe_preview(gui):
    instance, _outbox, _inbox = gui

    instance._apply_theme(True)

    assert instance.recipe_preview._dark is True


def test_a_run_turns_the_hover_panel_off_and_the_end_of_it_back_on(gui):
    instance, _outbox, inbox = gui
    load_demo_recipe(instance, inbox)
    assert instance.step_table._running is False

    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description=""))
    instance.poll_core()
    assert instance.step_table._running is True

    inbox.send(RunFinished(result=ResultType.PASS, outcomes=()))
    instance.poll_core()
    assert instance.step_table._running is False


# --- Folding groups in the step table -----------------------------------------
#
# A row that stands for a called sequence folds the rows under it away. The rows
# are only hidden, never removed, so everything keyed by step id keeps working.


def a_nested_sequence():
    """Main: a step, a group holding a step and a nested group, then a step.

    Rows, depth-first as Sequence.to_summary() sends them:
        0 Warm up          depth 0
        1 PowerCycle       depth 0, group
        2 Power off        depth 1
        3 Settle           depth 1, group
        4 Settle time      depth 2
        5 Power on         depth 1
        6 Final check      depth 0
    """
    rows = (
        ("Warm up", 0, False),
        ("PowerCycle", 0, True),
        ("Power off", 1, False),
        ("Settle", 1, True),
        ("Settle time", 2, False),
        ("Power on", 1, False),
        ("Final check", 0, False),
    )
    steps = tuple(
        StepSummary(
            step_id=uuid4(), step_name=name, description=f"About {name}.",
            depth=depth, is_group=is_group,
        )
        for name, depth, is_group in rows
    )
    return SequenceSummary(sequence_name="Main", steps=steps)


def a_folding_table(qapp):
    from pypts.hmi.gui.step_table import StepTableContent

    content = StepTableContent()
    sequence = a_nested_sequence()
    content.show_sequence(sequence)
    return content, sequence


def visible_rows(content):
    return [row for row in range(content.table.rowCount()) if not content.table.isRowHidden(row)]


def test_groups_start_folded_with_an_arrow_and_indented_steps(qapp):
    content, _sequence = a_folding_table(qapp)

    assert visible_rows(content) == [0, 1, 6]
    names = [content.table.item(row, 0).text() for row in range(7)]
    assert names[0] == "Warm up"
    # A group's arrow has one space before it: room for the box drawn round it.
    assert names[1] == " \u25b8 PowerCycle"
    assert names[2] == "    Power off"
    assert names[3] == "     \u25b8 Settle"
    assert names[4] == "        Settle time"


def test_clicking_a_group_name_unfolds_one_level(qapp):
    """Settle stays folded inside PowerCycle until it is opened itself."""
    content, _sequence = a_folding_table(qapp)

    content._clicked_cell(1, 0)

    assert visible_rows(content) == [0, 1, 2, 3, 5, 6]
    assert content.table.item(1, 0).text() == " \u25be PowerCycle"
    assert content.yaml_popup.isVisible() is False

    content._clicked_cell(3, 0)
    assert visible_rows(content) == [0, 1, 2, 3, 4, 5, 6]

    content._clicked_cell(1, 0)
    assert visible_rows(content) == [0, 1, 6]


def test_folding_an_outer_group_keeps_what_was_open_inside_it(qapp):
    content, _sequence = a_folding_table(qapp)
    content.set_expanded(1, True)
    content.set_expanded(3, True)

    content.set_expanded(1, False)
    content.set_expanded(1, True)

    assert visible_rows(content) == [0, 1, 2, 3, 4, 5, 6]


def test_a_double_click_toggles_a_group_once(qapp):
    """A double-click arrives as a click and then a double-click: on the name the
    click toggled already; on the description the double-click does it."""
    content, _sequence = a_folding_table(qapp)

    content._clicked_cell(1, 0)
    content._double_clicked_cell(1, 0)
    assert content.is_expanded(1) is True

    content._clicked_cell(1, 1)
    content._double_clicked_cell(1, 1)
    assert content.is_expanded(1) is False


def test_in_engineering_mode_the_arrow_folds_and_the_rest_of_the_name_selects(qapp):
    """A real mouse click: on a group's arrow it unfolds, beside it it selects."""
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest

    content, _sequence = a_folding_table(qapp)
    content.resize(900, 500)
    content.show()
    content.set_engineering_mode(True)
    qapp.processEvents()
    viewport = content.table.viewport()
    rect = content.table.visualRect(content.table.model().index(1, 0))
    left, right = content.arrow_span(1)

    QTest.mouseClick(
        viewport, Qt.MouseButton.LeftButton, pos=QPoint((left + right) // 2, rect.center().y())
    )
    assert content.is_expanded(1) is True
    assert content._selected_rows == set()

    QTest.mouseClick(
        viewport, Qt.MouseButton.LeftButton, pos=QPoint(right + 40, rect.center().y())
    )
    assert content.is_expanded(1) is True
    assert 1 in content._selected_rows
    content.close()


def test_the_description_of_a_group_still_opens_the_panel(qapp):
    from pypts.hmi.gui.step_table import StepTableContent
    from pypts.recipe.step_source import StepSource

    content = StepTableContent()
    sequence = a_nested_sequence()
    sources = tuple(
        StepSource(text=f"sequence_name: row {row}", first_line=-1, last_line=-1)
        for row in range(len(sequence.steps))
    )
    content.show_sequence(sequence, sources)

    content.open_yaml_popup(1)

    assert content.yaml_popup.isVisible() is True
    assert content.is_expanded(1) is False
    content.hide_yaml_popup()


def test_expand_all_and_collapse_all(qapp):
    content, _sequence = a_folding_table(qapp)

    content.expand_all()
    assert visible_rows(content) == list(range(7))
    assert content.table.item(3, 0).text() == "     \u25be Settle"

    content.collapse_all()
    assert visible_rows(content) == [0, 1, 6]


def test_a_step_that_is_not_a_group_does_not_fold(qapp):
    content, _sequence = a_folding_table(qapp)

    content.set_expanded(0, True)

    assert content.is_expanded(0) is False
    assert visible_rows(content) == [0, 1, 6]


def test_a_folded_step_still_gets_its_verdict(qapp):
    """Hidden, not removed: the row is found by step id and updated as ever, and
    unfolding shows the verdict it already has."""
    content, sequence = a_folding_table(qapp)
    inner = sequence.steps[4]

    content.mark_running(StepStarted(step_id=inner.step_id, step_name=inner.step_name))
    content.show_outcome(
        StepOutcome(step_id=inner.step_id, step_name=inner.step_name, result=ResultType.PASS)
    )

    assert content.table.isRowHidden(4) is True
    assert content.table.item(4, 2).text() == "PASS"
    assert content.is_expanded(1) is False
    content.expand_all()
    assert content.table.item(4, 2).text() == "PASS"


def test_a_run_does_not_unfold_anything(qapp):
    content, sequence = a_folding_table(qapp)
    content.set_running(True)
    inner = sequence.steps[2]

    content.mark_running(StepStarted(step_id=inner.step_id, step_name=inner.step_name))

    assert visible_rows(content) == [0, 1, 6]
    assert content._visible_row_for(4) == 1


def test_groups_can_be_folded_during_a_run(qapp):
    content, _sequence = a_folding_table(qapp)
    content.set_running(True)

    content._clicked_cell(1, 0)

    assert content.is_expanded(1) is True


def test_a_new_sequence_starts_folded_again(qapp):
    content, sequence = a_folding_table(qapp)
    content.expand_all()

    content.show_sequence(sequence)

    assert visible_rows(content) == [0, 1, 6]


def test_folding_away_the_row_the_panel_is_open_on_closes_the_panel(qapp):
    from pypts.hmi.gui.step_table import StepTableContent
    from pypts.recipe.step_source import StepSource

    content = StepTableContent()
    sequence = a_nested_sequence()
    sources = tuple(
        StepSource(text=f"sequence_name: row {row}", first_line=0, last_line=0)
        for row in range(len(sequence.steps))
    )
    content.show_sequence(sequence, sources)
    content.expand_all()
    content.open_yaml_popup(2)
    assert content.yaml_popup.isVisible() is True

    content.set_expanded(1, False)

    assert content.yaml_popup.isVisible() is False


# --- Right-click: Open recipe in text editor / Open Python file ----------------


def menu_actions(menu):
    """The menu's entries by text, separators left out."""
    return {action.text(): action for action in menu.actions() if action.text()}


def a_table_with_python_files(qapp):
    """The folding table, with a Python file on row 0 only."""
    from pypts.hmi.gui.step_table import StepTableContent
    from pypts.recipe.step_source import StepSource

    content = StepTableContent()
    sequence = a_nested_sequence()
    sources = [
        StepSource(text="sequence_name: Main", first_line=0, last_line=0)
        for _row in sequence.steps
    ]
    sources[0] = StepSource(
        text="sequence_name: Main", first_line=0, last_line=0, python_file="/bench/tests.py"
    )
    content.show_sequence(sequence, tuple(sources))
    return content


def test_the_menu_opens_the_python_file_of_the_row_under_the_pointer(qapp):
    content = a_table_with_python_files(qapp)
    asked = []
    content.open_python_file_requested.connect(asked.append)

    actions = menu_actions(content._build_context_menu(0))
    assert list(actions) == [
        "Open recipe in text editor",
        "Open Python file",
        "Expand all",
        "Collapse all",
    ]
    assert actions["Open Python file"].isEnabled() is True
    actions["Open Python file"].trigger()

    assert asked == ["/bench/tests.py"]


def test_open_python_file_is_greyed_out_on_a_row_without_one(qapp):
    """Another step type, a group row, or below the last row: the entry is
    there, so the menu reads the same everywhere, but it does nothing."""
    content = a_table_with_python_files(qapp)

    for row in (1, 6, -1):
        actions = menu_actions(content._build_context_menu(row))
        assert actions["Open Python file"].isEnabled() is False
        assert actions["Open recipe in text editor"].isEnabled() is True


def test_open_recipe_asks_the_window_and_is_greyed_out_with_no_recipe(qapp):
    from pypts.hmi.gui.step_table import StepTableContent

    content = a_table_with_python_files(qapp)
    asked = []
    content.open_recipe_requested.connect(lambda: asked.append(True))
    menu_actions(content._build_context_menu(2))["Open recipe in text editor"].trigger()
    assert asked == [True]

    empty = StepTableContent()
    actions = menu_actions(empty._build_context_menu(-1))
    assert actions["Open recipe in text editor"].isEnabled() is False
    assert actions["Open Python file"].isEnabled() is False


def test_the_window_opens_the_loaded_recipe_in_the_default_editor(gui, tmp_path, monkeypatch):
    from PySide6.QtGui import QDesktopServices

    recipe_file = tmp_path / "bench.yml"
    recipe_file.write_text("name: Bench\n", encoding="utf-8")
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url) or True)

    instance, outbox, _inbox = gui
    instance._loaded_recipe_path = str(recipe_file)
    instance.step_table.open_recipe_requested.emit()

    assert [Path(url.toLocalFile()) for url in opened] == [recipe_file]
    assert drain(outbox) == []


def test_the_window_opens_a_python_file_in_the_default_editor(gui, tmp_path, monkeypatch):
    from PySide6.QtGui import QDesktopServices

    python_file = tmp_path / "bench_tests.py"
    python_file.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url) or True)

    instance, outbox, _inbox = gui
    instance.step_table.open_python_file_requested.emit(str(python_file))

    assert [Path(url.toLocalFile()) for url in opened] == [python_file]
    assert drain(outbox) == []


def test_a_file_that_is_gone_is_a_warning_not_an_editor(gui, tmp_path, monkeypatch):
    """Deleted since the recipe was loaded, or no recipe at all: nothing opens."""
    from PySide6.QtGui import QDesktopServices

    monkeypatch.setattr(
        QDesktopServices, "openUrl", lambda _url: pytest.fail("nothing to open")
    )

    instance, outbox, _inbox = gui
    instance._loaded_recipe_path = None
    instance.open_recipe_in_editor()
    instance._loaded_recipe_path = str(tmp_path / "gone.yml")
    instance.open_recipe_in_editor()
    instance.open_python_file(str(tmp_path / "gone.py"))

    errors = [message for message in drain(outbox) if isinstance(message, ModuleError)]
    assert [error.operation for error in errors] == [
        "open_recipe_in_editor",
        "open_recipe_in_editor",
        "open_python_file",
    ]
    assert all(error.severity is ErrorSeverity.WARNING for error in errors)
    assert str(tmp_path / "gone.py") in errors[2].message


# --- File > Open Config -------------------------------------------------------


def test_open_config_hands_the_file_to_the_default_editor(gui, tmp_path, monkeypatch):
    """The operator edits config.ini in whatever this machine opens an .ini with;
    pypts never opens an editor itself."""
    from PySide6.QtGui import QDesktopServices

    config_file = tmp_path / "config.ini"
    config_file.write_text("[meta]\n", encoding="utf-8")
    monkeypatch.setattr(file_locations, "config_file_path", lambda: config_file)

    opened = []

    def record(url):
        opened.append(url)
        return True

    monkeypatch.setattr(QDesktopServices, "openUrl", record)

    instance, outbox, _inbox = gui
    instance.window.open_config_action.trigger()

    assert [Path(url.toLocalFile()) for url in opened] == [config_file]
    assert drain(outbox) == []


def test_open_config_reports_a_missing_file_instead_of_failing(gui, tmp_path, monkeypatch):
    """Nothing to open is a warning to the operator, not a dead menu entry and
    not a window that goes down with it."""
    from PySide6.QtGui import QDesktopServices

    missing = tmp_path / "config.ini"
    monkeypatch.setattr(file_locations, "config_file_path", lambda: missing)
    monkeypatch.setattr(
        QDesktopServices, "openUrl", lambda _url: pytest.fail("nothing to open")
    )

    instance, outbox, _inbox = gui
    instance.window.open_config_action.trigger()

    errors = [message for message in drain(outbox) if isinstance(message, ModuleError)]
    assert len(errors) == 1
    assert errors[0].severity is ErrorSeverity.WARNING
    assert errors[0].operation == "open_config_file"
    assert str(missing) in errors[0].message


# --- The About menu -----------------------------------------------------------


def test_the_about_menu_opens_the_project_urls(gui, monkeypatch):
    """Both entries were dead stubs with no connection at all; the GitLab one
    also named a repository the project has moved off."""
    from pypts.hmi.gui import gui as gui_module

    opened = []
    monkeypatch.setattr(gui_module, "open_external_url", opened.append)

    instance, _outbox, _inbox = gui
    window = instance.window

    assert window.repository_action.text() == "GitHub"
    window.repository_action.trigger()
    window.documentation_action.trigger()

    assert opened == [
        "https://github.com/CERN/pts-framework",
        "https://cern.github.io/pts-framework/",
    ]


def test_a_machine_with_no_browser_only_logs(qapp, monkeypatch, caplog):
    """openUrl returns False rather than raising, and the About menu is not
    part of running a recipe."""
    from PySide6.QtGui import QDesktopServices

    from pypts.hmi.gui.gui import open_external_url

    monkeypatch.setattr(QDesktopServices, "openUrl", lambda _url: False)

    with caplog.at_level(logging.WARNING):
        open_external_url("https://example.invalid/")

    assert "no application set up to open https://example.invalid/" in caplog.text


def test_run_metadata_is_shown_in_the_top_bar(gui):
    """The operator can see which unit is on the bench without opening anything."""
    instance, _outbox, inbox = gui

    inbox.send(RunMetadata(values=(("serial_number", "SN-0042"),)))
    instance.poll_core()

    label = instance.top_bar.metadata_label
    assert "SN-0042" in label.text()
    # Shown through its toolbar action: a widget hidden on its own is never laid out.
    assert instance.top_bar.metadata_action.isVisible()


def test_a_new_recipe_clears_the_metadata_of_the_last_run(gui):
    """A different recipe describes a different unit."""
    instance, _outbox, inbox = gui
    inbox.send(RunMetadata(values=(("serial_number", "SN-0042"),)))
    instance.poll_core()

    instance.top_bar.show_recipe_loaded(
        RecipeLoaded(
            recipe_name="Another",
            recipe_version="1.0",
            main_sequence="Main",
            sequences=(),
        )
    )

    assert instance.top_bar.metadata_label.text() == ""
    assert not instance.top_bar.metadata_action.isVisible()


# --------------------------------------------------------------------------
# The Run | Summary tabs (gui.md section 14)
# --------------------------------------------------------------------------


def results_tree_rows(instance):
    """How many steps the Summary tab sums up - 0 with no run."""
    record = instance.window.summary_panel.record()
    if record is None:
        return 0
    return len(record.outcomes)


def finish_a_step(instance, inbox, step):
    inbox.send(StepFinished(outcome=a_measured_outcome(step.step_id)))
    instance.poll_core()


def test_the_left_pane_opens_on_the_run_tab(gui):
    from pypts.hmi.gui.view_tabs import TAB_RUN

    instance, _outbox, _inbox = gui
    tabs = instance.window.view_tabs

    assert [tabs.tabText(index) for index in range(tabs.count())] == ["Run", "Summary"]
    assert tabs.currentIndex() == TAB_RUN
    assert instance.window.left_stack.currentWidget() is instance.window.run_stack
    assert tabs.pulsing_tab() is None


def test_the_summary_tab_shows_the_summary_panel(gui):
    from pypts.hmi.gui.view_tabs import TAB_RUN, TAB_SUMMARY

    instance, _outbox, inbox = gui
    load_demo_recipe(instance, inbox)

    instance.window.view_tabs.setCurrentIndex(TAB_SUMMARY)
    assert instance.window.left_stack.currentWidget() is instance.window.summary_panel

    instance.window.view_tabs.setCurrentIndex(TAB_RUN)
    assert instance.window.run_stack.currentWidget() is instance.step_table


def test_the_results_fill_live_after_every_step(gui):
    instance, _outbox, inbox = gui
    event = load_demo_recipe(instance, inbox)
    first, second = event.sequences[0].steps
    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description=""))
    instance.poll_core()

    finish_a_step(instance, inbox, first)
    assert results_tree_rows(instance) == 1
    finish_a_step(instance, inbox, second)
    assert results_tree_rows(instance) == 2
    # Live filling does not ask for attention; the end of the run does.
    assert instance.window.view_tabs.pulsing_tab() is None


def test_a_finished_run_pulses_the_results_tab_until_it_is_opened(gui):
    from pypts.hmi.gui.view_tabs import TAB_RUN, TAB_SUMMARY

    instance, _outbox, inbox = gui
    load_demo_recipe(instance, inbox)
    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description=""))
    inbox.send(RunFinished(result=ResultType.PASS, outcomes=(a_measured_outcome(),)))
    instance.poll_core()

    tabs = instance.window.view_tabs
    assert tabs.currentIndex() == TAB_RUN  # not switched to
    assert tabs.pulsing_tab() == TAB_SUMMARY

    tabs.setCurrentIndex(TAB_SUMMARY)
    assert tabs.pulsing_tab() is None


def test_a_run_finished_while_on_the_results_tab_does_not_pulse(gui):
    from pypts.hmi.gui.view_tabs import TAB_SUMMARY

    instance, _outbox, inbox = gui
    load_demo_recipe(instance, inbox)
    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description=""))
    instance.poll_core()
    instance.window.view_tabs.setCurrentIndex(TAB_SUMMARY)

    inbox.send(RunFinished(result=ResultType.PASS, outcomes=(a_measured_outcome(),)))
    instance.poll_core()

    assert instance.window.view_tabs.pulsing_tab() is None


def test_a_run_with_no_results_does_not_pulse(gui):
    instance, _outbox, inbox = gui
    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description=""))
    inbox.send(RunFinished(result=ResultType.STOP, outcomes=()))
    instance.poll_core()

    assert instance.window.view_tabs.pulsing_tab() is None


def test_a_new_run_clears_the_results_stops_the_pulse_and_opens_run(gui):
    from pypts.hmi.gui.view_tabs import TAB_RUN, TAB_SUMMARY

    instance, _outbox, inbox = gui
    load_demo_recipe(instance, inbox)
    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description=""))
    inbox.send(RunFinished(result=ResultType.PASS, outcomes=(a_measured_outcome(),)))
    instance.poll_core()
    assert results_tree_rows(instance) == 1
    assert instance.window.view_tabs.pulsing_tab() == TAB_SUMMARY

    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description=""))
    instance.poll_core()

    assert results_tree_rows(instance) == 0
    assert instance.window.view_tabs.pulsing_tab() is None
    assert instance.window.view_tabs.currentIndex() == TAB_RUN


def test_loading_a_recipe_or_showing_a_sequence_opens_the_run_tab(gui):
    from pypts.hmi.gui.view_tabs import TAB_RUN, TAB_SUMMARY

    instance, _outbox, inbox = gui
    tabs = instance.window.view_tabs

    tabs.setCurrentIndex(TAB_SUMMARY)
    load_demo_recipe(instance, inbox)
    assert tabs.currentIndex() == TAB_RUN

    tabs.setCurrentIndex(TAB_SUMMARY)
    instance.show_sequence("Extra")
    assert tabs.currentIndex() == TAB_RUN
    assert instance.window.run_stack.currentWidget() is instance.step_table


def test_loading_a_recipe_keeps_the_last_results(gui):
    instance, _outbox, inbox = gui
    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description=""))
    inbox.send(RunFinished(result=ResultType.PASS, outcomes=(a_measured_outcome(),)))
    instance.poll_core()

    load_demo_recipe(instance, inbox)

    assert results_tree_rows(instance) == 1


def a_failed_run(instance, inbox):
    """Main started from the Start button: First wait PASS, Second wait FAIL."""
    event = load_demo_recipe(instance, inbox)
    first, second = event.sequences[0].steps
    instance.top_bar.start_button.click()
    inbox.send(
        RunStarted(recipe_name="Wait demo", recipe_description="", pypts_version="0.9")
    )
    inbox.send(StepStarted(step_id=first.step_id, step_name=first.step_name))
    inbox.send(StepFinished(outcome=a_measured_outcome(first.step_id)))
    inbox.send(StepStarted(step_id=second.step_id, step_name=second.step_name))
    failed = StepOutcome(
        step_id=second.step_id,
        step_name=second.step_name,
        result=ResultType.FAIL,
        error_info="Too <low>.",
    )
    inbox.send(StepFinished(outcome=failed))
    inbox.send(RunMetadata(values=(("serial_number", "SN-1"),)))
    inbox.send(
        RunFinished(
            result=ResultType.FAIL, outcomes=(a_measured_outcome(first.step_id), failed)
        )
    )
    instance.poll_core()
    return event


def test_the_summary_tab_says_there_is_no_run_yet_and_names_the_recipe(gui):
    instance, _outbox, inbox = gui
    panel = instance.window.summary_panel

    assert not panel.empty_label.isHidden()
    assert panel.result_card.isHidden()

    load_demo_recipe(instance, inbox)

    assert "Wait demo v1.0.0 - 2 sequences, main sequence Main" in panel.empty_hint_label.text()


def test_the_summary_tab_sums_up_a_finished_run(gui):
    from pypts.hmi.gui.summary_panel import FILE_REPORT, FILE_RUN_LOG
    from pypts.messages.core_hmi_communication import ReportReady

    instance, _outbox, inbox = gui
    a_failed_run(instance, inbox)
    panel = instance.window.summary_panel

    assert panel.empty_label.isHidden()
    assert panel.verdict_label.text() == "FAIL"
    assert panel.title_label.text() == "Wait demo v1.0.0"
    details = panel.details_label.text()
    assert "Sequence: Main" in details
    assert "took 0:00." in details
    assert "pypts 0.9" in details
    assert panel.engineering_run_label.isHidden()
    assert panel.badges[ResultType.PASS].text().startswith("<b style='font-size:16px'>1</b>")
    assert panel.badges[ResultType.ERROR].isHidden()
    assert panel.pass_rate_label.text() == "50 % passed (1 of 2 judged steps)"
    assert "Second wait" in panel.slowest_label.text()
    assert "Too &lt;low&gt;." in panel.failures_label.text()
    assert panel.metadata_label.text() == "serial_number: SN-1"
    # No report yet: the files wait for it.
    assert not panel.report_pending_label.isHidden()
    assert panel.files[FILE_REPORT].path_label.isHidden()

    inbox.send(ReportReady(report_path="C:/r/BOARD_1.html", report_dir="C:/r"))
    instance.poll_core()

    assert panel.report_pending_label.isHidden()
    assert panel.files[FILE_REPORT].path_label.text() == "BOARD_1.html"
    assert panel.files[FILE_REPORT].path_label.toolTip() == "C:/r/BOARD_1.html"
    assert panel.files[FILE_RUN_LOG].path_label.isHidden(), "RunStarted named no run log"


def test_an_engineering_run_says_each_step_counts_with_its_latest_result(gui):
    instance, _outbox, inbox = gui
    load_demo_recipe(instance, inbox)
    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description="", keep_open=True))
    instance.poll_core()
    panel = instance.window.summary_panel

    assert panel.verdict_label.text() == "Running..."
    assert not panel.engineering_run_label.isHidden()
    assert not panel.report_card.isHidden()


def test_an_ordinary_run_does_not_say_it_is_an_engineering_run(gui):
    instance, _outbox, inbox = gui
    load_demo_recipe(instance, inbox)
    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description=""))
    instance.poll_core()

    assert instance.window.summary_panel.engineering_run_label.isHidden()


def test_a_failure_clicked_on_the_summary_shows_the_step_on_the_run_tab(gui):
    from pypts.hmi.gui.view_tabs import TAB_RUN, TAB_SUMMARY

    instance, _outbox, inbox = gui
    event = a_failed_run(instance, inbox)
    second = event.sequences[0].steps[1]
    instance.window.show_tab(TAB_SUMMARY)

    instance.window.summary_panel.failures_label.linkActivated.emit(str(second.step_id))

    assert instance.window.view_tabs.currentIndex() == TAB_RUN
    assert instance.center.is_reviewing()
    assert instance.center.interaction.run_header.step_label.text() == "Second wait"
    assert instance.outside_click_watcher.is_watching()


def test_an_open_button_opens_the_file_or_warns_when_it_is_gone(gui, tmp_path, monkeypatch):
    from PySide6.QtGui import QDesktopServices

    from pypts.hmi.gui.summary_panel import FILE_FOLDER

    opened = []
    monkeypatch.setattr(
        QDesktopServices, "openUrl", staticmethod(lambda url: opened.append(url) or True)
    )
    instance, outbox, inbox = gui
    load_demo_recipe(instance, inbox)
    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description="", run_dir=str(tmp_path)))
    instance.poll_core()

    instance.window.summary_panel.files[FILE_FOLDER].open_button.click()

    assert [url.toLocalFile() for url in opened] == [tmp_path.as_posix()]

    drain(outbox)
    instance.open_run_file(str(tmp_path / "gone.html"))

    assert len(opened) == 1
    errors = [message for message in drain(outbox) if isinstance(message, ModuleError)]
    assert [error.severity for error in errors] == [ErrorSeverity.WARNING]
    assert errors[0].message.startswith("There is no such file or folder any more")


def test_the_summary_takes_the_new_theme(gui):
    from pypts.hmi.gui.palette import get_palette

    instance, _outbox, inbox = gui
    a_failed_run(instance, inbox)

    instance._apply_theme(True)

    fail = get_palette(True).verdicts["FAIL"]
    assert fail.background in instance.window.summary_panel.verdict_label.styleSheet()
    assert fail.background in instance.window.summary_panel.failures_label.text()


# --------------------------------------------------------------------------
# Unloading the recipe
# --------------------------------------------------------------------------


def test_unload_is_offered_only_with_a_recipe_and_no_run(gui):
    instance, _outbox, inbox = gui
    top = instance.top_bar
    menu_entry = instance.window.unload_recipe_action

    assert not top.unload_button.isEnabled()
    assert not menu_entry.isEnabled()
    assert "No recipe is loaded" in top.unload_button.toolTip()

    load_demo_recipe(instance, inbox)
    assert top.unload_button.isEnabled()
    assert menu_entry.isEnabled()

    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description=""))
    instance.poll_core()
    assert not top.unload_button.isEnabled()
    assert not menu_entry.isEnabled()
    assert "Not while a run is in progress" in top.unload_button.toolTip()

    inbox.send(RunFinished(result=ResultType.DONE))
    instance.poll_core()
    assert top.unload_button.isEnabled()
    assert menu_entry.isEnabled()


def test_the_unload_button_and_the_menu_entry_ask_core_to_unload(gui):
    from pypts.messages.core_hmi_communication import UnloadRecipe

    instance, outbox, inbox = gui
    load_demo_recipe(instance, inbox)
    drain(outbox)

    instance.top_bar.unload_button.click()
    instance.window.unload_recipe_action.trigger()

    sent = [message for message in drain(outbox) if isinstance(message, UnloadRecipe)]
    assert len(sent) == 2


# --------------------------------------------------------------------------
# File -> Restart
# --------------------------------------------------------------------------


def test_restart_asks_core_to_shut_down_with_the_restart_exit_code(gui):
    from pypts.utilities.common import RESTART_EXIT_CODE

    instance, outbox, _inbox = gui
    drain(outbox)

    instance.window.restart_action.trigger()

    assert instance.exit_code == RESTART_EXIT_CODE
    assert any(isinstance(message, ShutdownRequested) for message in drain(outbox))


def test_restart_is_not_offered_during_a_run(gui):
    instance, _outbox, inbox = gui
    menu_entry = instance.window.restart_action
    assert menu_entry.isEnabled()

    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description=""))
    instance.poll_core()
    assert not menu_entry.isEnabled()

    inbox.send(RunFinished(result=ResultType.DONE))
    instance.poll_core()
    assert menu_entry.isEnabled()


def test_the_unload_button_sits_right_after_open(gui):
    instance, _outbox, _inbox = gui
    top = instance.top_bar

    widgets = [top.widgetForAction(action) for action in top.actions()]

    assert widgets.index(top.unload_button) == widgets.index(top.open_button) + 1


def test_recipe_unloaded_puts_the_window_back_as_it_opened(gui):
    from pypts.hmi.gui.view_tabs import TAB_RUN, TAB_SUMMARY
    from pypts.messages.core_hmi_communication import RecipeUnloaded

    instance, _outbox, inbox = gui
    event = load_demo_recipe(instance, inbox)
    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description=""))
    inbox.send(StepFinished(outcome=a_measured_outcome(event.sequences[0].steps[0].step_id)))
    inbox.send(RunFinished(result=ResultType.PASS, outcomes=(a_measured_outcome(),)))
    inbox.send(RunMetadata(values=(("serial_number", "SN-1"),)))
    instance.poll_core()
    assert instance.window.view_tabs.pulsing_tab() == TAB_SUMMARY

    inbox.send(RecipeUnloaded())
    instance.poll_core()

    window = instance.window
    top = instance.top_bar
    assert instance.current_recipe is None
    assert window.recipe_label.text() == "No recipe loaded"
    assert window.windowTitle() == "pyPTS"
    assert instance.status_label.text() == "Status: Idle"
    assert window.run_stack.currentIndex() == 0  # the idle logo
    assert window.view_tabs.currentIndex() == TAB_RUN
    assert window.view_tabs.pulsing_tab() is None
    assert results_tree_rows(instance) == 0
    assert instance.step_table.table.rowCount() == 0
    assert window.run_progress.isVisibleTo(window) is False
    assert not top.start_button.isEnabled()
    assert not top.preview_button.isEnabled()
    assert not top.unload_button.isEnabled()
    assert top.metadata_label.text() == ""
    assert top.open_button.isEnabled()
    assert instance.report_path is None


def test_unloading_switches_the_run_log_and_the_panel_follows_the_new_file(
    gui, tmp_path, monkeypatch
):
    from pypts.hmi.gui import gui as gui_module
    from pypts.messages.core_hmi_communication import RecipeUnloaded

    instance, _outbox, inbox = gui
    old_log = tmp_path / "pypts_20261009_091500.log"
    old_log.write_text(a_record("INFO", "Before the unload.") + "\n", encoding="utf-8")
    current = {"path": str(old_log)}
    switched_to = []

    def fake_switch(path):
        switched_to.append(path)
        current["path"] = path
        return True

    monkeypatch.setattr(gui_module, "get_log_path", lambda: current["path"])
    monkeypatch.setattr(gui_module, "switch_log_file", fake_switch)
    instance.start_log_tail()
    instance.poll_log()
    assert "Before the unload." in instance.center.log_panel.toPlainText()

    load_demo_recipe(instance, inbox)
    inbox.send(RecipeUnloaded())
    instance.poll_core()

    # A new file beside the old one, the panel emptied and waiting for it.
    assert len(switched_to) == 1
    new_log = Path(switched_to[0])
    assert new_log.parent == tmp_path
    assert new_log != old_log
    assert instance.center.log_panel.toPlainText() == ""
    instance.poll_log()
    assert instance.log_follower.session_tail is None

    # The Logger creates it; the panel picks it up on the next tick.
    new_log.write_text(a_record("INFO", "After the unload.") + "\n", encoding="utf-8")
    instance.poll_log()
    instance.poll_log()
    shown = instance.center.log_panel.toPlainText()
    assert "After the unload." in shown
    assert "Before the unload." not in shown

    instance.stop_log_tail()


def test_the_new_run_log_starts_with_the_startup_header(gui, tmp_path, monkeypatch, caplog):
    from pypts.hmi.gui import gui as gui_module

    instance, _outbox, _inbox = gui
    old_log = tmp_path / "pypts_20261009_091500.log"
    current = {"path": str(old_log)}

    def fake_switch(path):
        current["path"] = path
        return True

    monkeypatch.setattr(gui_module, "get_log_path", lambda: current["path"])
    monkeypatch.setattr(gui_module, "switch_log_file", fake_switch)

    with caplog.at_level(logging.INFO):
        instance.start_new_log_file()

    new_name = Path(current["path"]).name
    lines = [record.getMessage() for record in caplog.records if record.levelno >= logging.INFO]
    assert lines[0] == f"Run log continues in {new_name}"
    assert lines[1].startswith("PyPTS ") and lines[1].endswith(" started in GUI mode.")
    assert lines[2].startswith("Started by ")
    assert lines[3] == f"Run log: {current['path']}"
    assert lines[4] == f"Run log continues from {old_log.name}"
    instance.stop_log_tail()


def test_a_new_run_log_that_never_appears_is_reported_in_the_panel(gui, tmp_path, monkeypatch):
    from pypts.hmi.gui import gui as gui_module

    instance, _outbox, _inbox = gui
    current = {"path": str(tmp_path / "pypts_20261009_091500.log")}

    def fake_switch(path):
        current["path"] = path
        return True

    monkeypatch.setattr(gui_module, "get_log_path", lambda: current["path"])
    monkeypatch.setattr(gui_module, "switch_log_file", fake_switch)
    instance.start_new_log_file()

    instance.log_follower._new_log_deadline = 0.0  # already past
    instance.poll_log()

    assert "Could not open the run log" in instance.center.log_panel.toPlainText()
    assert instance.log_timer.isActive() is False


def test_unloading_without_a_run_log_leaves_the_panel_alone(gui):
    from pypts.messages.core_hmi_communication import RecipeUnloaded

    instance, _outbox, inbox = gui
    load_demo_recipe(instance, inbox)

    inbox.send(RecipeUnloaded())
    instance.poll_core()

    assert "No run log to follow." in instance.center.log_panel.toPlainText()
    assert instance.log_follower.session_tail is None


# --------------------------------------------------------------------------
# The run log: the panel follows it during a run, without clearing
# --------------------------------------------------------------------------


def write_records(path, *messages):
    """Append records to a log file the way the Logger does - whole lines."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        for message in messages:
            handle.write(a_record("INFO", message) + "\n")


def a_gui_following_a_session_log(gui, tmp_path, monkeypatch):
    from pypts.hmi.gui import gui as gui_module

    instance, _outbox, _inbox = gui
    session = tmp_path / "pypts_session.log"
    write_records(session, "Before the run.")
    monkeypatch.setattr(gui_module, "get_log_path", lambda: str(session))
    instance.start_log_tail()
    instance.poll_log()
    return instance, session


def test_the_panel_follows_the_run_log_and_comes_back_without_clearing(
    gui, tmp_path, monkeypatch
):
    instance, session = a_gui_following_a_session_log(gui, tmp_path, monkeypatch)
    run_log = tmp_path / "20261009_093012_demo" / "pypts_run.log"

    instance.follow_run_log(str(run_log))
    instance.poll_log()  # the Logger has not created it yet
    write_records(run_log, "During the run.")
    instance.poll_log()
    instance.run_log_finished()
    write_records(session, "After the run.")
    instance.poll_log()

    shown = instance.center.log_panel.toPlainText()
    order = [shown.index(text) for text in ("Before the run.", "During the run.", "After the run.")]
    assert order == sorted(order)
    assert instance.log_follower.run_tail is None  # done with, and released
    instance.stop_log_tail()


def test_session_lines_the_logger_wrote_late_come_before_the_run(gui, tmp_path, monkeypatch):
    """The Logger may still be writing the session log when RunStarted arrives."""
    instance, session = a_gui_following_a_session_log(gui, tmp_path, monkeypatch)
    run_log = tmp_path / "run" / "pypts_run.log"

    instance.follow_run_log(str(run_log))
    write_records(session, "Late session line.")
    write_records(run_log, "First line of the run.")
    instance.poll_log()

    shown = instance.center.log_panel.toPlainText()
    assert shown.index("Late session line.") < shown.index("First line of the run.")
    instance.stop_log_tail()


def test_a_summary_the_logger_wrote_late_comes_before_the_session(gui, tmp_path, monkeypatch):
    """RunFinished may reach the GUI before the run log's last lines are read."""
    instance, session = a_gui_following_a_session_log(gui, tmp_path, monkeypatch)
    run_log = tmp_path / "run" / "pypts_run.log"
    instance.follow_run_log(str(run_log))
    write_records(run_log, "During the run.")
    instance.poll_log()

    instance.run_log_finished()
    write_records(run_log, "Run summary: DONE.")
    write_records(session, "The run's log is somewhere.")
    instance.poll_log()

    shown = instance.center.log_panel.toPlainText()
    assert shown.index("Run summary: DONE.") < shown.index("The run's log is somewhere.")
    instance.stop_log_tail()


def test_a_run_log_that_never_appears_is_reported_in_the_panel(gui, tmp_path, monkeypatch):
    instance, _session = a_gui_following_a_session_log(gui, tmp_path, monkeypatch)

    instance.follow_run_log(str(tmp_path / "missing" / "pypts_run.log"))
    instance.log_follower._run_log_deadline = 0.0  # already past
    instance.poll_log()

    assert "Could not open the run log" in instance.center.log_panel.toPlainText()
    assert instance.log_follower.run_tail is None
    instance.stop_log_tail()


def test_a_run_shorter_than_one_tick_still_shows_its_lines_first(gui, tmp_path, monkeypatch):
    """RunFinished before the panel ever saw the run log: it is read, then released."""
    instance, session = a_gui_following_a_session_log(gui, tmp_path, monkeypatch)
    run_log = tmp_path / "run" / "pypts_run.log"

    instance.follow_run_log(str(run_log))
    instance.run_log_finished()
    write_records(run_log, "The whole run.")
    write_records(session, "After the run.")
    instance.poll_log()

    shown = instance.center.log_panel.toPlainText()
    assert shown.index("The whole run.") < shown.index("After the run.")
    assert instance.log_follower.run_tail is None
    instance.stop_log_tail()


def test_session_lines_after_the_run_wait_for_the_summary_even_before_run_finished(
    gui, tmp_path, monkeypatch
):
    """The Logger is back in the session log before RunFinished reaches the GUI."""
    instance, session = a_gui_following_a_session_log(gui, tmp_path, monkeypatch)
    run_log = tmp_path / "run" / "pypts_run.log"
    instance.follow_run_log(str(run_log))
    write_records(run_log, "During the run.")
    instance.poll_log()

    # No run_log_finished() yet: the log timer fired first.
    write_records(run_log, "Run summary: DONE.")
    write_records(session, "The run's log is somewhere.")
    instance.poll_log()

    shown = instance.center.log_panel.toPlainText()
    assert shown.index("Run summary: DONE.") < shown.index("The run's log is somewhere.")
    instance.stop_log_tail()


# --------------------------------------------------------------------------
# Engineering mode: the step table as a picker
# --------------------------------------------------------------------------


def an_engineering_table(qapp):
    """The nested table (see a_nested_sequence) with engineering mode on."""
    content, sequence = a_folding_table(qapp)
    content.set_engineering_mode(True)
    return content, sequence


def ids_of(sequence, *rows):
    return tuple(sequence.steps[row].step_id for row in rows)


def test_engineering_mode_ticks_every_row_and_selects_none(qapp):
    content, _sequence = an_engineering_table(qapp)

    assert all(content.is_ticked(row) for row in range(7))
    assert content.selected_rows() == []
    assert content.retest_exclusions() is None
    assert content.left_out_exclusions() == ()


def test_a_plain_click_selects_one_row_and_a_ctrl_click_adds_one(qapp):
    from PySide6.QtCore import Qt

    content, _sequence = an_engineering_table(qapp)

    content._engineering_click(0, Qt.KeyboardModifier.NoModifier)
    content._engineering_click(6, Qt.KeyboardModifier.ControlModifier)
    assert content.selected_rows() == [0, 6]

    content._engineering_click(6, Qt.KeyboardModifier.ControlModifier)
    assert content.selected_rows() == [0]

    content._engineering_click(6, Qt.KeyboardModifier.NoModifier)
    assert content.selected_rows() == [6]


def test_a_shift_click_selects_the_showing_range_and_what_is_folded_inside_it(qapp):
    from PySide6.QtCore import Qt

    content, _sequence = an_engineering_table(qapp)

    content._engineering_click(0, Qt.KeyboardModifier.NoModifier)
    content._engineering_click(6, Qt.KeyboardModifier.ShiftModifier)

    assert content.selected_rows() == [0, 1, 2, 3, 4, 5, 6]


def test_selecting_a_group_selects_everything_under_it(qapp):
    from PySide6.QtCore import Qt

    content, _sequence = an_engineering_table(qapp)

    content._engineering_click(3, Qt.KeyboardModifier.NoModifier)

    assert content.selected_rows() == [3, 4]


def test_a_click_in_engineering_mode_neither_folds_nor_opens_the_panel(qapp):
    content, _sequence = an_engineering_table(qapp)

    content._clicked_cell(1, 0)

    assert content.is_expanded(1) is False
    assert content.yaml_popup.isVisible() is False
    assert content.selected_rows() == [1, 2, 3, 4, 5]


def test_a_double_click_on_a_group_name_folds_it_in_engineering_mode(qapp):
    content, _sequence = an_engineering_table(qapp)

    content._double_clicked_cell(1, 0)

    assert content.is_expanded(1) is True


def test_one_step_picked_inside_a_group_runs_it_and_its_groups_only(qapp):
    from PySide6.QtCore import Qt

    content, sequence = an_engineering_table(qapp)

    content._engineering_click(4, Qt.KeyboardModifier.NoModifier)  # Settle time

    # PowerCycle and Settle are entered as the way in; everything else is out.
    assert content.retest_exclusions() == ids_of(sequence, 0, 2, 5, 6)


def test_an_unticked_row_does_not_run_even_when_selected(qapp):
    from PySide6.QtCore import Qt

    content, sequence = an_engineering_table(qapp)
    content._engineering_click(0, Qt.KeyboardModifier.NoModifier)
    content._engineering_click(6, Qt.KeyboardModifier.ControlModifier)

    content.set_ticked(6, False)

    assert content.retest_exclusions() == ids_of(sequence, 1, 2, 3, 4, 5, 6)


def test_unticking_a_group_unticks_everything_under_it(qapp):
    content, sequence = an_engineering_table(qapp)

    content.set_ticked(1, False)

    assert [content.is_ticked(row) for row in range(7)] == [
        True, False, False, False, False, False, True,
    ]
    assert content.left_out_exclusions() == ids_of(sequence, 1, 2, 3, 4, 5)


def test_ticking_a_step_ticks_the_groups_it_sits_in(qapp):
    content, sequence = an_engineering_table(qapp)
    content.set_ticked(1, False)

    content.set_ticked(4, True)  # Settle time, inside Settle inside PowerCycle

    assert content.left_out_exclusions() == ids_of(sequence, 2, 5)


def test_an_unticked_row_is_greyed_and_a_ticked_one_is_not(qapp):
    """Only the colour changes: the font - and so the row's size - stays as it was."""
    from PySide6.QtCore import Qt

    content, _sequence = an_engineering_table(qapp)
    fonts_before = [content.table.item(0, column).font() for column in (0, 1)]

    content.set_ticked(0, False)

    greyed = content.table.item(0, 1)
    assert greyed.data(Qt.ItemDataRole.ForegroundRole) is not None
    assert [content.table.item(0, column).font() for column in (0, 1)] == fonts_before
    assert content.table.item(6, 1).data(Qt.ItemDataRole.ForegroundRole) is None


def test_switching_engineering_mode_off_removes_ticks_grey_and_selection(qapp):
    from PySide6.QtCore import Qt

    content, _sequence = an_engineering_table(qapp)
    content._engineering_click(0, Qt.KeyboardModifier.NoModifier)
    content.set_ticked(6, False)

    content.set_engineering_mode(False)

    assert content.selected_rows() == []
    assert content.left_out_exclusions() == ()
    for row in range(7):
        name = content.table.item(row, 0)
        assert name.data(Qt.ItemDataRole.CheckStateRole) is None
        assert content.table.item(row, 1).data(Qt.ItemDataRole.BackgroundRole) is None


def test_the_selection_and_the_ticks_are_frozen_during_a_run(qapp):
    from PySide6.QtCore import Qt

    content, _sequence = an_engineering_table(qapp)
    content._engineering_click(0, Qt.KeyboardModifier.NoModifier)

    content.set_running(True)
    content._engineering_click(6, Qt.KeyboardModifier.NoModifier)
    assert content.selected_rows() == [0]
    flags = content.table.item(0, 0).flags()
    assert not flags & Qt.ItemFlag.ItemIsUserCheckable

    content.set_running(False)
    assert content.table.item(0, 0).flags() & Qt.ItemFlag.ItemIsUserCheckable
    assert content.selected_rows() == [0]


def test_showing_a_sequence_starts_the_picker_clean(qapp):
    from PySide6.QtCore import Qt

    content, sequence = an_engineering_table(qapp)
    content._engineering_click(0, Qt.KeyboardModifier.NoModifier)
    content.set_ticked(6, False)

    content.show_sequence(sequence)

    assert content.selected_rows() == []
    assert all(content.is_ticked(row) for row in range(7))


# --------------------------------------------------------------------------
# Engineering mode: the menu, Space and Start
# --------------------------------------------------------------------------


def test_the_engineering_menu_switches_the_table_and_the_label(gui):
    instance, _outbox, inbox = gui
    load_demo_recipe(instance, inbox)

    instance.window.engineering_action.setChecked(True)
    assert instance.step_table.engineering_mode is True
    assert instance.engineering_label.isVisibleTo(instance.window) is True
    banner = instance.top_bar.engineering_label
    assert banner.text() == "With great engineering mode comes great responsibility"
    assert instance.top_bar.engineering_banner_action.isVisible()
    assert not banner.wordWrap(), "one line"

    instance.window.engineering_action.setChecked(False)
    assert instance.step_table.engineering_mode is False
    assert instance.engineering_label.isVisibleTo(instance.window) is False
    assert not instance.top_bar.engineering_banner_action.isVisible()


def test_a_second_start_brings_a_minimised_window_back(gui):
    from PySide6.QtCore import Qt

    instance, _outbox, _inbox = gui
    instance.window.showMinimized()

    instance.bring_to_front()

    assert not instance.window.windowState() & Qt.WindowState.WindowMinimized
    assert not instance.window.isHidden()


def test_the_window_title_says_engineering_mode_while_it_is_on(gui):
    """The taskbar shows only the title; the status bar label may be out of sight."""
    from pypts.messages.core_hmi_communication import RecipeUnloaded

    instance, _outbox, inbox = gui

    instance.window.engineering_action.setChecked(True)
    assert instance.window.windowTitle() == "pyPTS  [ENGINEERING MODE]"

    load_demo_recipe(instance, inbox)
    assert instance.window.windowTitle() == "pyPTS: Wait demo  [ENGINEERING MODE]"

    inbox.send(RecipeUnloaded())
    instance.poll_core()
    assert instance.window.windowTitle() == "pyPTS  [ENGINEERING MODE]"

    instance.window.engineering_action.setChecked(False)
    assert instance.window.windowTitle() == "pyPTS"


def test_space_runs_only_the_picked_steps_as_a_pass_of_the_engineering_run(gui):
    from PySide6.QtCore import Qt

    instance, outbox, inbox = gui
    event = load_demo_recipe(instance, inbox)
    drain(outbox)
    instance.window.engineering_action.setChecked(True)
    instance.step_table._engineering_click(1, Qt.KeyboardModifier.NoModifier)

    instance.run_selected_steps()

    first_wait = event.sequences[0].steps[0].step_id
    assert drain(outbox) == [StartSequence("Main", (first_wait,), True)]


def test_space_with_nothing_picked_sends_nothing(gui):
    instance, outbox, inbox = gui
    load_demo_recipe(instance, inbox)
    drain(outbox)
    instance.window.engineering_action.setChecked(True)

    instance.run_selected_steps()

    assert drain(outbox) == []


def test_space_outside_engineering_mode_sends_nothing(gui):
    from PySide6.QtCore import Qt

    instance, outbox, inbox = gui
    load_demo_recipe(instance, inbox)
    drain(outbox)
    instance.window.engineering_action.setChecked(True)
    instance.step_table._engineering_click(1, Qt.KeyboardModifier.NoModifier)
    instance.window.engineering_action.setChecked(False)

    instance.run_selected_steps()

    assert drain(outbox) == []


def test_start_in_engineering_mode_is_a_pass_without_the_unticked_steps(gui):
    instance, outbox, inbox = gui
    event = load_demo_recipe(instance, inbox)
    drain(outbox)
    instance.window.engineering_action.setChecked(True)
    instance.step_table.set_ticked(0, False)

    instance.top_bar.start_button.click()

    first_wait = event.sequences[0].steps[0].step_id
    assert StartSequence("Main", (first_wait,), True) in drain(outbox)


def test_the_engineering_menu_is_off_limits_during_a_run(gui):
    instance, _outbox, inbox = gui
    load_demo_recipe(instance, inbox)

    instance.show_run_started(RunStarted(recipe_name="Wait demo", recipe_description=""))
    assert instance.window.engineering_action.isEnabled() is False

    instance.show_run_finished(ResultType.DONE, ())
    assert instance.window.engineering_action.isEnabled() is True


def an_open_engineering_run(instance, inbox):
    """A loaded recipe, engineering mode on, and pass 1 of an engineering run over."""
    from pypts.messages.run_events import PassFinished, PassStarted

    event = load_demo_recipe(instance, inbox)
    instance.window.engineering_action.setChecked(True)
    inbox.send(RunStarted(recipe_name="Wait demo", recipe_description="", keep_open=True))
    inbox.send(PassStarted(pass_number=1))
    inbox.send(PassFinished(pass_number=1, result=ResultType.DONE))
    instance.poll_core()
    return event


def test_between_passes_the_run_is_open_and_end_run_is_offered(gui):
    from pypts.hmi.gui.run_state import RunState

    instance, _outbox, inbox = gui
    an_open_engineering_run(instance, inbox)

    assert instance._run_state is RunState.RUN_OPEN
    assert instance.top_bar.end_run_action.isVisible() or not instance.window.isVisible()
    assert instance.top_bar.end_run_button.isEnabled() is True
    assert instance.top_bar.start_button.isEnabled() is True
    assert instance.window.engineering_action.isEnabled() is False


def test_end_run_sends_end_run_and_run_finished_closes_the_run(gui):
    from pypts.messages.run_events import EndRun, RunEnding

    instance, outbox, inbox = gui
    an_open_engineering_run(instance, inbox)
    drain(outbox)

    instance.top_bar.end_run_button.click()
    assert drain(outbox) == [EndRun()]

    inbox.send(RunEnding())
    instance.poll_core()
    assert instance.top_bar.end_run_button.isEnabled() is False
    assert instance.top_bar.start_button.isEnabled() is False

    inbox.send(RunFinished(result=ResultType.DONE))
    instance.poll_core()
    assert instance.top_bar.end_run_button.isEnabled() is False
    assert instance.window.engineering_action.isEnabled() is True


def test_engineering_mode_stays_on_while_the_run_is_open(gui):
    instance, _outbox, inbox = gui
    an_open_engineering_run(instance, inbox)

    instance.set_engineering_mode(False)

    assert instance.step_table.engineering_mode is True
    assert instance.window.engineering_action.isChecked() is True


def test_unloading_with_a_run_open_ends_the_run_first(gui):
    from pypts.messages.core_hmi_communication import UnloadRecipe
    from pypts.messages.run_events import EndRun

    instance, outbox, inbox = gui
    an_open_engineering_run(instance, inbox)
    drain(outbox)

    instance.unload_recipe()
    assert drain(outbox) == [EndRun()]

    inbox.send(RunFinished(result=ResultType.DONE))
    instance.poll_core()
    assert drain(outbox) == [UnloadRecipe()]


def test_opening_a_recipe_with_a_run_open_ends_the_run_first(gui):
    from pypts.messages.core_hmi_communication import LoadRecipe
    from pypts.messages.run_events import EndRun

    instance, outbox, inbox = gui
    an_open_engineering_run(instance, inbox)
    drain(outbox)

    instance.open_recipe("C:/recipes/other.yml")
    assert drain(outbox) == [EndRun()]

    inbox.send(RunFinished(result=ResultType.DONE))
    instance.poll_core()
    assert drain(outbox) == [LoadRecipe("C:/recipes/other.yml")]


def test_a_later_pass_keeps_the_table_and_a_skip_never_replaces_a_result(gui):
    from pypts.messages.common_messages import StepOutcome
    from pypts.messages.run_events import PassStarted, StepFinished

    instance, _outbox, inbox = gui
    event = an_open_engineering_run(instance, inbox)
    first, second = event.sequences[0].steps[0], event.sequences[0].steps[1]
    inbox.send(StepFinished(StepOutcome(first.step_id, first.step_name, ResultType.FAIL)))
    inbox.send(StepFinished(StepOutcome(second.step_id, second.step_name, ResultType.PASS)))
    instance.poll_core()

    inbox.send(PassStarted(pass_number=2))
    inbox.send(StepFinished(StepOutcome(first.step_id, first.step_name, ResultType.PASS)))
    inbox.send(StepFinished(StepOutcome(second.step_id, second.step_name, ResultType.SKIP)))
    instance.poll_core()

    texts = result_column_texts(instance.step_table.table)
    assert texts[0] == "PASS"
    assert texts[1] == "PASS"


# --------------------------------------------------------------------------
# The picture area during a run (gui.md §18): step and sequence pictures,
# the run card, and "No image available"
# --------------------------------------------------------------------------


def a_real_png(path):
    from PySide6.QtGui import QColor, QPixmap

    pixmap = QPixmap(8, 8)
    pixmap.fill(QColor("red"))
    assert pixmap.save(str(path), "PNG")
    return str(path)


def a_picture_recipe_loaded(step_image, sequence_image=None):
    """Main: 'Pictured' (step_image), 'Bare' (none)."""
    rows = (
        StepSummary(
            step_id=uuid4(), step_name="Pictured", description="Has one.", image_path=step_image
        ),
        StepSummary(step_id=uuid4(), step_name="Bare", description="Has none."),
    )
    return RecipeLoaded(
        recipe_name="Pictures",
        recipe_version="1.0.0",
        main_sequence="Main",
        sequences=(SequenceSummary(sequence_name="Main", steps=rows, image_path=sequence_image),),
    )


def start_picture_run(instance, inbox, event):
    from pypts.messages.run_events import SequenceStarted

    inbox.send(event)
    inbox.send(RunStarted(recipe_name="Pictures", recipe_description=""))
    inbox.send(SequenceStarted(sequence_name="Main"))
    instance.poll_core()


def step_started(step):
    from pypts.messages.run_events import StepStarted

    return StepStarted(step_id=step.step_id, step_name=step.step_name)


def test_a_step_picture_shows_while_it_runs_and_nothing_after(gui, tmp_path):
    instance, _outbox, inbox = gui
    image = a_real_png(tmp_path / "probe.png")
    event = a_picture_recipe_loaded(image)
    pictured, bare = event.sequences[0].steps
    start_picture_run(instance, inbox, event)
    panel = instance.center.interaction
    assert not panel.is_showing_picture_area(), "nothing running yet has a picture"

    inbox.send(step_started(pictured))
    instance.poll_core()
    assert panel._current_image_path == image
    assert not panel.is_showing_no_image()

    inbox.send(finished(pictured))
    inbox.send(step_started(bare))
    instance.poll_core()
    assert not panel.is_showing_picture_area()
    assert panel.run_result_shown() is None


def test_the_header_names_the_running_step_for_the_whole_run(gui, tmp_path):
    from pypts.hmi.gui.run_header import LIVE_HEADING

    instance, _outbox, inbox = gui
    event = a_picture_recipe_loaded(a_real_png(tmp_path / "probe.png"))
    pictured, bare = event.sequences[0].steps
    panel = instance.center.interaction
    inbox.send(event)
    instance.poll_core()
    assert not panel.is_showing_header(), "no header outside a run"

    start_picture_run(instance, inbox, event)
    inbox.send(step_started(pictured))
    instance.poll_core()
    header = panel.run_header
    assert panel.is_showing_header()
    assert header.heading_label.text() == LIVE_HEADING
    assert header.step_label.text() == "Pictured"
    assert header.description_label.text() == "Has one."
    assert header.is_ticking()

    inbox.send(finished(pictured))
    inbox.send(step_started(bare))
    instance.poll_core()
    assert header.step_label.text() == "Bare"
    assert "1 PASS" in header.info_label.text()
    assert "Step 0:0" in header.info_label.text()


def test_the_live_card_shows_a_running_chip_and_no_results_yet(gui, tmp_path):
    from pypts.hmi.gui.run_header import NO_RESULTS_YET_TEXT, RUNNING_TEXT

    instance, _inbox, _pictured, _bare = a_run_past_the_first_step(gui)

    card = instance.center.interaction.run_header
    assert card.state_text() == RUNNING_TEXT
    assert card.results_label.text() == NO_RESULTS_YET_TEXT
    assert card.error_label.isHidden()


def test_between_steps_the_card_has_no_chip(gui, tmp_path):
    instance, _outbox, inbox = gui
    start_picture_run(instance, inbox, a_picture_recipe_loaded(None))

    card = instance.center.interaction.run_header
    assert card.step_label.text() == "-"
    assert card.state_text() == ""
    assert card.results_label.isHidden()


def test_a_step_without_a_picture_shows_its_sequence_picture(gui, tmp_path):
    instance, _outbox, inbox = gui
    fixture = a_real_png(tmp_path / "fixture.png")
    event = a_picture_recipe_loaded(None, sequence_image=fixture)
    start_picture_run(instance, inbox, event)

    inbox.send(step_started(event.sequences[0].steps[1]))
    instance.poll_core()

    panel = instance.center.interaction
    assert panel._current_image_path == fixture


def test_a_missing_picture_shows_no_image_available(gui, tmp_path):
    instance, _outbox, inbox = gui
    event = a_picture_recipe_loaded(str(tmp_path / "gone.png"))
    start_picture_run(instance, inbox, event)

    inbox.send(step_started(event.sequences[0].steps[0]))
    instance.poll_core()

    panel = instance.center.interaction
    assert panel.is_showing_no_image()
    assert panel.current_pixmap() is not None
    assert not panel.current_pixmap().isNull()

    # Under it: which file, and what to check.
    assert panel.is_showing_missing_image_text()
    text = panel.missing_image_label.text()
    assert "could not be found" in text
    assert str(tmp_path / "gone.png") in text
    assert "image_path in the recipe" in text

    inbox.send(finished(event.sequences[0].steps[0]))
    inbox.send(step_started(event.sequences[0].steps[1]))
    instance.poll_core()
    assert not panel.is_showing_picture_area()
    assert not panel.is_showing_missing_image_text()


def test_a_file_that_is_not_a_picture_says_so(gui, tmp_path):
    instance, _outbox, inbox = gui
    not_a_picture = tmp_path / "notes.png"
    not_a_picture.write_text("not an image", encoding="utf-8")
    event = a_picture_recipe_loaded(str(not_a_picture))
    start_picture_run(instance, inbox, event)

    inbox.send(step_started(event.sequences[0].steps[0]))
    instance.poll_core()

    panel = instance.center.interaction
    assert panel.is_showing_no_image()
    assert "could not be shown as a picture" in panel.missing_image_label.text()


def test_no_explanation_under_a_picture_that_loads(gui, tmp_path):
    instance, _outbox, inbox = gui
    event = a_picture_recipe_loaded(a_real_png(tmp_path / "probe.png"))
    start_picture_run(instance, inbox, event)

    inbox.send(step_started(event.sequences[0].steps[0]))
    instance.poll_core()

    assert not instance.center.interaction.is_showing_missing_image_text()


def test_the_header_shows_the_last_failure(gui, tmp_path):
    instance, _outbox, inbox = gui
    event = a_picture_recipe_loaded(None)
    pictured, bare = event.sequences[0].steps
    start_picture_run(instance, inbox, event)

    inbox.send(finished(pictured, ResultType.FAIL))
    inbox.send(step_started(bare))
    instance.poll_core()

    info = instance.center.interaction.run_header.info_label.text()
    assert "1 FAIL" in info
    assert "Last failure: Pictured" in info


def test_the_logo_comes_back_when_the_run_ends(gui, tmp_path):
    instance, _outbox, inbox = gui
    event = a_picture_recipe_loaded(a_real_png(tmp_path / "probe.png"))
    start_picture_run(instance, inbox, event)
    inbox.send(step_started(event.sequences[0].steps[0]))
    inbox.send(RunFinished(result=ResultType.PASS, outcomes=()))
    instance.poll_core()

    panel = instance.center.interaction
    assert panel.is_showing_logo()
    assert not panel.is_showing_header()
    assert not panel.run_header.is_ticking()


def test_a_passed_run_ends_on_the_passed_logo(gui, tmp_path):
    from pypts.hmi.gui.resources import RUN_PASSED_IMAGE

    instance, _outbox, inbox = gui
    start_picture_run(instance, inbox, a_picture_recipe_loaded(None))
    panel = instance.center.interaction
    assert panel.run_result_shown() is None, "not while the run is on"

    inbox.send(RunFinished(result=ResultType.PASS, outcomes=()))
    instance.poll_core()

    assert panel.run_result_shown() == RUN_PASSED_IMAGE
    assert panel.current_pixmap() is not None
    assert not panel.current_pixmap().isNull()


def test_the_end_of_run_logo_carries_the_verdict_counts(gui, tmp_path):
    instance, _outbox, inbox = gui
    event = a_picture_recipe_loaded(None)
    pictured, bare = event.sequences[0].steps
    start_picture_run(instance, inbox, event)
    panel = instance.center.interaction
    inbox.send(step_started(pictured))
    inbox.send(finished(pictured, ResultType.PASS))
    inbox.send(step_started(bare))
    inbox.send(finished(bare, ResultType.DONE))
    instance.poll_core()
    assert not panel.is_showing_run_counts(), "not while the run is on"

    inbox.send(RunFinished(result=ResultType.PASS, outcomes=()))
    instance.poll_core()

    assert panel.is_showing_run_counts()
    assert panel.run_info_label.isHidden() is False
    assert panel.run_info_label.text().startswith("Recipe: ")
    assert "\nRun time: " in panel.run_info_label.text()
    assert panel.total_badge.text().startswith("<b style='font-size:16px'>2</b>")
    assert panel.count_badges[ResultType.PASS].text().startswith("<b style='font-size:16px'>1</b>")
    assert panel.count_badges[ResultType.DONE].text().startswith("<b style='font-size:16px'>1</b>")
    assert panel.count_badges[ResultType.FAIL].text().startswith("<b style='font-size:16px'>0</b>")

    start_picture_run(instance, inbox, event)
    assert not panel.is_showing_run_counts(), "the next run takes them away"
    assert panel.run_info_label.isHidden() is True


def test_a_failed_run_ends_on_the_failed_logo(gui, tmp_path):
    from pypts.hmi.gui.resources import RUN_FAILED_IMAGE

    instance, _outbox, inbox = gui
    start_picture_run(instance, inbox, a_picture_recipe_loaded(None))

    inbox.send(RunFinished(result=ResultType.FAIL, outcomes=()))
    instance.poll_core()

    assert instance.center.interaction.run_result_shown() == RUN_FAILED_IMAGE


def test_the_end_of_run_logo_goes_when_the_next_run_starts(gui, tmp_path):
    instance, _outbox, inbox = gui
    event = a_picture_recipe_loaded(None)
    start_picture_run(instance, inbox, event)
    inbox.send(RunFinished(result=ResultType.PASS, outcomes=()))
    instance.poll_core()

    start_picture_run(instance, inbox, event)
    inbox.send(RunFinished(result=ResultType.SKIP, outcomes=()))
    instance.poll_core()

    assert instance.center.interaction.run_result_shown() is None, "SKIP keeps the plain logo"


def test_the_end_of_run_logo_goes_when_a_recipe_is_loaded(gui, tmp_path):
    instance, _outbox, inbox = gui
    event = a_picture_recipe_loaded(None)
    start_picture_run(instance, inbox, event)
    inbox.send(RunFinished(result=ResultType.FAIL, outcomes=()))
    instance.poll_core()

    inbox.send(event)
    instance.poll_core()

    assert instance.center.interaction.run_result_shown() is None


def test_each_run_result_has_its_end_of_run_picture():
    from pypts.hmi.gui.center_view import run_result_image
    from pypts.hmi.gui.resources import RUN_FAILED_IMAGE, RUN_PASSED_IMAGE

    assert run_result_image(ResultType.PASS) == RUN_PASSED_IMAGE
    assert run_result_image(ResultType.DONE) == RUN_PASSED_IMAGE
    assert run_result_image(ResultType.FAIL) == RUN_FAILED_IMAGE
    assert run_result_image(ResultType.ERROR) == RUN_FAILED_IMAGE
    assert run_result_image(ResultType.STOP) == RUN_FAILED_IMAGE
    assert run_result_image(ResultType.SKIP) is None


def test_the_end_of_run_pictures_ship_with_the_package(qapp):
    from pypts.hmi.gui.resources import (
        RUN_FAILED_IMAGE,
        RUN_PASSED_IMAGE,
        load_run_result_pixmap,
    )

    for name in (RUN_PASSED_IMAGE, RUN_FAILED_IMAGE):
        pixmap = load_run_result_pixmap(name)
        assert pixmap is not None and not pixmap.isNull(), name


def test_a_prompt_keeps_the_header_on_the_step_that_asks(gui, tmp_path):
    instance, _outbox, inbox = gui
    event = a_picture_recipe_loaded(None)
    start_picture_run(instance, inbox, event)
    inbox.send(step_started(event.sequences[0].steps[1]))
    instance.poll_core()
    panel = instance.center.interaction

    instance.ask_user(UserPromptRequest(request_id=uuid4(), message="Ready?", options=("ok",)))
    assert panel.is_showing_header()
    assert panel.run_header.step_label.text() == "Bare"
    assert not panel.is_showing_picture_area()
    assert panel.message_label.text() == "Ready?"

    instance.center.option_buttons[0].click()
    assert panel.is_showing_header()
    assert not panel.is_showing_picture_area()


def test_a_prompt_without_a_picture_keeps_the_run_picture(gui, tmp_path):
    instance, _outbox, inbox = gui
    fixture = a_real_png(tmp_path / "fixture.png")
    event = a_picture_recipe_loaded(None, sequence_image=fixture)
    start_picture_run(instance, inbox, event)
    inbox.send(step_started(event.sequences[0].steps[1]))
    instance.poll_core()
    panel = instance.center.interaction

    instance.ask_user(UserPromptRequest(request_id=uuid4(), message="Ready?", options=("ok",)))
    assert panel._current_image_path == fixture


def test_a_prompt_with_a_picture_shows_it_then_the_run_view_returns(gui, tmp_path):
    instance, _outbox, inbox = gui
    event = a_picture_recipe_loaded(None)
    start_picture_run(instance, inbox, event)
    inbox.send(step_started(event.sequences[0].steps[1]))
    instance.poll_core()
    panel = instance.center.interaction
    led = a_real_png(tmp_path / "led.png")

    instance.ask_user(
        UserPromptRequest(request_id=uuid4(), message="LED on?", options=("yes",), image_path=led)
    )
    assert panel._current_image_path == led

    instance.center.option_buttons[0].click()
    assert not panel.is_showing_picture_area()


def test_a_text_question_without_a_picture_keeps_the_header(gui, tmp_path):
    instance, _outbox, inbox = gui
    event = a_picture_recipe_loaded(None)
    start_picture_run(instance, inbox, event)
    panel = instance.center.interaction

    instance.ask_user_text(UserTextRequest(request_id=uuid4(), message="Serial?"))
    assert panel.is_showing_header()
    assert not panel.is_showing_picture_area()


def test_switching_theme_keeps_the_header_on_screen(gui, tmp_path):
    instance, _outbox, inbox = gui
    event = a_picture_recipe_loaded(None)
    start_picture_run(instance, inbox, event)
    panel = instance.center.interaction
    assert panel.is_showing_header()

    instance.center.set_dark(True)

    assert panel.is_showing_header()


def test_elapsed_text_reads_minutes_then_hours():
    from pypts.hmi.gui.run_header import elapsed_text

    assert elapsed_text(0) == "0:00.0"
    assert elapsed_text(0.5) == "0:00.5"
    assert elapsed_text(2.3) == "0:02.3"
    # Cut down, not rounded: 0.99 s has not reached a second yet.
    assert elapsed_text(0.99) == "0:00.9"
    assert elapsed_text(247.9) == "4:07.9"
    assert elapsed_text(3727.25) == "1:02:07.2"
    assert elapsed_text(-5) == "0:00.0"


# --- Edit > Recipe Editor / Recipe Editor v2 ----------------------------------------


class _FakeProcess:
    pid = 1234


@pytest.mark.parametrize(
    ("action_name", "module"),
    [
        ("edit_recipe_action", "pypts.helper_applications.recipe_creator"),
        ("edit_recipe_v2_action", "pypts.helper_applications.recipe_editor"),
    ],
)
def test_the_edit_menu_starts_each_recipe_tool_on_the_loaded_recipe(
    gui, monkeypatch, action_name, module
):
    from pypts.hmi.gui import gui as gui_module

    instance, _outbox, _inbox = gui
    started: list[list[str]] = []

    def fake_popen(command):
        started.append(command)
        return _FakeProcess()

    monkeypatch.setattr(gui_module.subprocess, "Popen", fake_popen)
    instance._loaded_recipe_path = "C:/recipes/x.yml"

    getattr(instance.window, action_name).trigger()

    assert started == [[sys.executable, "-m", module, "C:/recipes/x.yml"]]


def test_view_hal_monitor_starts_the_monitor_window(gui, monkeypatch):
    """No recipe and no port on its command line: the monitor's default is CORE's port."""
    from pypts.hmi.gui import gui as gui_module

    instance, _outbox, _inbox = gui
    started: list[list[str]] = []

    def fake_popen(command):
        started.append(command)
        return _FakeProcess()

    monkeypatch.setattr(gui_module.subprocess, "Popen", fake_popen)
    instance._loaded_recipe_path = "C:/recipes/x.yml"

    instance.window.hal_monitor_action.trigger()

    assert started == [[sys.executable, "-m", "pyhal.monitor"]]


def test_a_hal_monitor_that_will_not_start_is_reported_not_raised(gui, monkeypatch):
    from pypts.hmi.gui import gui as gui_module

    instance, _outbox, _inbox = gui
    reported: list[str] = []

    def failing_popen(command):
        raise OSError("no such interpreter")

    def fake_report_problem(source, text, **kwargs):
        reported.append(text)

    monkeypatch.setattr(gui_module.subprocess, "Popen", failing_popen)
    monkeypatch.setattr(gui_module, "report_problem", fake_report_problem)

    instance.window.hal_monitor_action.trigger()

    assert reported == ["The HAL Monitor could not be started: no such interpreter"]


# --------------------------------------------------------------------------
# Looking back at a step (gui.md §19): a click on a step's name or Result
# during or after a run puts it in the header and shows the picture it had,
# or its card
# --------------------------------------------------------------------------


def click_step(instance, row):
    instance.step_table._clicked_cell(row, 0)


def a_run_past_the_first_step(gui, image=None):
    """Pictured finished PASS, Bare running."""
    instance, _outbox, inbox = gui
    event = a_picture_recipe_loaded(image)
    pictured, bare = event.sequences[0].steps
    start_picture_run(instance, inbox, event)
    inbox.send(step_started(pictured))
    inbox.send(finished(pictured))
    inbox.send(step_started(bare))
    instance.poll_core()
    return instance, inbox, pictured, bare


def test_a_click_before_any_run_looks_back_at_nothing(gui):
    instance, _outbox, inbox = gui
    inbox.send(a_picture_recipe_loaded(None))
    instance.poll_core()

    click_step(instance, 0)

    assert not instance.center.interaction.is_showing_review()


def test_a_finished_step_is_in_the_header_with_its_picture_until_the_next_step(gui, tmp_path):
    from pypts.hmi.gui.run_header import LIVE_HEADING, REVIEW_HEADING

    image = a_real_png(tmp_path / "probe.png")
    instance, inbox, pictured, bare = a_run_past_the_first_step(gui, image)
    panel = instance.center.interaction
    header = panel.run_header
    assert not panel.is_showing_picture_area()

    click_step(instance, 0)

    assert panel.is_showing_review()
    assert panel._current_image_path == image
    assert header.heading_label.text() == REVIEW_HEADING
    assert header.step_label.text() == "Pictured"
    assert header.state_text() == "PASS"
    assert header.info_label.text().startswith("Took ")

    inbox.send(finished(bare))
    instance.poll_core()
    assert panel.is_showing_review(), "only a step starting ends it"

    inbox.send(step_started(pictured))
    instance.poll_core()
    assert not panel.is_showing_review()
    assert header.heading_label.text() == LIVE_HEADING
    assert panel._current_image_path == image


def test_a_looked_back_step_shows_its_results_in_the_card(gui, tmp_path):
    instance, _outbox, inbox = gui
    event = a_picture_recipe_loaded(None)
    pictured, bare = event.sequences[0].steps
    start_picture_run(instance, inbox, event)
    inbox.send(step_started(pictured))
    inbox.send(
        StepFinished(
            outcome=StepOutcome(
                step_id=pictured.step_id,
                step_name=pictured.step_name,
                result=ResultType.FAIL,
                error_info="Too low.",
                outputs=(("voltage", "3.1"),),
                expectations=(("voltage", "range 11 .. 13"),),
            )
        )
    )
    inbox.send(step_started(bare))
    instance.poll_core()
    panel = instance.center.interaction

    click_step(instance, 0)

    card = panel.run_header
    assert not panel.is_showing_picture_area(), "it had no picture"
    assert card.step_label.text() == "Pictured"
    assert card.state_text() == "FAIL"
    assert card.info_label.text().startswith("Took ")
    assert card.error_label.text() == "Too low."
    assert card.results_label.text() == "outputs: voltage = 3.1 (range 11 .. 13)"


def test_a_step_with_nothing_recorded_says_so(gui, tmp_path):
    from pypts.hmi.gui.run_header import NO_VALUES_TEXT

    instance, _inbox, _pictured, _bare = a_run_past_the_first_step(gui)

    click_step(instance, 0)

    assert instance.center.interaction.run_header.results_label.text() == NO_VALUES_TEXT


def test_clicking_the_running_step_is_the_live_view(gui, tmp_path):
    instance, _inbox, _pictured, _bare = a_run_past_the_first_step(gui)
    panel = instance.center.interaction
    click_step(instance, 0)
    assert panel.is_showing_review()

    click_step(instance, 1)

    assert not panel.is_showing_review()
    assert panel.run_header.step_label.text() == "Bare"
    assert not panel.is_showing_picture_area()


def test_a_step_not_run_yet_says_so_on_its_chip(gui, tmp_path):
    from pypts.hmi.gui.run_header import PENDING_TEXT

    instance, _outbox, inbox = gui
    event = a_picture_recipe_loaded(None)
    pictured, _bare = event.sequences[0].steps
    start_picture_run(instance, inbox, event)
    inbox.send(step_started(pictured))
    instance.poll_core()

    click_step(instance, 1)

    card = instance.center.interaction.run_header
    assert card.state_text() == PENDING_TEXT
    assert card.info_label.isHidden(), "no duration before it has run"
    assert card.results_label.isHidden()


def a_group_recipe_loaded():
    """Main: 'Checks' calls 'Measure' and 'Fans' (-> 'Spin'), then 'After'."""
    rows = (
        StepSummary(step_id=uuid4(), step_name="Checks", description="", is_group=True),
        StepSummary(step_id=uuid4(), step_name="Measure", description="", depth=1),
        StepSummary(step_id=uuid4(), step_name="Fans", description="", depth=1, is_group=True),
        StepSummary(step_id=uuid4(), step_name="Spin <fast>", description="", depth=2),
        StepSummary(step_id=uuid4(), step_name="After", description=""),
    )
    return RecipeLoaded(
        recipe_name="Pictures",
        recipe_version="1.0.0",
        main_sequence="Main",
        sequences=(SequenceSummary(sequence_name="Main", steps=rows),),
    )


def test_a_looked_back_sequence_lists_every_step_under_it(gui):
    instance, _outbox, inbox = gui
    event = a_group_recipe_loaded()
    checks, measure, fans, spin, _after = event.sequences[0].steps
    start_picture_run(instance, inbox, event)
    inbox.send(step_started(checks))
    inbox.send(step_started(measure))
    inbox.send(
        StepFinished(
            outcome=StepOutcome(
                step_id=measure.step_id,
                step_name=measure.step_name,
                result=ResultType.FAIL,
                error_info="Too low.",
            )
        )
    )
    inbox.send(step_started(fans))
    inbox.send(step_started(spin))
    inbox.send(finished(spin))
    inbox.send(finished(fans))
    inbox.send(finished(checks, ResultType.FAIL))
    instance.poll_core()
    card = instance.center.interaction.run_header

    # Column 1: a group's name is its fold control.
    instance.step_table._clicked_cell(0, 1)

    assert card.step_label.text() == "Checks"
    assert card.state_text() == "FAIL"
    assert card.steps_heading_label.text() == "Steps: 1 PASS · 1 FAIL"
    assert not card.steps_area.isHidden()
    steps = card.steps_label.text()
    assert steps.index("Measure") < steps.index("Fans") < steps.index("Spin &lt;fast&gt;")
    assert "Too low." in steps
    assert "After" not in steps

    instance.step_table._clicked_cell(1, 1)

    assert card.step_label.text() == "Measure"
    assert card.steps_heading_label.isHidden()
    assert card.steps_area.isHidden()


def test_a_looked_back_sequence_takes_the_new_theme(gui):
    from pypts.hmi.gui.palette import get_palette

    instance, _outbox, inbox = gui
    event = a_group_recipe_loaded()
    checks, measure = event.sequences[0].steps[:2]
    start_picture_run(instance, inbox, event)
    inbox.send(step_started(checks))
    inbox.send(step_started(measure))
    inbox.send(finished(measure))
    inbox.send(step_started(event.sequences[0].steps[2]))
    instance.poll_core()
    card = instance.center.interaction.run_header
    instance.step_table._clicked_cell(0, 1)

    card.set_dark(True)

    assert get_palette(True).verdicts["PASS"].background in card.steps_label.text()


def test_a_question_ends_the_look_back(gui, tmp_path):
    instance, _inbox, _pictured, _bare = a_run_past_the_first_step(gui)
    click_step(instance, 0)
    panel = instance.center.interaction

    instance.ask_user(UserPromptRequest(request_id=uuid4(), message="Ready?", options=("ok",)))

    assert not panel.is_showing_review()
    assert panel.run_header.step_label.text() == "Bare"

    click_step(instance, 0)
    assert not panel.is_showing_review(), "the question needs the area"


def test_after_a_run_the_header_goes_and_a_click_brings_a_step_back(gui, tmp_path):
    image = a_real_png(tmp_path / "probe.png")
    instance, inbox, _pictured, _bare = a_run_past_the_first_step(gui, image)
    inbox.send(RunFinished(result=ResultType.PASS, outcomes=()))
    instance.poll_core()
    panel = instance.center.interaction
    assert not panel.is_showing_header()

    click_step(instance, 0)

    assert panel.is_showing_header()
    assert panel._current_image_path == image


def press_on(monkeypatch, watcher, widget):
    """Hand the watcher a mouse press that landed on `widget`."""
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication

    monkeypatch.setattr(QApplication, "widgetAt", staticmethod(lambda _point: widget))
    event = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        QPointF(1, 1),
        QPointF(1, 1),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    watcher.eventFilter(widget, event)


def test_a_click_outside_the_table_ends_the_look_back(gui, tmp_path, monkeypatch):
    instance, _inbox, _pictured, _bare = a_run_past_the_first_step(gui)
    watcher = instance.outside_click_watcher
    panel = instance.center.interaction
    click_step(instance, 0)
    assert watcher.is_watching()

    press_on(monkeypatch, watcher, instance.step_table.table.viewport())
    assert panel.is_showing_review(), "a click in the table is not outside it"

    press_on(monkeypatch, watcher, instance.center.log_panel)
    assert not panel.is_showing_review()
    assert not watcher.is_watching()
    assert panel.run_header.step_label.text() == "Bare"


def test_after_a_run_a_click_outside_returns_to_the_end_of_run_picture(
    gui, tmp_path, monkeypatch
):
    from pypts.hmi.gui.resources import RUN_PASSED_IMAGE

    instance, inbox, _pictured, _bare = a_run_past_the_first_step(gui)
    inbox.send(RunFinished(result=ResultType.PASS, outcomes=()))
    instance.poll_core()
    panel = instance.center.interaction
    click_step(instance, 0)

    press_on(monkeypatch, instance.outside_click_watcher, instance.center.log_panel)

    assert not panel.is_showing_review()
    assert not panel.is_showing_header()
    assert panel.run_result_shown() == RUN_PASSED_IMAGE


def test_the_watcher_lets_go_once_the_look_back_ends_another_way(gui, tmp_path, monkeypatch):
    instance, inbox, pictured, _bare = a_run_past_the_first_step(gui)
    watcher = instance.outside_click_watcher
    click_step(instance, 0)
    assert watcher.is_watching()

    inbox.send(step_started(pictured))
    instance.poll_core()
    press_on(monkeypatch, watcher, instance.step_table.table.viewport())

    assert not watcher.is_watching()


# --------------------------------------------------------------------------
# The graph in the right column (gui.md §18, §19): one more state of the one
# decider, drawn from <run_dir>/streams/<safe name>.csv
# --------------------------------------------------------------------------


def a_graph_recipe_loaded(graph="sine", graph_image=None):
    """Main: 'Watch' (graph, optionally also a picture), 'Bare' (none)."""
    rows = (
        StepSummary(
            step_id=uuid4(),
            step_name="Watch",
            description="Draws a stream.",
            image_path=graph_image,
            graph=graph,
        ),
        StepSummary(step_id=uuid4(), step_name="Bare", description="Has none."),
    )
    return RecipeLoaded(
        recipe_name="Graphs",
        recipe_version="1.0.0",
        main_sequence="Main",
        sequences=(SequenceSummary(sequence_name="Main", steps=rows),),
    )


def a_recorded_stream(run_dir, name="sine"):
    """A stream file written exactly as the engine writes one."""
    from pypts.stream_handler import StreamSession

    session = StreamSession(run_dir)
    stream = session.register(name, unit="V")
    stream.push([0.0, 1.0, 2.0], [0.0, 0.5, 1.0])
    session.close()


def a_center_running_graphs(qtbot, run_dir, event=None):
    """A CenterContent with a graph recipe loaded and its run started in `run_dir`."""
    from pypts.hmi.gui.center_view import CenterContent

    if event is None:
        event = a_graph_recipe_loaded()
    center = CenterContent()
    qtbot.addWidget(center)
    center.set_recipe(event)
    center.show_idle()
    center.run_started(str(run_dir))
    center.sequence_started("Main")
    watch, bare = event.sequences[0].steps
    return center, watch, bare


def graph_step_outcome(step, result=ResultType.PASS):
    return StepOutcome(step_id=step.step_id, step_name=step.step_name, result=result)


def test_graph_step_shows_graph_then_pops(qtbot, tmp_path):
    a_recorded_stream(tmp_path)
    center, watch, _bare = a_center_running_graphs(qtbot, tmp_path)
    panel = center.interaction

    center.step_started(watch.step_id)
    assert panel.is_showing_graph()
    assert panel.stream_graph.shown_name() == "sine"
    assert not panel.stream_graph.is_waiting()

    center.step_finished(graph_step_outcome(watch))
    assert not panel.is_showing_graph()
    assert not panel.is_showing_picture_area()


def test_graph_step_before_its_file_exists_waits(qtbot, tmp_path):
    center, watch, _bare = a_center_running_graphs(qtbot, tmp_path)

    center.step_started(watch.step_id)

    assert center.interaction.is_showing_graph()
    assert center.interaction.stream_graph.is_waiting()


def test_own_graph_wins_over_own_picture_on_screen(qtbot, tmp_path):
    image = a_real_png(tmp_path / "probe.png")
    a_recorded_stream(tmp_path)
    event = a_graph_recipe_loaded(graph_image=image)
    center, watch, _bare = a_center_running_graphs(qtbot, tmp_path, event)

    center.step_started(watch.step_id)

    assert center.interaction.is_showing_graph()
    assert center.interaction._current_image_path is None


def test_graph_step_without_run_dir_shows_no_picture(qtbot, tmp_path):
    center, watch, _bare = a_center_running_graphs(qtbot, "")
    panel = center.interaction

    center.step_started(watch.step_id)

    assert not panel.is_showing_graph()
    assert not panel.is_showing_picture_area()


def test_question_picture_wins_then_graph_returns(qtbot, tmp_path):
    a_recorded_stream(tmp_path)
    center, watch, _bare = a_center_running_graphs(qtbot, tmp_path)
    panel = center.interaction
    center.step_started(watch.step_id)
    led = a_real_png(tmp_path / "led.png")
    answers = []

    center.show_prompt(
        UserPromptRequest(request_id=uuid4(), message="LED on?", options=("yes",), image_path=led),
        answers.append,
    )
    assert not panel.is_showing_graph()
    assert panel._current_image_path == led

    center.option_buttons[0].click()
    assert answers == ["yes"]
    assert panel.is_showing_graph()
    assert panel.stream_graph.shown_name() == "sine"


def test_question_without_picture_keeps_graph(qtbot, tmp_path):
    a_recorded_stream(tmp_path)
    center, watch, _bare = a_center_running_graphs(qtbot, tmp_path)
    panel = center.interaction
    center.step_started(watch.step_id)

    center.show_prompt(
        UserPromptRequest(request_id=uuid4(), message="Ready?", options=("ok",)), lambda _v: None
    )

    assert panel.is_showing_graph()
    assert panel.message_label.text() == "Ready?"


def test_run_finished_tears_graph_down_and_shows_verdict(qtbot, tmp_path):
    from pypts.hmi.gui.resources import RUN_PASSED_IMAGE

    a_recorded_stream(tmp_path)
    center, watch, _bare = a_center_running_graphs(qtbot, tmp_path)
    panel = center.interaction
    center.step_started(watch.step_id)
    assert panel.is_showing_graph()

    center.run_finished(ResultType.PASS, "demo")

    assert not panel.is_showing_graph()
    assert panel.stream_graph.shown_name() is None
    assert panel.run_result_shown() == RUN_PASSED_IMAGE


def test_look_back_at_graph_step_draws_static_graph(qtbot, tmp_path):
    from pypts.stream_handler import stream_csv_path

    a_recorded_stream(tmp_path)
    center, watch, bare = a_center_running_graphs(qtbot, tmp_path)
    panel = center.interaction
    center.step_started(watch.step_id)
    center.step_finished(graph_step_outcome(watch))
    center.step_started(bare.step_id)
    center.step_finished(graph_step_outcome(bare))
    center.run_finished(ResultType.PASS, "demo")

    center.review_step(watch.step_id)
    assert panel.is_showing_review()
    assert panel.is_showing_graph()
    assert panel.stream_graph.shown_name() == "sine"

    center.close_review()
    assert not panel.is_showing_graph()

    stream_csv_path(tmp_path, "sine").unlink()
    center.review_step(watch.step_id)
    assert panel.is_showing_review()
    assert not panel.is_showing_graph()
    assert not panel.is_showing_picture_area()


def test_a_new_recipe_forgets_the_run_folder(qtbot, tmp_path):
    a_recorded_stream(tmp_path)
    center, watch, _bare = a_center_running_graphs(qtbot, tmp_path)
    center.step_started(watch.step_id)
    center.step_finished(graph_step_outcome(watch))
    center.run_finished(ResultType.PASS, "demo")
    center.review_step(watch.step_id)
    assert center.interaction.is_showing_graph()

    center.set_recipe(a_graph_recipe_loaded())

    assert not center.interaction.is_showing_graph()


def test_gui_graph_path_matches_container_for_unsafe_name(gui, tmp_path):
    from pypts.messages.run_events import SequenceStarted

    instance, _outbox, inbox = gui
    a_recorded_stream(tmp_path, "ch?1")
    event = a_graph_recipe_loaded(graph="ch?1")
    watch, _bare = event.sequences[0].steps
    inbox.send(event)
    inbox.send(RunStarted(recipe_name="Graphs", recipe_description="", run_dir=str(tmp_path)))
    inbox.send(SequenceStarted(sequence_name="Main"))
    inbox.send(step_started(watch))
    instance.poll_core()
    panel = instance.center.interaction

    assert panel.is_showing_graph()
    assert panel.stream_graph.shown_name() == "ch?1"
    assert not panel.stream_graph.is_waiting(), "the GUI found the file the container wrote"


def test_look_back_during_live_graph_returns_to_the_graph(qtbot, tmp_path):
    a_recorded_stream(tmp_path)
    center, watch, bare = a_center_running_graphs(qtbot, tmp_path)
    panel = center.interaction
    center.step_started(bare.step_id)
    center.step_finished(graph_step_outcome(bare))
    center.step_started(watch.step_id)
    assert panel.is_showing_graph()

    center.review_step(bare.step_id)
    assert center.is_reviewing()
    assert not panel.is_showing_graph()

    center.close_review()
    assert panel.is_showing_graph()
    assert panel.stream_graph.shown_name() == "sine"
