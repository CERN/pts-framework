# SPDX-FileCopyrightText: 2025 CERN <home.cern>
#
# SPDX-License-Identifier: LGPL-2.1-or-later

"""
Unit tests for the Report module (src/pypts/report/).

The Report is driven exactly as CORE drives it: messages on the real inbox,
one turn of poll_core(). The assertions are on disk - the CSV growing row by
row and the HTML appearing in the same run folder - because artefacts are the
module's whole output.
"""

import csv
import html
import json
import platform
import queue
import time
import uuid
from pathlib import Path

import pytest

from pypts.messages import QueueWrapper
from pypts.messages.common_messages import ModuleError, ResultType, StepOutcome
from pypts.messages.core_report_communication import (
    GenerateReport,
    ReportGenerated,
    ReportStopped,
    StopReport,
)
from pypts.messages.run_events import (
    RunFinished,
    RunMetadata,
    RunStarted,
    SequenceStarted,
    StepExecuted,
)
from pypts.report import report as report_module
from pypts.report.report import Report, rows_from_csv
from pypts.step.wait_step import WaitStep

A_RUN = RunStarted(recipe_name="Wait demo", recipe_description="Two short waits")


def build_report(tmp_path):
    """A Report told where to write, with no thread behind it."""
    return Report(
        to_core=QueueWrapper(queue.Queue()),
        from_core=QueueWrapper(queue.Queue()),
        output_dir=tmp_path,
    )


def drive(report, *messages):
    """Deliver messages the way CORE does: through the inbox and the loop."""
    for message in messages:
        report.inbox.send(message)
    report.poll_core()


def sent_to_core(report):
    """Everything the Report put on its outbox, in order."""
    return list(report.core.receive())


def a_step_executed(step_name="First wait", result=ResultType.DONE):
    step = WaitStep(step_name=step_name, wait_time="0")
    return StepExecuted(
        outcome=StepOutcome(step_id=step.id, step_name=step_name, result=result),
        step_type="WaitStep",
        inputs={"wait_time": "0.5"},
        outputs={"voltage": 3.3},
        started_at=1_760_000_000.5,
        duration_s=0.5,
    )


def the_one(run_dir, suffix):
    """The run's only file with this extension - its name depends on the run."""
    found = [path for path in run_dir.iterdir() if path.suffix == suffix]
    assert len(found) == 1, found
    return found[0]


def csv_rows(run_dir):
    with open(the_one(run_dir, ".csv"), newline="", encoding="utf-8") as csv_file:
        return list(csv.DictReader(csv_file))


# --------------------------------------------------------------------------
# The incremental CSV
# --------------------------------------------------------------------------

def test_run_started_creates_the_run_folder_and_the_csv(tmp_path):
    """One folder per run, created the moment the run starts, CSV inside."""
    report = build_report(tmp_path)

    drive(report, A_RUN)

    run_dirs = [path for path in tmp_path.iterdir() if path.is_dir()]
    assert len(run_dirs) == 1
    assert (run_dirs[0] / "report.csv").is_file()
    # The recipe's name is in the folder name, so a shelf of runs is readable.
    assert "Wait_demo" in run_dirs[0].name


def test_results_are_written_incrementally_not_only_at_the_end(tmp_path):
    """A run that dies mid-sequence must still leave the results it produced.

    Asserted by reading the file from disk after one step, with no RunFinished
    anywhere in sight - the row must already be there, flushed.
    """
    report = build_report(tmp_path)

    drive(report, A_RUN, SequenceStarted(sequence_name="Main"), a_step_executed())

    run_dir = next(path for path in tmp_path.iterdir() if path.is_dir())
    rows = csv_rows(run_dir)
    assert len(rows) == 1
    row = rows[0]
    assert row["recipe_name"] == "Wait demo"
    assert row["sequence_name"] == "Main"
    assert row["step_name"] == "First wait"
    assert row["step_type"] == "WaitStep"
    assert row["result"] == "DONE"
    assert json.loads(row["inputs"]) == {"wait_time": "0.5"}
    assert json.loads(row["outputs"]) == {"voltage": 3.3}
    assert row["duration_s"] == "0.5"


