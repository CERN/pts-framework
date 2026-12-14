<!--
SPDX-FileCopyrightText: 2026 CERN <home.cern>

SPDX-License-Identifier: CC-BY-SA-4.0
-->

# `pypts/messages` — the message catalogue

Context file for this module, in the sense of `CLAUDE.md` → *Module context files*.
It is the catalogue of **what each link carries**, plus the transport and the helpers beside
it. The communication model itself (who talks to whom, why only CORE routes) is summarised in
`CLAUDE.md` → *Architecture in one screen* (Messaging); the shutdown choreography is in `core/core.md`.

**Status: live contract.** Every message below has a sender and a receiver, except the
Report link's export pair (`ExportReport` / `ReportExported`, marked **STUB**) and
`SetStdoutEnabled`, which has a sending helper but no caller (*Open items*). Changing a
message, a union or a field means changing this file in the same commit.

## Files

| File | Owns |
|------|------|
| `__init__.py` | Re-exports only `QueueWrapper`, `UnhandledMessage`, `unhandled`. Import a message from the link module that owns it. |
| `queue_wrapper.py` | `QueueWrapper[Msg]`, `unhandled()`, `UnhandledMessage` — see *Transport* |
| `links.py` | The link names used in trace lines: `HMI_TO_CORE`, `CORE_TO_HMI`, `CORE_TO_SEQUENCER`, `SEQUENCER_TO_CORE`, `CORE_TO_REPORT`, `REPORT_TO_CORE`, `LOGGER_TO_CORE`, `ANY_TO_LOGGER`. Imports nothing. |
| `common_messages.py` | `ModuleError`, `Heartbeat` and the payloads `ErrorSeverity`, `ResultType`, `StepOutcome` |
| `run_events.py` | Run progress, operator commands about a run, the three operator questions, and the payloads `StepSummary`, `SequenceSummary` |
| `core_hmi_communication.py` | `HmiToCore` / `CoreToHmi` and the messages only that link carries |
| `core_sequencer_communication.py` | `CoreToSequencer` / `SequencerToCore`, `RunSequence`, `ForgetRecipe`, `StopSequencer`, `SequencerStopped` |
| `core_report_communication.py` | `CoreToReport` / `ReportToCore`, `GenerateReport`, `ExportReport`, `StopReport`, `ReportStopped`, `ReportGenerated`, `ReportExported` |
| `to_logger_communication.py` | `LoggerControl`: `SetStdoutEnabled`, `SwitchLogFile`, `StartRunLog`, `EndRunLog`, `StopLogger` |
| `logger_core_communication.py` | `LoggerToCore` — the Logger's `Heartbeat` to CORE, and nothing else. A plain alias (`LoggerToCore = Heartbeat`), not a union: a second message on this link makes it one |
| `blocking_messages.py` | `PendingRequests` — the waiting half of a request/response pair; see *Waiting for an answer* |

Every message is a plain **dataclass of plain values**. Each direction has a union type — that
union *is* the contract.

They were `frozen=True, slots=True` until September 2026, so that a message could not be
edited in flight and a typo in a field name was an error rather than a silent new attribute.
Both were dropped deliberately: the framework is the only thing that builds and forwards a
message, so that is now a rule the code keeps rather than one the type enforces. Two
consequences worth knowing — a message is no longer hashable (nothing puts one in a set or
uses one as a dict key today), and Core forwards the *same object* on the two in-process
links, so a handler that mutated one would change what the other recipient sees.

Legend: **CMD** an instruction to one recipient, which may be refused · **EVT** a fact that
has already happened · **STUB** declared, nothing sends or carries it out yet.

Every message marked **STUB** here also carries a `NOT SENT YET` comment in the source, on the
dataclass and again on the branch that receives it. The marker means one specific thing:
**declared, routed and matched; nothing constructs the message.** Only the Report
link's export pair (`ExportReport` / `ReportExported`) is in that state today — and
`ExportReport`'s receiver, `Report.export_report()`, is itself a stub that only logs a
WARNING that exporting is not available yet.
`SetConfigParameter` left the set in September 2026, when the GUI's Settings dialog started
sending it. Grep for it to find the set:

```bash
grep -rn "NOT SENT YET" src/pypts
```

