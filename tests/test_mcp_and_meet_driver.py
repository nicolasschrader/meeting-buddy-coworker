"""`MeetingBuddyMCP` deliverables + MCP tools, and `PlaywrightMeetDriver` against a fake Meet page."""

from __future__ import annotations

import asyncio
import base64
import io
import re
from typing import Any

import pytest

from conftest import AUTH, MEET_URL, wait_until
from coworker import mcp_bridge, meet_driver
from coworker.fakes import FakeEngine
from coworker.mcp_bridge import (
    MAX_ARTIFACT_BYTES,
    ArtifactError,
    HooksCallbackSink,
    MeetingBuddyMCP,
    build_mcp_app,
    decode_base64,
    render_pdf,
    set_active_bridge,
    slugify,
    validate_filename,
)
from coworker.meet_driver import (
    LoginTimeoutError,
    MuteVerificationError,
    PlaywrightMeetDriver,
    ScreenShareError,
    ScreenshotError,
    classify_url,
    create_meet_driver,
)

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)
MEETING_TOOLS = {
    "meeting_publish_artifact",
    "meeting_post_note",
    "meeting_write_markdown",
    "meeting_create_spreadsheet",
    "meeting_capture_screenshot",
}


class RecordingSink:
    def __init__(self, delivered: bool = True) -> None:
        self.delivered = delivered
        self.artifacts: list[Any] = []
        self.events: list[Any] = []

    async def send_artifact(self, payload):
        self.artifacts.append(payload)
        return self.delivered

    async def send_event(self, payload):
        self.events.append(payload)
        return True

    def event_types(self) -> list[str]:
        return [e.event.type for e in self.events]


def bridge_with(sink: RecordingSink | None = None, **kwargs: Any) -> MeetingBuddyMCP:
    async def screenshot() -> bytes:
        return PNG

    kwargs.setdefault("screenshot", screenshot)
    return MeetingBuddyMCP(sink or RecordingSink(), session_id="sess_1", meeting_id="meet_1", **kwargs)


# ------------------------------------------------------------------ deliverables


async def test_write_markdown_publishes_md_and_optional_pdf():
    sink = RecordingSink()
    bridge = bridge_with(sink)
    result = await bridge.write_markdown("Q3 Plan: Größen", "# Plan\n\n- a\n", pdf=True)
    names = [a["filename"] for a in result["artifacts"]]
    assert names == ["Q3-Plan-Groessen.md", "Q3-Plan-Groessen.pdf"]
    md, pdf = sink.artifacts
    assert md.mimeType == "text/markdown; charset=utf-8" and md.kind == "spec"
    assert base64.b64decode(md.contentBase64) == "# Plan\n\n- a\n".encode()
    assert md.sizeBytes == len("# Plan\n\n- a\n".encode())
    assert pdf.mimeType == "application/pdf" and pdf.kind == "pdf"
    assert base64.b64decode(pdf.contentBase64).startswith(b"%PDF-1.4")
    assert sink.event_types() == ["artifact_published", "artifact_published"]
    assert (md.sessionId, md.meetingId) == ("sess_1", "meet_1")
    with pytest.raises(ArtifactError):
        await bridge.write_markdown("x", "y", filename="notes.txt")


async def test_create_spreadsheet_xlsx_is_valid_and_formula_safe():
    from openpyxl import load_workbook

    sink = RecordingSink()
    meta = await bridge_with(sink).create_spreadsheet(
        "Tasks",
        [
            {"name": "Q3/Plan", "columns": ["Owner", "Task", "Hours"], "rows": [["Anna", "=HYPERLINK(1)", 3]]},
            {"name": "Q3/Plan", "columns": [], "rows": [[None, True, 1.5]]},
        ],
    )
    assert meta["filename"] == "Tasks.xlsx" and meta["kind"] == "excel"
    workbook = load_workbook(io.BytesIO(base64.b64decode(sink.artifacts[0].contentBase64)))
    assert workbook.sheetnames[0] == "Q3-Plan" and len(workbook.sheetnames) == 2
    sheet = workbook["Q3-Plan"]
    assert [c.value for c in sheet[1]] == ["Owner", "Task", "Hours"]
    assert [c.value for c in sheet[2]] == ["Anna", "'=HYPERLINK(1)", 3]
    assert sheet.freeze_panes == "A2"
    with pytest.raises(ArtifactError):
        await bridge_with().create_spreadsheet("x", [], filename="x.csv")