def test_each_step_appends_one_row(tmp_path):
    report = build_report(tmp_path)

    drive(
        report,
        A_RUN,
        SequenceStarted(sequence_name="Main"),
        a_step_executed("First wait"),
        a_step_executed("Second wait", result=ResultType.FAIL),
    )

    run_dir = next(path for path in tmp_path.iterdir() if path.is_dir())
    rows = csv_rows(run_dir)
    assert [row["step_name"] for row in rows] == ["First wait", "Second wait"]
    assert [row["result"] for row in rows] == ["DONE", "FAIL"]


# --------------------------------------------------------------------------
# The HTML report
# --------------------------------------------------------------------------

def test_generate_produces_html_and_answers_report_generated(tmp_path):
    report = build_report(tmp_path)

    drive(
        report,
        A_RUN,
        SequenceStarted(sequence_name="Main"),
        a_step_executed(),
        RunFinished(result=ResultType.DONE),
        GenerateReport(),
    )

    run_dir = next(path for path in tmp_path.iterdir() if path.is_dir())
    html_path = the_one(run_dir, ".html")
    html_text = html_path.read_text(encoding="utf-8")
    assert "Wait demo" in html_text
    assert "First wait" in html_text
    assert "DONE" in html_text

    generated = [m for m in sent_to_core(report) if isinstance(m, ReportGenerated)]
    assert len(generated) == 1
    assert generated[0].report_path == str(html_path)


def test_artifacts_are_grouped_in_one_run_folder(tmp_path):
    """Report and raw data per run, in a single traceable folder."""
    report = build_report(tmp_path)

    drive(report, A_RUN, a_step_executed(), RunFinished(result=ResultType.DONE), GenerateReport())

    run_dirs = [path for path in tmp_path.iterdir() if path.is_dir()]
    assert len(run_dirs) == 1
    names = sorted(path.name for path in run_dirs[0].iterdir())
    assert [Path(name).suffix for name in names] == [".csv", ".html"]
    # Same name, so the pair is obviously one run.
    assert Path(names[0]).stem == Path(names[1]).stem


def test_html_escapes_what_the_recipe_wrote(tmp_path):
    """Step data is untrusted text; a value must not become markup."""
    report = build_report(tmp_path)
    step = WaitStep(step_name="sneaky", wait_time="0")
    outcome = StepOutcome(step_id=step.id, step_name="<script>x</script>", result=ResultType.DONE)
    executed = StepExecuted(
        outcome=outcome,
        step_type="WaitStep",
        inputs={},
        outputs={},
        started_at=1_760_000_000.5,
        duration_s=0.0,
    )

    drive(report, A_RUN, executed, RunFinished(result=ResultType.DONE), GenerateReport())

    run_dir = next(path for path in tmp_path.iterdir() if path.is_dir())
    html_text = the_one(run_dir, ".html").read_text(encoding="utf-8")
    assert "<script>x</script>" not in html_text
    assert "&lt;script&gt;" in html_text


def test_html_escapes_the_run_level_values_too(tmp_path):
    """The header lines come from the recipe as well, not only the table."""
    report = build_report(tmp_path)
    run = RunStarted(
        recipe_name="Wait demo",
        recipe_description="Two short waits",
        recipe_version="1.0 <beta>",
    )

    drive(report, run, a_step_executed(), RunFinished(result=ResultType.DONE), GenerateReport())

    run_dir = next(path for path in tmp_path.iterdir() if path.is_dir())
    html_text = the_one(run_dir, ".html").read_text(encoding="utf-8")
    assert "<beta>" not in html_text
    assert "1.0 &lt;beta&gt;" in html_text


# --------------------------------------------------------------------------
# Run boundaries and robustness
# --------------------------------------------------------------------------

def test_two_runs_get_two_folders(tmp_path):
    """Two runs in the same second must not overwrite each other."""
    report = build_report(tmp_path)

    drive(report, A_RUN, RunFinished(result=ResultType.DONE))
    drive(report, A_RUN, RunFinished(result=ResultType.DONE))

    run_dirs = [path for path in tmp_path.iterdir() if path.is_dir()]
    assert len(run_dirs) == 2


