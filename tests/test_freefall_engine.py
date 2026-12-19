"""The real `FreefallCoworkerEngine` (FREEFALL_PROVIDER=fake:demo, FREEFALL_DECIDER=local) behind
the HTTP API with the fake Meet driver, plus `X11CommandSink` in dry-run and with stubbed X tools.

`fake:demo` plays Freefall's dry-run script (say, move, click, `type "hello from Freefall"`,
done). Freefall's own SafetyGate asks before the `type` line (the focused element is unknown),
so every desktop task exercises the real approval path.
"""

from __future__ import annotations

import asyncio
import base64
import io
from typing import Any

import pytest

from conftest import is_subsequence, wait_until
from coworker.freefall_engine import FreefallCoworkerEngine, classify_task, map_risk
from coworker.x11_executor import X11CommandSink, is_fake_provider, xdotool_argv

DEMO_TYPED = 'type "hello from Freefall"'


@pytest.fixture
async def worker(make_worker):
    w = await make_worker()  # production wiring: FakeMeetDriver + real Freefall engine
    assert (await w.create()).status_code == 202
    await w.wait_status("in_meeting")
    await wait_until(lambda: w.recorder.find("engine_started"))
    assert isinstance(w.manager._sessions["sess_1"].engine, FreefallCoworkerEngine)
    return w


async def pending_approval(worker, *, exclude: set[str] = frozenset()) -> dict[str, Any]:
    async def check() -> bool:
        status = await worker.status()
        pending = status["pendingApproval"]
        return status["status"] == "awaiting_approval" and pending is not None and pending["id"] not in exclude

    await wait_until(check, message="no new pending approval")
    return (await worker.status())["pendingApproval"]


def events_of(recorder, event_type: str) -> list[dict[str, Any]]:
    return [e["event"] for e in recorder.find(event_type)]


def decoded(artifact: dict[str, Any]) -> bytes:
    content = base64.b64decode(artifact["contentBase64"])
    assert len(content) == artifact["sizeBytes"]
    return content


# ------------------------------------------------------------------ safety gate approvals


async def test_desktop_task_waits_for_approval_then_completes(worker):
    recorder = worker.recorder
    assert (await worker.post("/sessions/sess_1/command", {"text": "open the browser"})).status_code == 202

    approval = await pending_approval(worker)
    assert approval["action"] == DEMO_TYPED
    assert approval["risk"] in ("low", "medium", "high")
    assert approval["reason"]
    assert not recorder.find("task_completed")  # blocked on the human

    response = await worker.post(f"/sessions/sess_1/approvals/{approval['id']}", {"decision": "approve"})
    assert response.status_code == 200

    await wait_until(lambda: recorder.find("task_completed"))
    await worker.wait_status("in_meeting")
    completed = events_of(recorder, "task_completed")[0]
    assert completed["meta"]["status"] == "done" and completed["meta"]["dryRun"] is True

    actions = [e["meta"]["line"] for e in events_of(recorder, "action")]
    assert actions[-1] == DEMO_TYPED  # the approved line ran (in the dry-run sink)
    assert is_subsequence(
        ["task_queued", "task_started", "task_running", "approval_requested", "approval_resolved",
         "task_completed", "task_finished"],
        recorder.event_types(),
    )
    resolved = recorder.find("approval_resolved")[0]["event"]["meta"]
    assert resolved == {"approvalId": approval["id"], "decision": "approve", "reason": None}

    await wait_until(lambda: recorder.artifacts)
    run_report = recorder.artifacts[0]
    assert run_report["filename"].startswith("Co-worker-run-") and run_report["filename"].endswith(".md")
    assert run_report["mimeType"] == "text/markdown; charset=utf-8"
    text = decoded(run_report).decode()
    assert "Status: **done**" in text and "dry run" in text and DEMO_TYPED in text