async def test_capture_screenshot_publishes_png_and_rejects_non_png():
    sink = RecordingSink()
    meta, png = await bridge_with(sink).capture_screenshot("Desktop")
    assert png == PNG
    assert meta["mimeType"] == "image/png" and meta["kind"] == "screenshot"
    assert re.fullmatch(r"screenshot-\d{4}-\d\d-\d\dT\d{6}\.png", meta["filename"])

    async def jpeg() -> bytes:
        return b"\xff\xd8\xff not a png"

    with pytest.raises(ArtifactError, match="not a PNG"):
        await bridge_with(screenshot=jpeg).capture_screenshot()
    with pytest.raises(ArtifactError, match="no screenshot source"):
        await MeetingBuddyMCP(RecordingSink(), session_id="s", meeting_id="m").capture_screenshot()


async def test_post_note_and_failed_delivery_event():
    sink = RecordingSink(delivered=False)
    bridge = bridge_with(sink)
    note = await bridge.post_note("  Budget ist genehmigt  ", title="Decision")
    assert note == {"title": "Decision", "text": "Budget ist genehmigt", "delivered": True}
    with pytest.raises(ArtifactError):
        await bridge.post_note("   ")

    meta = await bridge.publish_artifact(filename="a.txt", title="A", content=b"x")
    assert meta["delivered"] is False
    assert sink.event_types() == ["note", "artifact_failed"]


@pytest.mark.parametrize(
    "filename",
    [
        "../secret.md", "..\\secret.md", "a/b.md", "/etc/passwd.md", ".env", ".hidden.md", "x..md",
        "report.exe", "report", "", "   ", "r\x00.md", "ü.md", "a" * 121 + ".md", "-flag.md",
    ],
)
async def test_path_traversal_and_bad_filenames_are_rejected(filename):
    sink = RecordingSink()
    with pytest.raises(ArtifactError):
        validate_filename(filename)
    with pytest.raises(ArtifactError):
        await bridge_with(sink).publish_artifact(filename=filename, title="t", content=b"x")
    assert sink.artifacts == []


async def test_ten_mib_limit():
    sink = RecordingSink()
    bridge = bridge_with(sink)
    meta = await bridge.publish_artifact(filename="max.txt", title="t", content=b"a" * MAX_ARTIFACT_BYTES)
    assert meta["sizeBytes"] == MAX_ARTIFACT_BYTES
    with pytest.raises(ArtifactError, match="limit"):
        await bridge.publish_artifact(filename="big.txt", title="t", content=b"a" * (MAX_ARTIFACT_BYTES + 1))
    assert len(sink.artifacts) == 1

    too_big = base64.b64encode(b"a" * (MAX_ARTIFACT_BYTES + 3)).decode()
    with pytest.raises(ArtifactError):
        decode_base64(too_big)


def test_decode_base64_variants_and_helpers():
    raw = bytes(range(256))
    urlsafe = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    assert decode_base64(urlsafe) == raw
    assert decode_base64(base64.b64encode(raw).decode() + "\n") == raw
    with pytest.raises(ArtifactError):
        decode_base64("not base64 !!!")
    assert slugify("  ", ".md") == "artifact.md"
    assert slugify("../../etc/passwd", ".md") == "etc-passwd.md"

    pdf = render_pdf("Long", "\n".join(f"line {i} (with parens) \\ backslash" for i in range(130)))
    assert pdf.startswith(b"%PDF-1.4") and pdf.rstrip().endswith(b"%%EOF")
    assert b"/Count 3" in pdf
    assert b"\\(with parens\\)" in pdf