def test_a_step_outside_a_run_is_survived(tmp_path):
    """A record with nowhere to go is dropped with a warning, never a crash.

    @catch_and_report_errors() would turn a crash into a ModuleError on the
    outbox, so "no ModuleError" is what asserts the drop was graceful.
    """
    report = build_report(tmp_path)

    drive(report, a_step_executed())

    assert [path for path in tmp_path.iterdir() if path.is_dir()] == []
    assert not [m for m in sent_to_core(report) if isinstance(m, ModuleError)]


def test_generate_without_a_run_answers_nothing(tmp_path):
    report = build_report(tmp_path)

    drive(report, GenerateReport())

    sent = sent_to_core(report)
    assert not [m for m in sent if isinstance(m, ReportGenerated)]
    assert not [m for m in sent if isinstance(m, ModuleError)]


def test_a_failed_run_dir_does_not_resurrect_the_previous_run(tmp_path, monkeypatch):
    """A run folder that cannot be created must not hand the run to the previous one.

    @catch_and_report_errors() swallows the failure, so if start_run() left the
    old run_dir/run_info/rows in place, this run's verdict would be stamped on
    the previous run and its report.html rewritten in the previous run's folder.
    """
    report = build_report(tmp_path)

    drive(
        report,
        A_RUN,
        SequenceStarted(sequence_name="Main"),
        a_step_executed(),
        RunFinished(result=ResultType.DONE),
        GenerateReport(),
    )
    first_run_dir = report.run_dir
    first_html = the_one(first_run_dir, ".html").read_text(encoding="utf-8")
    sent_to_core(report)  # drain what the first run said, so what follows is new

    def refuse_to_make_a_run_dir(reports_dir, recipe_name):
        raise OSError("disk says no")

    monkeypatch.setattr(report_module, "make_run_folder", refuse_to_make_a_run_dir)

    drive(
        report,
        RunStarted(recipe_name="Second recipe", recipe_description="After the failure"),
        SequenceStarted(sequence_name="Main"),
        a_step_executed("Step of the second run"),
        RunFinished(result=ResultType.FAIL),
        GenerateReport(),
    )

    assert report.run_dir is None
    assert the_one(first_run_dir, ".html").read_text(encoding="utf-8") == first_html
    sent = sent_to_core(report)
    # The decorator reports the OSError; nothing announces a report to the operator.
    assert [m for m in sent if isinstance(m, ModuleError)]
    assert not [m for m in sent if isinstance(m, ReportGenerated)]


def test_run_dir_name_is_capped_and_never_empty(tmp_path):
    """A pathological recipe name must still produce a folder that can be created.

    Non-ASCII letters pass isalnum() and survive the sanitising pass; only the
    length and the existence of the folder are asserted.
    """
    names = ["", "!!!", "x" * 250, "Wärme Prüfung"]
    for index, recipe_name in enumerate(names):
        output_dir = tmp_path / f"case_{index}"
        output_dir.mkdir()
        report = build_report(output_dir)

        drive(report, RunStarted(recipe_name=recipe_name, recipe_description=""))

        run_dirs = [path for path in output_dir.iterdir() if path.is_dir()]
        assert len(run_dirs) == 1
        assert len(run_dirs[0].name) <= len("YYYYMMDD_HHMMSS_") + 60
        assert (run_dirs[0] / "report.csv").is_file()


def test_report_stopped_is_sent_even_if_closing_the_csv_fails(tmp_path, monkeypatch):
    """
    Same guarantee as Sequencer.stop(): closing the CSV is file I/O, stop()
    swallows what it raises, and a CORE that never hears ReportStopped waits out
    its whole shutdown budget and then blames the Report for it.
    """
    report = build_report(tmp_path)

    def fails():
        raise OSError("the file would not close")

    monkeypatch.setattr(report, "close_csv", fails)

    drive(report, A_RUN, StopReport())

    assert report.running is False
    messages = sent_to_core(report)
    assert isinstance(messages[-2], ReportStopped)
    assert isinstance(messages[-1], ModuleError)
    # The boundary is handle_core_message now, not stop() itself; the traceback
    # in the same DEBUG record still names close_csv.
    assert messages[-1].operation == "Report.handle_core_message"