async def test_denied_line_fails_the_task_and_next_task_still_works(worker):
    recorder = worker.recorder
    await worker.post("/sessions/sess_1/command", {"text": "open the browser"})
    first = await pending_approval(worker)
    response = await worker.post(f"/sessions/sess_1/approvals/{first['id']}", {"decision": "deny", "reason": "no"})
    assert response.json() == {"approvalId": first["id"], "decision": "deny"}

    await wait_until(lambda: recorder.find("task_failed"))
    failed = events_of(recorder, "task_failed")[0]
    assert failed["meta"]["status"] == "stopped"
    assert DEMO_TYPED not in [e["meta"]["line"] for e in events_of(recorder, "action")]
    await worker.wait_status("in_meeting")

    # Fresh kill switch and gate per run: a denial does not poison the next task.
    await worker.post("/sessions/sess_1/command", {"text": "open the browser again"})
    second = await pending_approval(worker, exclude={first["id"]})
    await worker.post(f"/sessions/sess_1/approvals/{second['id']}", {"decision": "approve"})
    await wait_until(lambda: recorder.find("task_completed"))
    assert events_of(recorder, "task_completed")[0]["meta"]["status"] == "done"
    assert [r["event"]["meta"]["decision"] for r in recorder.find("approval_resolved")] == ["deny", "approve"]


async def test_pause_during_pending_approval_denies_and_resume_completes(worker):
    recorder = worker.recorder
    await worker.post("/sessions/sess_1/command", {"text": "open the browser"})
    first = await pending_approval(worker)
    task_id = events_of(recorder, "task_queued")[0]["meta"]["taskId"]

    response = await worker.post("/sessions/sess_1/pause")
    assert response.json() == {"paused": True, "status": "paused"}
    status = await worker.status()
    assert status["status"] == "paused" and status["pendingApproval"] is None
    late = await worker.post(f"/sessions/sess_1/approvals/{first['id']}", {"decision": "approve"})
    assert late.status_code == 404  # the paused approval can no longer be granted
    resolved = recorder.find("approval_resolved")[0]["event"]["meta"]
    assert resolved["decision"] == "deny" and resolved["reason"] == "cancelled"
    await asyncio.sleep(0.2)
    assert not recorder.find("task_completed")
    assert DEMO_TYPED not in [e["meta"]["line"] for e in events_of(recorder, "action")]

    response = await worker.post("/sessions/sess_1/resume")
    assert response.status_code == 200 and response.json()["paused"] is False

    second = await pending_approval(worker, exclude={first["id"]})  # the interrupted task runs again
    await worker.post(f"/sessions/sess_1/approvals/{second['id']}", {"decision": "approve"})
    await wait_until(lambda: recorder.find("task_completed"))
    completed = events_of(recorder, "task_completed")[0]
    assert completed["meta"]["taskId"] == task_id
    assert completed["meta"]["status"] == "done"
    assert not recorder.find("task_failed")


async def test_stop_during_engine_approval_tears_down_cleanly(worker):
    await worker.post("/sessions/sess_1/command", {"text": "open the browser"})
    await pending_approval(worker)
    engine = worker.manager._sessions["sess_1"].engine
    response = await worker.post("/sessions/sess_1/stop")
    assert response.status_code == 200
    status = await worker.status()
    assert status["status"] == "left" and status["pendingApproval"] is None
    assert engine._stopped is True and not engine.queue
    assert engine._worker.done() and engine.capturer is not None
    assert not worker.recorder.find("task_completed")


# ------------------------------------------------------------------ transcript -> artifacts