async def test_hooks_callback_sink_routes_through_session_hooks():
    class Hooks:
        def __init__(self) -> None:
            self.emitted: list[tuple] = []
            self.uploaded: list[dict] = []

        def emit(self, type, message, meta=None):
            self.emitted.append((type, message, meta))

        async def upload_artifact(self, **kwargs):
            self.uploaded.append(kwargs)
            return True

    hooks = Hooks()
    bridge = MeetingBuddyMCP(HooksCallbackSink(hooks), session_id="s", meeting_id="m")
    await bridge.publish_artifact(filename="a.md", title="A", content="ä".encode())
    assert hooks.uploaded == [
        {"kind": "file", "title": "A", "filename": "a.md", "mime_type": "text/markdown; charset=utf-8",
         "content": "ä".encode()}
    ]
    assert hooks.emitted[0][0] == "artifact_published"


# ------------------------------------------------------------------ MCP tools


def tool_payload(result: Any) -> Any:
    return result[0] if isinstance(result, tuple) else result


async def test_mcp_app_exposes_the_five_meeting_tools_and_they_publish():
    sink = RecordingSink()
    bridge = bridge_with(sink)
    app = build_mcp_app(resolve=bridge)
    names = {t.name for t in await app.list_tools()}
    assert MEETING_TOOLS <= names

    # JSON text must stay text (FastMCP JSON-parses arguments not typed as plain `str`).
    await app.call_tool("meeting_publish_artifact", {"filename": "a.json", "title": "A", "text": '{"a": [1]}'})
    b64 = base64.urlsafe_b64encode(PNG).decode().rstrip("=")
    await app.call_tool("meeting_publish_artifact", {"filename": "p.png", "title": "P", "content_base64": b64})
    await app.call_tool("meeting_post_note", {"text": "hello"})
    await app.call_tool("meeting_write_markdown", {"title": "Spec", "markdown": "# S", "pdf": True})
    await app.call_tool(
        "meeting_create_spreadsheet", {"title": "T", "sheets": [{"name": "S", "columns": ["a"], "rows": [[1]]}]}
    )
    shot = tool_payload(await app.call_tool("meeting_capture_screenshot", {"title": "Now"}))
    assert any(getattr(block, "type", None) == "image" and block.mimeType == "image/png" for block in shot)

    assert [(a.filename, a.mimeType) for a in sink.artifacts][:5] == [
        ("a.json", "application/json"),
        ("p.png", "image/png"),
        ("Spec.md", "text/markdown; charset=utf-8"),
        ("Spec.pdf", "application/pdf"),
        ("T.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    ]
    assert base64.b64decode(sink.artifacts[0].contentBase64) == b'{"a": [1]}'
    assert base64.b64decode(sink.artifacts[1].contentBase64) == PNG
    assert sink.artifacts[5].mimeType == "image/png"
    assert "note" in sink.event_types()


async def test_mcp_tools_reject_bad_input_and_need_an_active_session():
    sink = RecordingSink()
    app = build_mcp_app()  # resolves the active session bridge
    with pytest.raises(Exception, match="no active meeting session"):
        await app.call_tool("meeting_post_note", {"text": "x"})

    bridge = bridge_with(sink)
    set_active_bridge(bridge)
    await app.call_tool("meeting_post_note", {"text": "x"})
    assert sink.event_types() == ["note"]
    with pytest.raises(Exception, match="exactly one"):
        await app.call_tool("meeting_publish_artifact", {"filename": "a.md", "title": "A", "text": "x", "content_base64": "eA=="})
    with pytest.raises(Exception, match="invalid filename"):
        await app.call_tool("meeting_publish_artifact", {"filename": "../../a.md", "title": "A", "text": "x"})
    mcp_bridge.clear_active_bridge(bridge)
    assert mcp_bridge.get_active_bridge() is None


# ------------------------------------------------------------------ remote MCP forwarding


async def test_remote_mcp_forwarding_sends_tool_calls(monkeypatch):
    sent: list[tuple[str, dict]] = []

    async def fake_remote(self, tool, arguments):
        sent.append((tool, arguments))

    monkeypatch.setattr(MeetingBuddyMCP, "_call_remote", fake_remote)
    sink = RecordingSink()
    bridge = bridge_with(sink, mcp_server_url="https://buddy.example/mcp", pat_token="pat")
    await bridge.publish_artifact(filename="a.md", title="A", content=b"hi")
    await bridge.post_note("n")
    assert [t for t, _ in sent] == ["meeting_publish_artifact", "meeting_post_note"]
    assert sent[0][1]["contentBase64"] == base64.b64encode(b"hi").decode()
    assert sent[0][1]["sessionId"] == "sess_1" and sent[1][1]["meetingId"] == "meet_1"
    assert "info" not in sink.event_types()


@pytest.mark.parametrize("failure", ["error", "timeout"])
async def test_remote_mcp_forwarding_is_best_effort(monkeypatch, failure):
    async def broken(self, tool, arguments):
        if failure == "timeout":
            await asyncio.sleep(30)
        raise ConnectionError("down")

    monkeypatch.setattr(MeetingBuddyMCP, "_call_remote", broken)
    monkeypatch.setattr(mcp_bridge, "_REMOTE_TIMEOUT_S", 0.05)
    sink = RecordingSink()
    bridge = bridge_with(sink, mcp_server_url="https://buddy.example/mcp")
    meta = await asyncio.wait_for(bridge.publish_artifact(filename="a.md", title="A", content=b"hi"), 5)
    assert meta["delivered"] is True and len(sink.artifacts) == 1
    info = [e.event for e in sink.events if e.event.type == "info"]
    assert info[0].message == "Remote Meeting Buddy MCP forwarding failed"
    assert info[0].meta["tool"] == "meeting_publish_artifact"


async def test_remote_mcp_unreachable_server_never_raises(monkeypatch):
    monkeypatch.setattr(mcp_bridge, "_REMOTE_TIMEOUT_S", 3.0)
    sink = RecordingSink()
    bridge = bridge_with(sink, mcp_server_url="http://127.0.0.1:9/mcp", pat_token="pat")
    note = await asyncio.wait_for(bridge.post_note("hello"), 10)
    assert note["delivered"] is True
    assert sink.event_types() == ["note", "info"]


# ------------------------------------------------------------------ fake Meet page


class FakeLocator:
    def __init__(self, page: FakePage, role: str | None = None, name: re.Pattern[str] | None = None,
                 selector: str | None = None) -> None:
        self.page, self.role, self.name, self.selector = page, role, name, selector

    @property
    def first(self) -> FakeLocator:
        return self

    def _label(self) -> str | None:
        for label in self.page.controls.get(self.role, []):
            if self.name.search(label):
                return label
        return None

    async def is_visible(self) -> bool:
        return self._label() is not None

    async def click(self, timeout: int = 0) -> None:
        label = self._label()
        assert label is not None, "clicked an invisible control"
        self.page.actions.append(("click", label))
        effect = self.page.on_click.get(label)
        if effect:
            effect(self.page)

    async def fill(self, value: str, timeout: int = 0) -> None:
        self.page.actions.append(("fill", self._label(), value))

    async def count(self) -> int:
        return self.page.captcha_frames

    async def inner_text(self, timeout: int = 0) -> str:
        return self.page.body


class FakePage:
    def __init__(self, url: str = MEET_URL, body: str = "", controls: dict[str, list[str]] | None = None) -> None:
        self.url = url
        self.body = body
        self.controls = controls or {}
        self.captcha_frames = 0
        self.closed = False
        self.actions: list[tuple] = []
        self.on_click: dict[str, Any] = {}
        self.screenshot_error: Exception | None = None

    def show(self, url: str | None = None, body: str = "", **controls: list[str]) -> None:
        self.url = url or self.url
        self.body = body
        self.controls = controls
        self.captcha_frames = 0

    def is_closed(self) -> bool:
        return self.closed

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector=selector)

    def get_by_role(self, role: str, name: re.Pattern[str]) -> FakeLocator:
        return FakeLocator(self, role=role, name=name)

    async def goto(self, url: str, **kwargs: Any) -> None:
        self.actions.append(("goto", url))
        self.url = url

    async def screenshot(self, **kwargs: Any) -> bytes:
        if self.screenshot_error:
            raise self.screenshot_error
        return PNG

    @property
    def automation(self) -> list[tuple]:
        """Everything except the driver's initial navigation."""
        return [a for a in self.actions if a != ("goto", MEET_URL)]


def prejoin(page: FakePage, *, mic_toggles: bool = True) -> None:
    page.show(
        MEET_URL,
        "Ready to join?",
        button=["Turn off microphone", "Turn off camera", "Join now"],
        textbox=["Your name"],
    )

    def mic_off(p: FakePage) -> None:
        p.controls["button"] = [b for b in p.controls["button"] if b != "Turn off microphone"] + ["Turn on microphone"]

    def cam_off(p: FakePage) -> None:
        p.controls["button"] = [b for b in p.controls["button"] if b != "Turn off camera"] + ["Turn on camera"]

    if mic_toggles:
        page.on_click["Turn off microphone"] = mic_off
    page.on_click["Turn off camera"] = cam_off
    page.on_click["Join now"] = lambda p: p.show(MEET_URL, "", button=["Leave call", "Present now"])


def in_call(page: FakePage) -> None:
    page.show(MEET_URL, "", button=["Leave call", "Present now"])


def driver_on(page: FakePage, **kwargs: Any) -> PlaywrightMeetDriver:
    driver = PlaywrightMeetDriver(profile_dir="/nonexistent/profile", **kwargs)

    async def launch() -> FakePage:
        driver._page = page
        return page

    driver._launch = launch  # never starts Playwright
    return driver


@pytest.fixture
def fast_polls(monkeypatch):
    monkeypatch.setattr(meet_driver, "_POLL_S", 0.01)
    monkeypatch.setattr(meet_driver, "_WATCH_S", 0.01)


class States:
    def __init__(self) -> None:
        self.seen: list[tuple[str, str]] = []

    async def __call__(self, state: str, message: str) -> None:
        self.seen.append((state, message))

    @property
    def names(self) -> list[str]:
        return [s for s, _ in self.seen]


# ------------------------------------------------------------------ meet driver


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        (lambda p: p.show("https://accounts.google.com/v3/signin/identifier", "Sign in"), "needs_login"),
        (lambda p: p.show("https://www.google.com/sorry/index?continue=x", "Our systems have detected"), "needs_login"),
        (lambda p: (p.show(MEET_URL, "Ready", button=["Join now"]), setattr(p, "captcha_frames", 1)), "needs_login"),
        (lambda p: p.show(MEET_URL, "Verify it's you", button=["Join now"]), "needs_login"),
        (lambda p: p.show(MEET_URL, "Unusual traffic from your computer network", button=[]), "needs_login"),
        (lambda p: p.show(MEET_URL, "Meet", button=["Sign in"]), "needs_login"),
        (lambda p: p.show(MEET_URL, "Bestätigen Sie, dass Sie es sind", button=[]), "needs_login"),
        (lambda p: p.show(MEET_URL, "call ended in chat", button=["Leave call"]), "active"),
        (lambda p: p.show(MEET_URL, "Asking to be let in...", button=[]), "awaiting_admit"),
        (lambda p: p.show(MEET_URL, "You can't join this video call", button=[]), "denied"),
        (lambda p: p.show(MEET_URL, "You left the meeting. Return to home screen", button=[]), "ended"),
        (lambda p: p.show(MEET_URL, "Ready to join?", button=["Ask to join"]), "prejoin"),
        (lambda p: setattr(p, "closed", True), "ended"),
    ],
)
async def test_detect_classifies_pages_read_only(setup, expected):
    page = FakePage()
    setup(page)
    driver = driver_on(page)
    assert await driver._detect(page) == expected
    assert page.actions == []  # detection never clicks, types or navigates