def test_a_loop_that_dies_still_reports_the_module_stopped(tmp_path, monkeypatch):
    """
    As in the Sequencer: the decorator is on `start()`, not on `main_loop()`, and
    a loop that dies still owes CORE the goodbye.
    """
    report = build_report(tmp_path)

    def the_loop_dies() -> None:
        raise RuntimeError("the loop fell over")

    monkeypatch.setattr(report, "main_loop", the_loop_dies)

    report.start()

    messages = sent_to_core(report)
    assert isinstance(messages[-2], ReportStopped)
    assert isinstance(messages[-1], ModuleError)
    assert messages[-1].operation == "Report.start"


def test_the_goodbye_is_sent_once_on_an_ordinary_shutdown(tmp_path):
    """The guard in send_goodbye(): stop() and start()'s finally both call it."""
    report = build_report(tmp_path)

    drive(report, StopReport())
    report.start()

    assert len([m for m in sent_to_core(report) if isinstance(m, ReportStopped)]) == 1


def test_stop_closes_the_csv_and_answers_report_stopped(tmp_path):
    report = build_report(tmp_path)

    drive(report, A_RUN, StopReport())

    assert report.csv_file is None
    assert report.running is False
    assert isinstance(sent_to_core(report)[-1], ReportStopped)


def test_report_output_path_comes_from_the_config_handler(tmp_path, monkeypatch):
    """Also: generated HTML must not land in the repository."""

    class FakeConfigHandler:
        def get_parameter(self, key):
            assert key == "paths.reports_dir"
            return tmp_path

    monkeypatch.setattr("pypts.report.report.ConfigHandler", FakeConfigHandler)

    report = Report(
        to_core=QueueWrapper(queue.Queue()),
        from_core=QueueWrapper(queue.Queue()),
    )

    assert report.output_dir == tmp_path


# --------------------------------------------------------------------------
# Run metadata: report.csv is the whole record of a run
# --------------------------------------------------------------------------

A_RUN_WITH_METADATA = RunStarted(
    recipe_name="Wait demo",
    recipe_description="Two short waits",
    recipe_version="1.2",
    pypts_version="0.2.2",
    metadata_names=("serial_number",),
)


def test_the_metadata_names_become_columns_from_the_first_row(tmp_path):
    """The names are known at run start even though the values are not."""
    report = build_report(tmp_path)

    drive(report, A_RUN_WITH_METADATA, a_step_executed())

    run_dir = next(path for path in tmp_path.iterdir() if path.is_dir())
    rows = csv_rows(run_dir)
    assert "meta_serial_number" in rows[0]
    assert "serial_number" not in rows[0]
    # Nothing has set it yet, so it is blank rather than absent.
    assert rows[0]["meta_serial_number"] == ""


def test_the_run_level_facts_are_on_every_row(tmp_path):
    """There is no second file, so a row carries everything about its run."""
    report = build_report(tmp_path)

    drive(
        report,
        A_RUN_WITH_METADATA,
        RunMetadata(values=(("serial_number", "SN-0042"),)),
        a_step_executed(step_name="First wait"),
        a_step_executed(step_name="Second wait"),
        RunFinished(result=ResultType.DONE),
    )

    run_dir = next(path for path in tmp_path.iterdir() if path.is_dir())
    for row in csv_rows(run_dir):
        assert row["recipe_name"] == "Wait demo"
        assert row["recipe_description"] == "Two short waits"
        assert row["recipe_version"] == "1.2"
        assert row["pypts_version"] == "0.2.2"
        assert row["meta_serial_number"] == "SN-0042"
        assert row["run_result"] == "DONE"
        assert row["run_started_at"]
        assert row["run_finished_at"]
        assert row["host_name"] == platform.node()
        assert row["platform"] == platform.platform()
        assert row["python_version"] == platform.python_version()