The receivers were built ahead of the senders deliberately — the Sequencer, CORE, the CLI and
the GUI all had to agree on the contract before the engine existed — and `mypy` plus
`test_messages.py` keep every branch honest until the sender arrives. Delete the marker in the
same change that starts sending the message.

---

## Transport — `queue_wrapper.py`

One class carries every link. It wraps *anything* with `put()` and `get_nowait()`, and that
is the whole reason one class serves both kinds of boundary: the launcher hands out a
`multiprocessing.Queue` for HMI ↔ CORE, for Logger → CORE and for the Logger's own queue,
and CORE hands out plain `queue.Queue` to the Sequencer and the Report. No module ever learns which one it holds.

Nothing blocks. Each module polls its inboxes from an event loop, so `receive()` takes what
is there at that moment and returns; a message sent between two ticks arrives on the next.
`DEFAULT_BATCH = 64` caps one `receive()` so a busy link cannot starve the other inboxes the
same loop tick has to service.

**The trace.** `send()` and `receive()` each log one line at `TRACE` (5, below DEBUG; defined
in `logger/levels.py`), so a run log at TRACE holds every message twice — once where it was sent, once where it was taken off the queue. The
pair is the point: *sent but never received* is the failure worth seeing, and it is invisible
to anything that only logs on arrival. Because the trace sits on the one object every message
already passes through, no module has to remember to log and no new message can escape it.

The line names the **link**, not the sender — which is the only thing identifying the
Sequencer and the Report in the log at all, since they are threads of the Core process and
`%(processName)s` reads `Core` for their records too.

Two details that look like accidents and are not:

- `_trace` is obtained with `logging.getLogger()` rather than imported from `logger/log.py`,
  because `log.py` imports this module — importing it back would be a cycle. `TRACE` comes
  from `logger/levels.py`, which imports nothing of pypts for the same reason.
- The trace line precedes the `put()`, so a message that then fails to pickle is still
  recorded; `sent` is incremented after, so a failed send is not counted as a delivery.

`sent` / `received` belong to the **holder, not the link**. A wrapper pickled into a child
process gives the child its own copy; the Sequencer and the Report are threads, so they share
CORE's object. For a whole-system view, read the trace in the run log instead.

---

## Shared vocabulary — `common_messages.py` and `run_events.py`

A type lives here when more than one link uses it: either every module sends it, or CORE
*forwards* it from one link to another. Forwarding matters — CORE relays the same object
rather than repacking it into a dict, which is how the old code lost the severity enum on
every hop.

### Messages and payloads

Both files hold two kinds of type, and the **Kind** column below is where they part:

- **`CMD` / `EVT` — a message.** A member of a link union. `QueueWrapper.send()` takes it,
  a handler answers it with a `case`, `mypy` counts it towards exhaustiveness, and
  `EXAMPLES` in `test_messages.py` must have one.
- **`—` — a payload.** Only ever a *field* of a message. It reaches no union, no handler
  and no `EXAMPLES` entry. `StepOutcome` is the clearest case: it is not a message, it is
  what `StepFinished`, `StepExecuted` and `RunFinished` are made of.

Nothing in the syntax separates them — both are plain dataclasses sitting in the same file
— so each file carries a `# --- Payloads: … ---` banner over its payload block and each
payload's docstring opens by naming the messages that carry it. Five types are payloads:
`ErrorSeverity`, `ResultType`, `StepOutcome` (`common_messages.py`) and `StepSummary`,
`SequenceSummary` (`run_events.py`). `test_no_payload_is_on_a_union` fails if one ever
reaches a union, which is what stops those comments from quietly going stale.