def test_classify_url():
    assert classify_url("https://accounts.google.com/ServiceLogin?x") == "needs_login"
    assert classify_url("https://accounts.google.de/v3/signin") == "needs_login"
    assert classify_url("https://www.google.com/recaptcha/api2/anchor") == "needs_login"
    assert classify_url(MEET_URL) is None


async def test_login_gate_is_never_automated_and_join_resumes_after_human(fast_polls):
    page = FakePage()
    page.show("https://accounts.google.com/v3/signin/identifier", "Sign in to continue to Google Meet",
              button=["Next", "Sign in"], textbox=["Email or phone"])
    driver = driver_on(page)
    states = States()

    async def goto(url: str, **kwargs: Any) -> None:  # the initial navigation lands on sign-in
        page.actions.append(("goto", url))

    page.goto = goto
    join = asyncio.create_task(driver.join(MEET_URL, "Co-Worker", states))
    await wait_until(lambda: "needs_login" in states.names)
    await asyncio.sleep(0.15)  # many polls while gated
    assert page.automation == []  # no click, no fill, no navigation behind the gate
    assert not join.done()

    page.goto = FakePage.goto.__get__(page)
    prejoin(page)  # the human signed in through noVNC; Meet shows the green room
    await asyncio.wait_for(join, 10)
    try:
        assert states.names == ["needs_login", "joining"]
        clicks = [a for a in page.automation if a[0] in ("click", "fill")]
        assert clicks == [
            ("click", "Turn off microphone"),
            ("click", "Turn off camera"),
            ("fill", "Your name", "Co-Worker"),
            ("click", "Join now"),
        ]
    finally:
        await driver.close()