@pytest.mark.parametrize("name", ["result", "step_name", "run_result", "recipe_name"])
def test_a_metadata_global_named_like_a_report_column_overwrites_nothing(tmp_path, name):
    """
    A global called `result` once replaced every step's verdict when the run
    finished: a FAIL step read PASS. Metadata columns are prefixed, so the two
    can never share a column.
    """
    report = build_report(tmp_path)

    drive(
        report,
        RunStarted(recipe_name="demo", recipe_description="", metadata_names=(name,)),
        RunMetadata(values=((name, "PASS"),)),
        a_step_executed(step_name="Measure", result=ResultType.FAIL),
        RunFinished(result=ResultType.FAIL),
        GenerateReport(),
    )

    (row,) = csv_rows(report.run_dir)
    assert row["result"] == "FAIL"
    assert row["step_name"] == "Measure"
    assert row["run_result"] == "FAIL"
    assert row["recipe_name"] == "demo"
    assert row[f"meta_{name}"] == "PASS"


def test_rows_written_before_the_serial_was_known_are_backfilled(tmp_path):
    """The blanks are the price of writing as the run goes; this is the pass
    that fills them, and why the CSV needs no companion file."""
    report = build_report(tmp_path)

    drive(report, A_RUN_WITH_METADATA, a_step_executed(step_name="get_serial_number"))
    run_dir = next(path for path in tmp_path.iterdir() if path.is_dir())
    assert csv_rows(run_dir)[0]["meta_serial_number"] == ""

    drive(
        report,
        RunMetadata(values=(("serial_number", "SN-0042"),)),
        a_step_executed(step_name="Measure"),
        RunFinished(result=ResultType.PASS),
    )

    rows = csv_rows(report.run_dir)
    assert [row["meta_serial_number"] for row in rows] == ["SN-0042", "SN-0042"]
    assert [row["run_result"] for row in rows] == ["PASS", "PASS"]


def test_a_metadata_name_the_recipe_never_sets_stays_blank(tmp_path):
    """A convention, not a requirement: a run that ignores it is not an error."""
    report = build_report(tmp_path)

    drive(
        report,
        A_RUN_WITH_METADATA,
        a_step_executed(),
        RunFinished(result=ResultType.DONE),
    )

    rows = csv_rows(report.run_dir)
    assert rows[0]["meta_serial_number"] == ""
    assert [m for m in sent_to_core(report) if isinstance(m, ModuleError)] == []


def test_the_run_folder_keeps_its_name_at_the_end_of_the_run(tmp_path):
    """No rename: the run log is open inside the folder for the whole run."""
    report = build_report(tmp_path)

    drive(
        report,
        A_RUN_WITH_METADATA,
        RunMetadata(values=(("serial_number", "SN-0042"),)),
        a_step_executed(),
    )
    original = report.run_dir
    drive(report, RunFinished(result=ResultType.DONE))

    assert report.run_dir == original
    assert "SN_0042" not in original.name
    assert csv_rows(original)[0]["meta_serial_number"] == "SN-0042"


def test_the_report_writes_into_the_folder_the_sequencer_made(tmp_path):
    """RunStarted names the folder; the Report makes none of its own."""
    reports = tmp_path / "reports"
    reports.mkdir()
    run_dir = reports / "20261009_093012_demo"
    run_dir.mkdir()
    report = build_report(reports)

    drive(
        report,
        RunStarted(recipe_name="demo", recipe_description="", run_dir=str(run_dir)),
        SequenceStarted(sequence_name="Main"),
        a_step_executed(),
        RunFinished(result=ResultType.DONE),
        GenerateReport(),
    )

    assert [path.name for path in reports.iterdir()] == [run_dir.name]
    assert the_one(run_dir, ".csv").is_file()
    assert the_one(run_dir, ".html").is_file()


def test_the_html_header_shows_the_metadata(tmp_path):
    report = build_report(tmp_path)

    drive(
        report,
        A_RUN_WITH_METADATA,
        RunMetadata(values=(("serial_number", "SN-0042"),)),
        a_step_executed(),
        RunFinished(result=ResultType.DONE),
        GenerateReport(),
    )

    html_text = the_one(report.run_dir, ".html").read_text(encoding="utf-8")
    # The header names the global as the recipe does, not by its CSV column.
    assert "<dt>Serial number</dt><dd>SN-0042</dd>" in html_text
    assert "0.2.2" in html_text