async def test_wake_word_transcript_delivers_markdown_artifact(worker):
    recorder = worker.recorder
    chunks = [
        {"text": "Wir planen das Q3 Budget fuer Marketing.", "speaker": "Anna", "tsMs": 1000},
        {"text": "Bitte erstellt jemand eine Zusammenfassung als Dokument.", "speaker": "Ben", "tsMs": 2000},
        {"text": "Hey Coworker, erstelle bitte eine Zusammenfassung als Dokument", "speaker": "Ben", "tsMs": 3000},
    ]
    response = await worker.post("/sessions/sess_1/transcript", {"chunks": chunks})
    assert response.json() == {"accepted": 3}

    await wait_until(lambda: recorder.artifacts)
    await wait_until(lambda: recorder.find("task_completed"))
    detected = events_of(recorder, "task_detected")
    assert len(detected) == 1  # the request without a wake word did not start a task
    assert detected[0]["meta"]["speaker"] == "Ben"

    artifact = recorder.artifacts[0]
    assert artifact["filename"].endswith(".md")
    assert artifact["kind"] == "spec"
    assert artifact["mimeType"] == "text/markdown; charset=utf-8"
    assert artifact["sessionId"] == "sess_1" and artifact["meetingId"] == "meet_1"
    markdown = decoded(artifact).decode()
    assert markdown.startswith("# erstelle bitte eine Zusammenfassung als Dokument")
    assert "**Anna**: Wir planen das Q3 Budget" in markdown
    assert "Weekly sync" in markdown  # the session title
    assert recorder.find("artifact_published")[0]["event"]["meta"]["delivered"] is True


async def test_wake_word_transcript_delivers_xlsx_artifact(worker):
    from openpyxl import load_workbook

    recorder = worker.recorder
    chunks = [
        {"text": "=SUM(A1:A9) ist die Formel", "speaker": "Anna", "tsMs": 5},
        {"text": "Coworker, erstelle eine Excel Tabelle mit den Aufgaben", "speaker": "Ben", "tsMs": 9},
    ]
    await worker.post("/sessions/sess_1/transcript", {"chunks": chunks})
    await wait_until(lambda: recorder.artifacts)

    artifact = recorder.artifacts[0]
    assert artifact["filename"].endswith(".xlsx") and artifact["kind"] == "excel"
    assert artifact["mimeType"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    workbook = load_workbook(io.BytesIO(decoded(artifact)))
    assert workbook.sheetnames == ["Request", "Transcript"]
    rows = list(workbook["Transcript"].iter_rows(values_only=True))
    assert rows[0] == ("tsMs", "Speaker", "Text")
    assert rows[1] == (5, "Anna", "'=SUM(A1:A9) ist die Formel")  # never stored as a formula
    assert workbook["Request"]["A2"].value.startswith("erstelle eine Excel Tabelle")


async def test_pdf_request_delivers_markdown_and_pdf(worker):
    recorder = worker.recorder
    await worker.post("/sessions/sess_1/command", {"text": "Schreib einen Bericht als PDF"})
    await wait_until(lambda: len(recorder.artifacts) >= 2)
    by_ext = {a["filename"].rsplit(".", 1)[1]: a for a in recorder.artifacts}
    assert set(by_ext) == {"md", "pdf"}
    assert by_ext["pdf"]["mimeType"] == "application/pdf"
    assert decoded(by_ext["pdf"]).startswith(b"%PDF-1.4")


async def test_note_and_screenshot_commands(worker):
    recorder = worker.recorder
    await worker.post("/sessions/sess_1/command", {"text": "Mach eine Notiz: Budget ist genehmigt"})
    await wait_until(lambda: recorder.find("note"))
    note = recorder.find("note")[0]["event"]
    assert note["meta"]["title"] == "Note" and "Budget ist genehmigt" in note["meta"]["text"]

    await worker.post("/sessions/sess_1/command", {"text": "Mach einen Screenshot vom Desktop"})
    await wait_until(lambda: recorder.artifacts)
    shot = recorder.artifacts[0]
    assert shot["kind"] == "screenshot" and shot["mimeType"] == "image/png"
    assert decoded(shot).startswith(b"\x89PNG")


def test_classify_task_and_risk_mapping():
    assert classify_task("öffne das Dokument") == ("desktop", "notes")  # no create verb
    assert classify_task("erstelle eine Tabelle") == ("spreadsheet", "excel")
    assert classify_task("recherchiere die Konkurrenz") == ("markdown", "research")
    assert classify_task("write the meeting minutes") == ("markdown", "spec")
    assert classify_task("take a screenshot") == ("screenshot", "screenshot")

    class V:
        def __init__(self, risk):
            self.risk = risk

    assert [map_risk(V(r)) for r in (None, True, "x", float("nan"), 0.9, 4, 0.5, 2, 0.1, 0)] == [
        "high", "high", "high", "high", "high", "high", "medium", "medium", "low", "low",
    ]
    assert is_fake_provider("fake:demo") and is_fake_provider("FAKE") and not is_fake_provider("anthropic:x")


# ------------------------------------------------------------------ X11CommandSink


def make_frame(width: int = 1280, height: int = 800):
    from PIL import Image
    from freefall.types import DisplayGeometry, Frame

    out = io.BytesIO()
    Image.new("RGB", (width, height), (10, 20, 30)).save(out, format="JPEG")
    display = DisplayGeometry(0, 0.0, 0.0, float(width), float(height), 1.0)
    return Frame(jpeg=out.getvalue(), width=width, height=height, t=0.0, display=display)


def cmd(line: str):
    from freefall.commands import Command, parse_line

    parsed = parse_line(line)
    assert isinstance(parsed, Command), parsed
    return parsed


def new_sink(tmp_path, **kwargs) -> X11CommandSink:
    from freefall.clock import SessionClock

    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return X11CommandSink(clock=SessionClock(), work_dirs=(str(work),), **kwargs)


@pytest.fixture
def no_processes(monkeypatch):
    async def forbidden(*args, **kwargs):
        raise AssertionError(f"dry-run spawned a process: {args}")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)