async def test_captcha_is_never_clicked_and_login_times_out(fast_polls):
    page = FakePage()
    prejoin(page)
    page.captcha_frames = 1  # a reCAPTCHA iframe over the green room
    driver = driver_on(page, login_timeout_s=0.1)
    states = States()
    with pytest.raises(LoginTimeoutError):
        await asyncio.wait_for(driver.join(MEET_URL, "Bot", states), 10)
    assert states.names == ["needs_login"]
    assert page.automation == []  # neither "Join now" nor anything else was touched
    await driver.close()


async def test_join_refuses_to_join_unmuted(fast_polls):
    page = FakePage()
    prejoin(page, mic_toggles=False)  # the mic toggle does not turn off
    driver = driver_on(page)
    with pytest.raises(MuteVerificationError):
        await asyncio.wait_for(driver.join(MEET_URL, None, States()), 10)
    assert ("click", "Join now") not in page.actions
    await driver.close()


async def test_mute_failure_ends_the_session_with_error(make_worker, recorder, fast_polls):
    page = FakePage()
    prejoin(page, mic_toggles=False)
    worker = await make_worker(driver_factory=lambda _s, _c: driver_on(page), engine_factory=lambda _s, _c: FakeEngine())
    await worker.create()
    await worker.wait_status("error")
    await wait_until(lambda: recorder.find("join_failed"))
    assert recorder.find("join_failed")[0]["event"]["message"] == "Could not join the meeting: MuteVerificationError"
    assert ("click", "Join now") not in page.actions