def test_the_html_can_be_rebuilt_from_the_csv_alone(tmp_path):
    """One CSV, one report: no side-car file has to survive with it."""
    report = build_report(tmp_path)
    drive(
        report,
        A_RUN_WITH_METADATA,
        RunMetadata(values=(("serial_number", "SN-0042"),)),
        a_step_executed(step_name="First wait"),
        RunFinished(result=ResultType.DONE),
        GenerateReport(),
    )
    csv_path = the_one(report.run_dir, ".csv")

    # A fresh Report, told nothing about that run but where its CSV is.
    rebuilt = build_report(tmp_path)
    rebuilt.rows = rows_from_csv(csv_path)
    rebuilt.run_info = RunStarted(
        recipe_name="", recipe_description="", metadata_names=("serial_number",)
    )
    html_text = rebuilt.render_html()

    assert "Wait demo" in html_text
    assert "SN-0042" in html_text
    assert "First wait" in html_text
    assert "DONE" in html_text


# --------------------------------------------------------------------------
# File names: board id and start time
# --------------------------------------------------------------------------

def test_the_finished_files_are_named_after_the_board_and_the_start_time(tmp_path, monkeypatch):
    """The first `report_metadata` global and the moment the run started."""
    started = time.struct_time((2026, 10, 13, 14, 25, 30, 0, 286, -1))
    monkeypatch.setattr(report_module.time, "localtime", lambda *args: started)
    report = build_report(tmp_path)

    drive(
        report,
        A_RUN_WITH_METADATA,
        RunMetadata(values=(("serial_number", "SN-0042"),)),
        a_step_executed(),
        RunFinished(result=ResultType.DONE),
        GenerateReport(),
    )

    names = sorted(path.name for path in report.run_dir.iterdir())
    assert names == ["SN_0042_20261013_142530.csv", "SN_0042_20261013_142530.html"]


def test_only_the_first_metadata_global_names_the_files(tmp_path):
    report = build_report(tmp_path)

    drive(
        report,
        RunStarted(
            recipe_name="demo",
            recipe_description="",
            metadata_names=("board_id", "lot_number"),
        ),
        RunMetadata(values=(("board_id", "B7"), ("lot_number", "LOT9"))),
        a_step_executed(),
        RunFinished(result=ResultType.DONE),
        GenerateReport(),
    )

    html_name = the_one(report.run_dir, ".html").name
    assert html_name.startswith("B7_")
    assert "LOT9" not in html_name


def test_a_run_that_never_learned_its_board_id_is_named_by_time_alone(tmp_path):
    report = build_report(tmp_path)

    drive(
        report,
        A_RUN_WITH_METADATA,
        a_step_executed(),
        RunFinished(result=ResultType.DONE),
        GenerateReport(),
    )

    for suffix in (".csv", ".html"):
        assert the_one(report.run_dir, suffix).name.startswith("report_")


def test_a_run_that_dies_leaves_its_rows_in_report_csv(tmp_path):
    """The rename is at the end; until then the rows are where they always were."""
    report = build_report(tmp_path)

    drive(
        report,
        A_RUN_WITH_METADATA,
        RunMetadata(values=(("serial_number", "SN-0042"),)),
        a_step_executed(),
    )

    assert [path.name for path in report.run_dir.iterdir()] == ["report.csv"]


def test_a_csv_that_cannot_be_renamed_keeps_its_name(tmp_path, monkeypatch):
    """A cosmetic name is not worth an error: the results stay in report.csv."""
    report = build_report(tmp_path)

    def refuse(self, target):
        raise OSError("file is locked")

    monkeypatch.setattr(report_module.Path, "replace", refuse)

    drive(
        report,
        A_RUN_WITH_METADATA,
        RunMetadata(values=(("serial_number", "SN-0042"),)),
        a_step_executed(),
        RunFinished(result=ResultType.DONE),
    )

    assert report.csv_path == report.run_dir / "report.csv"
    assert csv_rows(report.run_dir)[0]["run_result"] == "DONE"
    assert not [m for m in sent_to_core(report) if isinstance(m, ModuleError)]


# --------------------------------------------------------------------------
# The HTML page
# --------------------------------------------------------------------------

def test_the_html_page_is_self_contained(tmp_path):
    """One file: the stylesheet, the script and the logo are all inside it."""
    report = build_report(tmp_path)

    drive(report, A_RUN, a_step_executed(), RunFinished(result=ResultType.DONE), GenerateReport())

    html_text = the_one(report.run_dir, ".html").read_text(encoding="utf-8")
    assert "<style>" in html_text
    assert "<script>" in html_text
    assert "data:image/png;base64," in html_text
    assert "<link" not in html_text
    assert "src=\"http" not in html_text