| Type | Kind | Meaning |
|---|---|---|
| `Heartbeat(source, timestamp)` | EVT | Proof the sender's event loop is still turning. `source` travels on the message so one CORE handler serves all four links (the Sequencer's, the Report's, the HMI's and the Logger's). It also travels **one way back**, CORE→HMI, which is why it is on five unions and not four: the HMI is the only module in a process of its own that can still be running with nothing at the other end of its link. The Logger, in a process of its own too, is not sent one: it is stopped by the launcher after CORE has left, and it needs CORE for nothing. The Sequencer and the Report are threads of CORE's process and die with it, so neither is sent one — a second and third reverse direction would watch for something that cannot happen and double the trace traffic doing it. |
| `ModuleError(source, severity, message, exception, traceback, operation, error_type)` | EVT | A failure the sender wants CORE to know about. Sent by the two decorators in `utilities/error_handling.py` for what nobody expected, and by `report_error()` / `report_problem()` from a raise site that recognised the failure itself and rated it. `operation` names the method (`"Sequencer.poll_core"`), `error_type` the exception class — strings, because this crosses the pickled link. |
| `ErrorSeverity` · `ResultType` · `StepOutcome` | — | **Payloads.** Enums and the pickle-safe summary of one executed step. `ErrorSeverity` is a field of `ModuleError`; `ResultType` of `RunFinished`, `SequenceFinished` and `StepOutcome`; `StepOutcome` of `StepFinished`, `StepExecuted` and `RunFinished`. `StepOutcome` carries the step's `inputs`, `outputs` and `expectations` as tuples of `(name, text)` pairs (M-3, `step/step.md` §3.6): text, so it stays pickle-safe whatever a step returned, and pairs rather than a dict because a message is built from plain values, tuples and dataclasses only. `ResultType`'s integer order is load-bearing: a group aggregates to its highest member. |
| `StepSummary(step_id, step_name, description, depth=0, is_group=False, image_path=None, graph=None)` · `SequenceSummary(sequence_name, steps, image_path=None)` | — | **Payloads**, in `run_events.py`. The rows a frontend draws before a run: `StepSummary` is a field of `SequenceSummary`, which is a field of `RecipeLoaded`. Rows are depth-first over called sequences: a row with `is_group` stands for a `Sequence` step and its own rows follow at `depth + 1`. `image_path` is the step's or sequence's picture, absolute (the recipe parser resolved it) and None when the recipe names none; the file may be missing — the parser warned, and the GUI draws "No image available" (`hmi/gui/gui.md` §18). `graph` is the step's `graph:` recipe key — the name of a live data stream, as written, or None. `image_path` is the only way a picture outside a prompt reaches a frontend: no message carries one during the run. Summaries, not the live `Step` and `Sequence` — those must never cross the HMI boundary. |
| `RecipeLoaded`, `RunStarted`, `RunFinished`, `SequenceStarted`, `SequenceFinished`, `StepStarted`, `StepFinished` | EVT | Run progress: emitted by the Sequencer and the step layer on every run, forwarded unchanged by CORE to the HMI. CORE also forwards `RunStarted`, `SequenceStarted` and `RunFinished` to the Report, which needs the run brackets for its folder and its rows (the full list of what the Report gets is under *CORE ↔ Report*). `RunStarted(recipe_name, recipe_description, recipe_version="", pypts_version="", metadata_names=(), run_dir="", run_log_path="", keep_open=False)`: `run_dir` is the run folder the Sequencer made and `run_log_path` the run log inside it (`""` when not made); the HMI client hands the latter to `follow_run_log()`. `RunStarted.keep_open` (default False) is True for the GUI's engineering run, which stays open across passes until `EndRun` (`sequencer/sequencer.md` → *Runs and passes*); its `RunFinished.outcomes` are each step's latest result that was not SKIP, and `result` their verdict. `RecipeLoaded` comes from CORE itself and carries the whole pickle-safe summary of the file — `main_sequence` plus a `SequenceSummary` per sequence holding `StepSummary(step_id, step_name, description)` rows — which is what fills a frontend's sequence chooser and pre-fills its step table. |
| `StepExecuted(outcome, step_type, inputs, outputs, started_at, duration_s, group_path="")` | EVT | The rich sibling of `StepFinished`, emitted by `Step.run()` right after it: everything the Report writes about one executed step, including the resolved inputs, the judged outputs, the measured duration and `group_path` — the sequences it ran inside, `Main/PowerCycle`. **Engine-internal**: it rides Sequencer→CORE and CORE→Report only, two links that never leave the Core process — it must never join the HMI unions, whose flat `StepOutcome` is the projection that crosses the boundary. |
| `UserPromptRequest/Response`, `UserTextRequest/Response`, `UserPathRequest/Response` | EVT | The three questions the engine asks the operator, joined by a `request_id` the asker generates. All three are live end to end: `UserInteractionStep` asks the first (a choice between the recipe's buttons: `UserPromptRequest(request_id, message, options=(), image_path=None)`, answered by `UserPromptResponse(request_id, choice)`), `UserWriteStep` the second (a line of typed text: `UserTextRequest(request_id, message, image_path=None)`, answered by `UserTextResponse(request_id, text)`; `choice` and `text` are None if declined), `UserLoadingStep` the third — `UserPathRequest(request_id, message, select, image_path)` with `select` `"file"` or `"folder"` (always lowercase), answered by `UserPathResponse(request_id, path)`, `path` None if declined. The frontend hooks are `HmiClient.ask_user_path()` (the default declines with a WARNING) and `answer_user_path()`. There is deliberately **no message for a particular question** — an earlier `SerialNumberRequest` hard-coded one, so the engine fetched the serial number of the unit under test whether or not the recipe wanted one. Asking is the recipe's job. |
| `PassStarted(pass_number)` · `PassFinished(pass_number, result, outcomes=())` · `RunEnding()` | EVT | An engineering run's passes and its end, sent by the Sequencer for a `keep_open` run only - an ordinary run sends none of them. `PassStarted` follows `RunStarted` at once for pass 1 and opens every later pass; `PassFinished` closes a pass (its own verdict and real steps) and the run stays open; `RunEnding` says the run is closing - its whole teardown runs now, then `RunFinished`. CORE forwards all three to the HMI, and `PassStarted` and `RunEnding` to the Report as well (the `pass` of the rows that follow); behind `PassFinished` it asks the Report for a preview (`GenerateReport`). Hooks `show_pass_started()`, `show_pass_finished()`, `show_run_ending()`. |
| `EndRun()` | CMD | Close the open engineering run: its teardown, its devices, its final report. Defined in `run_events.py` because it rides two links, like `StopSequence`: the GUI's End run button sends it (`HmiClient.end_run()`) and CORE relays the same object to the Sequencer. Asked during a pass, the run ends after it; with no engineering run open it does nothing. Confirmed by `RunEnding`, then `RunFinished`. **GUI only.** |
| `RunPaused(step_name, position, total)` · `RunResumed()` | EVT | The operator's hold, confirmed. `RunPaused` is sent by the Sequencer when the hold actually **begins** — after the step that was running when Pause was pressed has finished — and names the main step the run is held before (`position`/`total` count main steps, 1-based). `RunResumed` is sent when a hold ends, by `ResumeSequence` or by `StopSequence`; never without a `RunPaused` before it. Never sent for teardown, which always runs straight through. CORE relays both to the HMI only — the Report does not record holds. |
| `RunMetadata(values)` | EVT | What the run has learned about the unit on the bench: the globals the recipe named in its `report_metadata` header, as pairs, sent by the Sequencer whenever one appears or changes. The Report cannot read globals — it is a thread fed by events, while the globals live on the sequence thread — so the Sequencer wraps the Runtime's `emit` seam and sends them. CORE relays it to the Report (which stamps it on every CSV row) and to the HMI (whose top bar shows it). |

## CORE ↔ HMI — `core_hmi_communication.py` (a process boundary)

| `HmiToCore` (16) | Kind | Meaning |
|---|---|---|
| `LoadRecipe(recipe_path)` | CMD | Load and validate a recipe. CORE answers `RecipeLoaded` or `ModuleError`. |
| `UnloadRecipe()` | CMD | Forget the loaded recipe. CORE clears its copy, sends `ForgetRecipe` to the Sequencer and answers `RecipeUnloaded` — also when nothing was loaded. Not checked against a run: the frontend not offering it during one is the rule, as for `LoadRecipe`. **GUI only** (the toolbar's × and File → Unload Recipe). |
| `StartSequence(sequence_name, excluded_step_ids=(), keep_open=False)` | CMD | Run one named sequence of the loaded recipe. The two optional fields are the GUI's engineering mode: step UUIDs not to run (they record nothing), and True for an engineering run - the first such command opens it, every later one is another pass of it. |
| `EndRun()` | CMD | Close the open engineering run; see above. **GUI only.** |
| `StopSequence()` | CMD | Abort the running sequence; the application stays up. Defined in `run_events.py` because it rides two links: CORE relays the same object to the Sequencer, and the confirmation is the run's own `RunFinished(STOP)`. |
| `PauseSequence()` · `ResumeSequence()` | CMD | Hold the run before its next main step / end the hold (or cancel a pause whose hold has not begun). Defined in `run_events.py` and relayed unchanged, like `StopSequence`. Confirmed by `RunPaused` / `RunResumed`. If no main step is left the pause lapses — teardown is never held. **GUI only**: the CLI and the API do not send them. |
| `SetConfigParameter(key, value)` | CMD | Change one value in `config.ini`. CORE is the single runtime writer, so a frontend asks instead of writing; `value` is the text as the file spells it. Sent by the GUI's Edit → Settings dialog, one per changed key. CORE answers `ConfigParameterResult`. The next read of the file sees it; a value read once at start applies from the next start. |
| `RestoreDefaultConfig()` | CMD | Rewrite `config.ini` with the template defaults (`ConfigHandler.restore_default()`). Asked, not done by the frontend, for the same reason: CORE is the single runtime writer. Sent by the GUI's Settings → Advanced → Restore default settings. CORE answers `DefaultConfigRestored`; the GUI restarts pypts on an accepted answer so the defaults apply. `bench.ini` is never touched. |
| `ShutdownRequested(immediate=False)` | CMD | Shut the whole application down. `immediate=True` is the crash close: every module stopped at once, nothing waited for (the CLI's Ctrl+C; the *launcher*, on the same link, once the frontend has ended). |
| `HmiStopped()` | EVT | The frontend's loop has ended. The orderly close waits for it before CORE exits; the crash close does not. The launcher's `stop_core()` sends it too, before its crash-close request. |
| `UserPromptResponse`, `UserTextResponse`, `UserPathResponse` | EVT | The operator's answers; CORE relays them to the Sequencer. |
| `Heartbeat`, `ModuleError` | EVT | Shared vocabulary, as above. |

| `CoreToHmi` (24) | Kind | Meaning |
|---|---|---|
| `StopHmi()` | CMD | Close the frontend. It answers `HmiStopped`. |
| `RecipeUnloaded()` | EVT | CORE holds no recipe any more — the answer to `UnloadRecipe`. Hook `HmiClient.show_recipe_unloaded()`; the GUI returns to its startup look on it and switches the run log to a new file. |
| `ConfigParameterResult(key, value, accepted, reason)` | EVT | CORE's answer to one `SetConfigParameter`. `accepted` means the value is in the file now; otherwise nothing was written and `reason` says why (wrong type, unknown key, a read-only section, a file discarded at startup). `key`/`value` repeat the request so a frontend waiting on several answers can tell them apart. |
| `DefaultConfigRestored(accepted, reason)` | EVT | CORE's answer to `RestoreDefaultConfig`. `accepted` means the file holds the defaults now, in force from the next start; otherwise it was not rewritten and `reason` says why. Hook `HmiClient.show_default_config_restored()`; the GUI restarts on accepted and shows a refusal in its status line. |
| `StatusChanged(text)` | EVT | One line of free text for the frontend's status bar. Anything with structure has its own message now. **Not logged above DEBUG**: the fact behind it was already written to the run log by whichever module owns it, so logging the status text too would say it twice - see `logger/logging_rules.md` section 5. |
| `ModuleErrorReported(error)` | EVT | An error CORE decided the operator should see (severity above WARNING). |
| `ReportReady(report_path, report_dir)` | EVT | The run's report is on disk. Sent by CORE when the Report answers `ReportGenerated`; the structured sibling of the `StatusChanged` sent beside it. The GUI's Report button opens `report_path`, its Folder button `report_dir` (the run folder). |
| the 6 run events + `RecipeLoaded` + `PassStarted` + `PassFinished` + `RunEnding` + `RunPaused` + `RunResumed` + `RunMetadata` + the 3 requests | EVT | The 6 run events are forwarded from the Sequencer, unchanged, as are the three pass events, `RunPaused`, `RunResumed`, `RunMetadata` and the 3 requests; `RecipeLoaded` is built by CORE's `load_recipe()` itself. `RunMetadata` is what the GUI's top bar shows beside the recipe name, so the operator can see which unit the bench believes is in front of them. |
| `Heartbeat` | EVT | CORE's own, at 1 Hz, and the only message that travels this way for the frontend's benefit rather than the operator's. `HmiClient.check_core_is_alive()` watches it: quiet for 5 s is a WARNING, quiet for 15 s closes the window. Without it a CORE killed outright — or one whose event loop has wedged while the process stays up — leaves the frontend showing a run that stopped long ago, with nobody left to send it `StopHmi`. CORE keeps beating all through a shutdown for the same reason: the HMI is being stopped then, and must not read the silence as an engine that died under it. |

Everything on this link is **pickled**: it is the one link that still crosses a process
boundary. No live queues, no Qt objects, no device handles.
`tests/unit_tests/test_messages.py` round-trips every member of both unions and fails if
that stops being true.

## CORE ↔ Sequencer — `core_sequencer_communication.py` (thread of the Core process)

| Direction | Messages |
|---|---|
| `CoreToSequencer` (10) | **CMD** `RunSequence(recipe, sequence_name, excluded_step_ids=(), keep_open=False)` (the live, validated Recipe *and* the sequence to run; the last two copied from `StartSequence`; with an engineering run open, a `keep_open` one for the same recipe and sequence is its next pass - the one message carrying a rich object, allowed because this link never leaves the Core process; CORE owns the loaded recipe and hands it over per run, so the Sequencer keeps only its last run's) · `ForgetRecipe()` (the operator unloaded the recipe: drop the last run's recipe and the test modules loaded from files; refused with an ERROR while a sequence runs; an open engineering run is ended first; no answer) · `EndRun()` (close the open engineering run; relayed unchanged) · `StopSequence()` (abort the run, keep the module alive; defined in `run_events.py` - the operator sends it on HmiToCore and CORE relays the same object here) · `PauseSequence()` · `ResumeSequence()` (hold the run before its next main step / end the hold; relayed the same way) · `StopSequencer()` (shut the module down)<br>**EVT** `UserPromptResponse` · `UserTextResponse` · `UserPathResponse` — answers relayed back from the HMI |
| `SequencerToCore` (19) | **EVT** `SequencerStopped()` (on a shutdown, sent only once a running sequence has finished, an open engineering run has been ended, and its `RunFinished` is out) · the 6 run-progress events · `PassStarted` · `PassFinished` · `RunEnding` · `RunPaused` · `RunResumed` (routed to the HMI only) · `StepExecuted` (routed to the Report, never the HMI) · `RunMetadata` (routed to both) · the 3 operator requests · `Heartbeat` · `ModuleError` |

## CORE ↔ Report — `core_report_communication.py` (thread of the Core process)

| Direction | Messages |
|---|---|
| `CoreToReport` (10) | **EVT** `RunStarted` (names the run folder - `run_dir` - and opens the incremental CSV in it, its `metadata_names` deciding the columns) · `SequenceStarted` (names the rows that follow) · `StepExecuted` (one CSV row, flushed) · `RunMetadata` (the run's metadata globals, stamped on every row when the CSV is rewritten) · `RunFinished` (closes the CSV and backfills it) · `PassStarted` / `RunEnding` (an engineering run: the `pass` of the rows that follow - the pass number, or `end` for the final teardown) — all forwarded from the Sequencer<br>**CMD** `GenerateReport()` (sent by CORE right behind `RunFinished`, one queue, so the order is guaranteed; and behind an engineering run's `PassFinished`, for a preview of the run so far) · `ExportReport()` (STUB) · `StopReport()` |
| `ReportToCore` (5) | **EVT** `ReportStopped()` · `ReportGenerated(report_path)` (answers `GenerateReport`; CORE relays it to the operator as `ReportReady`) · `ReportExported(report_path)` (STUB) · `Heartbeat` · `ModuleError`<br>The paths are absolute, and they are new: the old notifications carried nothing, so CORE learned a report existed but not where. |

## Waiting for an answer — `blocking_messages.py`

`PendingRequests` joins a `User*Request` to its `User*Response` by `request_id`. Fully wired
in the Sequencer:

- **Asking** — `Sequencer.ask_operator()` (the step layer's `Runtime.ask` seam) runs on the
  *sequence worker thread*: `pending.start(request_id)` **before** sending the request (so a
  fast answer cannot be lost), then `pending.wait(request_id, should_abort=...)`.
- **Answering** — `Sequencer.deliver_response()` runs on the *event-loop thread* and calls
  `pending.return_caller(request_id, value)`; `False` means nobody was waiting and is logged.

`wait()` polls every `POLL_INTERVAL_S` (0.1 s) so an operator's Stop is honoured while a
question is on screen, gives up after `DEFAULT_TIMEOUT_S` (300 s; the constructor's
`timeout_s`, or `wait()`'s own `timeout_s` for one request), and always cancels its slot.
`wait()` on a `request_id` never `start()`ed raises `KeyError`. `cancel(request_id)` forgets a
request and is idempotent.
A timeout, an abort and a declined question all return `None` — deliberately the same to the
asker. **The thread that calls `wait()` must never be the one draining the inbox**, or the
answer cannot arrive.

## any → Logger — `to_logger_communication.py`

| `LoggerControl` (5) | Meaning |
|---|---|
| `SetStdoutEnabled(enabled)` | The Logger owns the console handler, so console echo is an application-wide message, not a local handler change. Its helper is `log.set_stdout_logging_enabled()`, which nothing in `src/` calls: the launcher starts the Logger with echo off and nothing turns it on (*Open items*). |
| `SwitchLogFile(log_file_path)` | Close the run log and carry on in a new file. Sent by the GUI (through `log.switch_log_file()`) when the operator unloads the recipe; the sender picks the path. Queued, so every record already on the queue lands in the old file. If the new file cannot be opened, the Logger keeps the old one and says so on stderr and, at ERROR, in that old file. While a run log is open it moves the remembered session log instead, and `EndRunLog` returns there. |
| `StartRunLog(log_file_path)` | Carry on in a run's own log, inside its run folder. Sent by the Sequencer (through `log.start_run_log()`) before `RunStarted`. The Logger remembers the file it was writing - the session log, wherever an unload has put it - and returns to it on `EndRunLog`. The sender's `get_log_path()` does not change. |
| `EndRunLog()` | Close the run log and carry on in the remembered session log, appending. Sent by the Sequencer (`log.end_run_log()`) after the run summary and before `RunFinished`. Without a run log open it changes nothing. |
| `StopLogger()` | Sent last, by the launcher. Queued rather than immediate, so everything already in flight is written first. |

## Logger → CORE — `logger_core_communication.py` (a process boundary)

| `LoggerToCore` (1) | Meaning |
|---|---|
| `Heartbeat` | The Logger's, at most once per `DEFAULT_INTERVAL_S`, source `LOGGER`. Sent from `Logger.main_loop()`, whose wait on the log queue is bounded by that interval, so a quiet run still beats and a Logger stuck in a write does not. CORE's `handle_logger_message()` feeds the watchdog, which ends the run on a silent Logger like on any module (`core/core.md` → *Heartbeats*). A `multiprocessing.Queue`, built by the launcher. There is no CORE → Logger half beyond the log queue itself. |

---

## Open items on the catalogue

These are the things to settle when the message layer is revisited — the roadmap remains the
authority on when.

- **`SetStdoutEnabled` has no production sender.** `log.set_stdout_logging_enabled()` is
  called only by tests; the launcher hard-codes echo off (`launcher/startup.py`). Either a
  frontend starts sending it, or the message and its helper go.
- **A configuration change is not propagated.** `SetConfigParameter` is answered with
  `ConfigParameterResult`; a process that already read a value keeps it until the next
  start, by decision.
- **A response models one answer only — settled.** Some `old_code` interaction steps read
  a *second* value off the same response queue — a file path, a measured value, a
  (port, baudrate, IDN) triple. The rule is that each follow-up becomes its own request
  rather than an untyped extra read. `UserLoadingStep` was the case that needed it, and it
  follows the rule: the old "button, then path" pair is one `UserPathRequest` answered by
  one `UserPathResponse` carrying the path (see `step/step.md` §2.5). The IDN triple went
  with `UserWrite`'s dropped `ID` mode.
- **Now that the Sequencer is in-process**, the engine links no longer have to be
  pickle-safe. The choice was made with the first slice of the engine port: `RunSequence`
  carries the live `Recipe`, deliberately and documented on the message — and it does not
  apply to `core_hmi_communication`, which still crosses a process boundary and stays
  pickle-tested.