async def test_watcher_reports_left_when_removed(fast_polls):
    page = FakePage()
    in_call(page)
    driver = driver_on(page)
    states = States()
    await asyncio.wait_for(driver.join(MEET_URL, None, states), 5)
    page.show(MEET_URL, "You've been removed from the meeting", button=[])
    await wait_until(lambda: "left" in states.names)
    await driver.close()


async def test_screen_share_toggles_through_meet_controls():
    page = FakePage()
    in_call(page)
    page.on_click["Present now"] = lambda p: p.controls.update(button=["Leave call", "Stop presenting"])
    page.on_click["Stop presenting"] = lambda p: p.controls.update(button=["Leave call", "Present now"])
    driver = driver_on(page)
    driver._page = page
    assert await driver.set_screen_share(True) is True
    assert await driver.set_screen_share(True) is True  # already presenting: no second click
    assert await driver.set_screen_share(False) is False
    assert [a for a in page.actions if a[0] == "click"] == [("click", "Present now"), ("click", "Stop presenting")]


async def test_screen_share_and_screenshot_errors_are_502():
    page = FakePage()
    page.show(MEET_URL, "", button=["Leave call"])  # no present button
    driver = driver_on(page)
    with pytest.raises(ScreenShareError) as no_page:
        await driver.set_screen_share(True)  # page not open yet
    assert no_page.value.status_code == 502 and no_page.value.code == "screen_share_failed"
    driver._page = page
    with pytest.raises(ScreenShareError, match="button not found"):
        await driver.set_screen_share(True)

    page.screenshot_error = RuntimeError("target closed")
    with pytest.raises(ScreenshotError) as shot:
        await driver.screenshot("page")
    assert shot.value.status_code == 502 and shot.value.code == "screenshot_failed"