def test_the_html_metrics_count_steps_but_not_sequence_rows(tmp_path):
    report = build_report(tmp_path)
    sequence_row = StepExecuted(
        outcome=StepOutcome(step_id=uuid.uuid4(), step_name="Main", result=ResultType.FAIL),
        step_type="SequenceStep",
        inputs={},
        outputs={},
        started_at=1_760_000_000.5,
        duration_s=1.0,
    )

    drive(
        report,
        A_RUN,
        SequenceStarted(sequence_name="Main"),
        a_step_executed(step_name="Good", result=ResultType.PASS),
        a_step_executed(step_name="Bad", result=ResultType.FAIL),
        sequence_row,
        RunFinished(result=ResultType.FAIL),
        GenerateReport(),
    )

    html_text = the_one(report.run_dir, ".html").read_text(encoding="utf-8")
    assert '<div class="metric-value">2</div>' in html_text
    assert 'data-filter="FAIL"><span class="chip-count">1</span>' in html_text
    assert 'data-filter="PASS"><span class="chip-count">1</span>' in html_text
    # One group header for the sequence, and the verdict on the masthead.
    assert html_text.count('<tbody class="group">') == 1
    # The sequence's own row closes its group: its result goes on the header.
    assert "Sequence finished" not in html_text
    assert '<header class="masthead r-FAIL">' in html_text


def test_the_html_puts_step_values_in_a_collapsed_detail_row(tmp_path):
    report = build_report(tmp_path)

    drive(report, A_RUN, a_step_executed(), RunFinished(result=ResultType.DONE), GenerateReport())

    html_text = the_one(report.run_dir, ".html").read_text(encoding="utf-8")
    assert '<tr class="details" id="d0" hidden>' in html_text
    assert "&quot;voltage&quot;: 3.3" in html_text


def test_the_html_shows_the_environment(tmp_path):
    report = build_report(tmp_path)

    drive(report, A_RUN, a_step_executed(), RunFinished(result=ResultType.DONE), GenerateReport())

    html_text = the_one(report.run_dir, ".html").read_text(encoding="utf-8")
    assert html.escape(platform.node()) in html_text
    assert html.escape(platform.python_version()) in html_text


def test_the_report_verdict_colours_are_the_guis():
    """The page's --<verdict> / --<verdict>-bg pairs are the GUI's light chips."""
    from pypts.hmi.gui.palette import LIGHT_VERDICTS
    from pypts.report.html_report import PAGE_CSS

    for result_type in ResultType:
        chip = LIGHT_VERDICTS[result_type.name]
        name = result_type.name.lower()
        assert f"--{name}: {chip.text.lower()};" in PAGE_CSS
        assert f"--{name}-bg: {chip.background.lower()};" in PAGE_CSS


# --------------------------------------------------------------------------
# An engineering run: passes, previews, replaced attempts
# --------------------------------------------------------------------------


def an_attempt(step_id, step_name, result):
    """A StepExecuted for a given step id - the same step, run again in a later pass."""
    return StepExecuted(
        outcome=StepOutcome(step_id=step_id, step_name=step_name, result=result),
        step_type="WaitStep",
        inputs={},
        outputs={},
        started_at=1_760_000_000.5,
        duration_s=0.5,
    )


def test_an_engineering_run_stamps_each_row_with_its_pass(tmp_path):
    from pypts.messages.run_events import PassStarted, RunEnding

    report = build_report(tmp_path)
    measure = uuid.uuid4()
    drive(
        report,
        RunStarted(recipe_name="Wait demo", recipe_description="", keep_open=True),
        PassStarted(pass_number=1),
        SequenceStarted(sequence_name="Main"),
        an_attempt(measure, "Measure", ResultType.FAIL),
        PassStarted(pass_number=2),
        SequenceStarted(sequence_name="Main"),
        an_attempt(measure, "Measure", ResultType.PASS),
        RunEnding(),
        SequenceStarted(sequence_name="Main"),
        a_step_executed(step_name="Cleanup"),
        RunFinished(result=ResultType.PASS),
    )

    assert [row["pass"] for row in csv_rows(report.run_dir)] == ["1", "2", "end"]