async def test_dry_run_sink_records_events_and_never_spawns(tmp_path, no_processes):
    seen: list[str] = []
    sink = new_sink(tmp_path, provider="fake:demo", on_command=lambda c, r: seen.append(c.verb))
    assert sink.dry_run is True
    frame = make_frame()

    click = await sink.execute(cmd("click 100 50"), frame)
    assert click.error is None and click.injected is False
    assert [e.kind for e in click.events] == ["mouse_move", "mouse_down", "mouse_up"]

    typed = await sink.execute(cmd('type "hi"'), frame)
    assert typed.error is None and any(e.kind == "unicode" for e in typed.events)

    pressed = await sink.execute(cmd("press control+w"), frame)
    assert [(e.kind, e.key) for e in pressed.events if e.kind.startswith("key")] == [
        ("key_down", "control"), ("key_down", "w"), ("key_up", "w"), ("key_up", "control"),
    ]
    assert not sink.held.keys and sink.held.button is None

    opened = await sink.execute(cmd('open "LibreOffice Calc"'), frame)
    assert opened.error is None and opened.opened_app == "LibreOffice Calc"
    inside = tmp_path / "work" / "plan.xlsx"
    inside.write_bytes(b"x")
    assert (await sink.execute(cmd(f'open "{inside}"'), frame)).error is None
    assert sink.opened == ["LibreOffice Calc", str(inside)]

    copied = await sink.execute(cmd("copy 0 0 10 10"), frame)
    assert copied.error is None and sink.opened[-1].startswith("clipboard:image/png:")

    assert len(sink.posted) >= 7
    assert seen == ["click", "type", "press", "open", "open", "copy"]
    with pytest.raises(RuntimeError, match="dry-run"):
        await sink._run(["xdotool", "key", "a"])


@pytest.mark.parametrize(
    ("line", "error"),
    [
        ('open "/etc/passwd"', "outside the work folders"),
        ('open "mailto:boss@example.com"', "not available"),
        ('open "xterm"', "unknown app"),
        ('open "/tmp/../etc"', "outside the work folders"),
    ],
)
async def test_sink_refuses_opens_outside_the_allowlist(tmp_path, no_processes, line, error):
    sink = new_sink(tmp_path, provider="fake:demo")
    result = await sink.execute(cmd(line), make_frame())
    assert error in result.error
    assert sink.opened == []


async def test_sink_stops_before_sending_when_killed_or_paused(tmp_path, no_processes):
    from freefall.brain.loop import STOPPED_BEFORE_SEND

    sink = new_sink(tmp_path, provider="fake:demo")
    sink.killswitch.trigger("test")
    result = await sink.execute(cmd("click 1 1"), make_frame())
    assert result.error == STOPPED_BEFORE_SEND and sink.posted == []

    paused = new_sink(tmp_path, provider="fake:demo", is_paused=lambda: True)
    assert (await paused.execute(cmd('type "x"'), make_frame())).error == STOPPED_BEFORE_SEND
    # Non-input lines still flow (the Brain may say/done while stopped).
    assert (await paused.execute(cmd('say "hi"'), None)).error is None