class InCallDriver(PlaywrightMeetDriver):
    """The real driver with join reduced to 'already in the call' on a fake page."""

    def __init__(self, page: FakePage) -> None:
        super().__init__(profile_dir="/nonexistent/profile")
        self.page = page

    async def join(self, meet_url, display_name, on_state) -> None:
        in_call(self.page)
        self._page = self.page


async def test_driver_failures_surface_as_502_through_the_api(make_worker, monkeypatch):
    page = FakePage()
    page.screenshot_error = RuntimeError("target closed")
    worker = await make_worker(driver_factory=lambda _s, _c: InCallDriver(page), engine_factory=lambda _s, _c: FakeEngine())
    await worker.create()
    await worker.wait_status("in_meeting")
    page.controls["button"] = ["Leave call"]  # Meet hid the present button

    share = await worker.post("/sessions/sess_1/screen-share", {"enabled": True})
    assert share.status_code == 502 and share.json()["error"] == "screen_share_failed"

    shot = await worker.client.get("/sessions/sess_1/screenshot?source=page", headers=AUTH)
    assert shot.status_code == 502 and shot.json()["error"] == "screenshot_failed"

    async def no_scrot(*args, **kwargs):
        raise FileNotFoundError("scrot")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_scrot)
    desktop = await worker.client.get("/sessions/sess_1/screenshot", headers=AUTH)
    assert desktop.status_code == 502 and desktop.json()["error"] == "screenshot_failed"


async def test_leave_clicks_leave_call_and_close_is_safe_without_browser():
    page = FakePage()
    in_call(page)
    driver = driver_on(page)
    driver._page = page
    await driver.leave()
    assert ("click", "Leave call") in page.actions
    await driver.close()
    await driver.close()  # idempotent
    assert driver._page is None


def test_create_meet_driver_uses_settings_and_launches_nothing():
    from conftest import make_settings
    from coworker.session import SessionContext

    settings = make_settings(fake_driver=False, profile_dir="/data/p", display=":7", needs_login_timeout_s=60)
    ctx = SessionContext("s", "m", MEET_URL, None, None, None, None)
    driver = create_meet_driver(settings, ctx)
    assert (driver._profile_dir, driver._display, driver._login_timeout_s) == ("/data/p", ":7", 60.0)
    assert driver._pw is None and driver._context is None