def test_an_ordinary_run_is_pass_1_throughout(tmp_path):
    report = build_report(tmp_path)
    drive(report, A_RUN, a_step_executed(), RunFinished(result=ResultType.DONE))

    assert [row["pass"] for row in csv_rows(report.run_dir)] == ["1"]


def test_a_preview_keeps_the_csv_open_and_the_final_report_replaces_it(tmp_path):
    from pypts.messages.run_events import PassStarted

    report = build_report(tmp_path)
    drive(
        report,
        RunStarted(recipe_name="Wait demo", recipe_description="", keep_open=True),
        PassStarted(pass_number=1),
        a_step_executed(step_name="One"),
        GenerateReport(),
    )
    preview = the_one(report.run_dir, ".html").read_text(encoding="utf-8")
    assert "IN PROGRESS" in preview
    assert report.csv_writer is not None, "the CSV stays open for the passes to come"

    drive(
        report,
        PassStarted(pass_number=2),
        a_step_executed(step_name="Two"),
        RunFinished(result=ResultType.DONE),
        GenerateReport(),
    )

    final = the_one(report.run_dir, ".html").read_text(encoding="utf-8")
    assert "IN PROGRESS" not in final
    assert [row["step_name"] for row in csv_rows(report.run_dir)] == ["One", "Two"]


def test_a_preview_named_before_the_board_id_was_known_is_replaced(tmp_path):
    report = build_report(tmp_path)
    drive(
        report,
        RunStarted(
            recipe_name="Wait demo", recipe_description="", metadata_names=("serial_number",)
        ),
        a_step_executed(),
        GenerateReport(),
        RunMetadata(values=(("serial_number", "SN-7"),)),
        RunFinished(result=ResultType.DONE),
        GenerateReport(),
    )

    assert the_one(report.run_dir, ".html").name.startswith("SN_7_")


def test_the_html_counts_each_step_once_with_its_latest_result_that_was_not_skip(tmp_path):
    from pypts.messages.run_events import PassStarted

    report = build_report(tmp_path)
    measure = uuid.uuid4()
    other = uuid.uuid4()
    drive(
        report,
        RunStarted(recipe_name="Wait demo", recipe_description="", keep_open=True),
        PassStarted(pass_number=1),
        SequenceStarted(sequence_name="Main"),
        an_attempt(measure, "Measure", ResultType.FAIL),
        an_attempt(other, "Other", ResultType.PASS),
        PassStarted(pass_number=2),
        SequenceStarted(sequence_name="Main"),
        an_attempt(measure, "Measure", ResultType.PASS),
        an_attempt(other, "Other", ResultType.SKIP),
        RunFinished(result=ResultType.PASS),
        GenerateReport(),
    )

    html_text = the_one(report.run_dir, ".html").read_text(encoding="utf-8")
    assert '<div class="metric-value">2</div>' in html_text
    assert 'data-filter="PASS"><span class="chip-count">2</span>' in html_text
    assert 'data-filter="FAIL"' not in html_text
    assert html_text.count("Replaced by a later attempt:") == 2
    assert "Main &middot; pass 1" in html_text
    assert "Main &middot; pass 2" in html_text


def test_a_step_start_is_local_time_to_the_millisecond_without_a_zone():
    from pypts.report.report import step_start_text

    expected_seconds = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(1_760_000_000))
    assert step_start_text(1_760_000_000.123) == expected_seconds + ".123"
    assert step_start_text(1_760_000_000.9999) == expected_seconds + ".999"


def test_each_step_line_in_the_html_shows_when_the_step_started(tmp_path):
    report = build_report(tmp_path)
    drive(report, A_RUN, a_step_executed(), RunFinished(result=ResultType.DONE), GenerateReport())

    started = csv_rows(report.run_dir)[0]["started_at"]
    assert started.endswith(".500")
    html_text = the_one(report.run_dir, ".html").read_text(encoding="utf-8")
    assert f'<td class="col-started">{started}</td>' in html_text
    assert '<th class="col-started">Started</th>' in html_text