class FakeProc:
    def __init__(self, returncode: int = 0, stderr: bytes = b"") -> None:
        self.returncode = returncode
        self._stderr = stderr

    async def communicate(self, stdin=None):
        return b"", self._stderr

    async def wait(self):
        return self.returncode

    def kill(self) -> None:
        pass


@pytest.fixture
def x_tools(monkeypatch):
    """Stub xdotool/xclip/soffice: record argv and env instead of running them."""
    calls: list[dict[str, Any]] = []
    state = {"returncode": 0, "installed": True}

    async def fake_exec(*argv, **kwargs):
        calls.append({"argv": list(argv), "env": kwargs.get("env"), "new_session": kwargs.get("start_new_session")})
        return FakeProc(state["returncode"], b"boom")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(
        "coworker.x11_executor.shutil.which", lambda name: f"/usr/bin/{name}" if state["installed"] else None
    )
    return calls, state


async def test_live_sink_posts_xdotool_commands(tmp_path, x_tools):
    calls, _ = x_tools
    sink = new_sink(tmp_path, provider="anthropic:claude", display_name=":42")
    assert sink.dry_run is False
    frame = make_frame()

    click = await sink.execute(cmd("click 100 50"), frame)
    assert click.error is None and click.injected is True
    argvs = [c["argv"] for c in calls]
    assert argvs[0][:3] == ["xdotool", "mousemove", "--sync"]
    assert argvs[1][-2:] == ["mousedown", "1"] and argvs[2][-2:] == ["mouseup", "1"]
    assert all(c["env"]["DISPLAY"] == ":42" for c in calls)

    calls.clear()
    await sink.execute(cmd("press control+w"), frame)
    assert [c["argv"] for c in calls] == [
        ["xdotool", "keydown", "Control_L"], ["xdotool", "keydown", "w"],
        ["xdotool", "keyup", "w"], ["xdotool", "keyup", "Control_L"],
    ]

    calls.clear()
    await sink.execute(cmd('type "Hallo Welt"'), frame)
    assert ["xdotool", "type", "--delay", "8", "--", "Hallo Welt"] in [c["argv"] for c in calls]

    calls.clear()
    opened = await sink.execute(cmd('open "LibreOffice Calc"'), frame)
    assert opened.error is None and opened.injected is True
    assert calls == [{"argv": ["soffice", "--calc"], "env": calls[0]["env"], "new_session": True}]

    calls.clear()
    await sink.execute(cmd("copy 0 0 10 10"), frame)
    assert calls[0]["argv"] == ["xclip", "-selection", "clipboard", "-t", "image/png", "-i"]


async def test_live_sink_reports_tool_failures_and_releases_input(tmp_path, x_tools):
    calls, state = x_tools
    sink = new_sink(tmp_path, provider="openai:gpt")
    state["installed"] = False
    result = await sink.execute(cmd("click 10 10"), make_frame())
    assert "xdotool is not installed" in result.error and result.injected is False
    assert calls == []

    state["installed"], state["returncode"] = True, 1
    failed = await sink.execute(cmd("press control+w"), make_frame())
    assert "failed (1)" in failed.error
    await sink.aclose()
    assert not sink.held.keys


def test_xdotool_argv_scroll_and_unknown_key():
    from freefall.act.events import OSEvent

    assert xdotool_argv(OSEvent("scroll", 5, 5, dx=0, dy=-3)) == [
        ["xdotool", "mousemove", "--sync", "5", "5", "click", "--repeat", "3", "--delay", "10", "5"]
    ]
    assert xdotool_argv(OSEvent("key_down", key="fn")) == []
    with pytest.raises(ValueError):
        xdotool_argv(OSEvent("key_down", key="nonsense-key"))
