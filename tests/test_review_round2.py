"""Review fix round 2: xdg-open in the image, login/CAPTCHA gates mid-meeting, auth before body
parsing, whole-word wake words, safe MCP defaults and formula-safe spreadsheets."""

from __future__ import annotations

import asyncio
import base64
import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from conftest import AUTH, wait_until
from test_mcp_and_meet_driver import MEETING_TOOLS, FakePage, RecordingSink, States, bridge_with, driver_on, in_call, prejoin
from coworker import meet_driver
from coworker.config import Settings
from coworker.fakes import FakeEngine, FakeMeetDriver
from coworker.freefall_engine import FreefallCoworkerEngine
from coworker.mcp_bridge import build_mcp_app
from coworker.meet_driver import LoginTimeoutError, PlaywrightMeetDriver
from coworker.x11_executor import X11CommandSink

REPO = Path(__file__).resolve().parents[1]
GATE_URL = "https://accounts.google.com/v3/signin/challenge/pwd"
MEET = "https://meet.google.com/abc-defg-hij"


@pytest.fixture
def fast_polls(monkeypatch):
    monkeypatch.setattr(meet_driver, "_POLL_S", 0.01)
    monkeypatch.setattr(meet_driver, "_WATCH_S", 0.01)


# ------------------------------------------------------------------ 1. xdg-open in the image


def test_image_installs_xdg_utils_and_creates_the_work_folder():
    dockerfile = (REPO / "Dockerfile").read_text()
    apt = dockerfile.split("apt-get install", 1)[1].split("rm -rf", 1)[0]
    assert "xdg-utils" in apt.split()
    assert "/data/work" in dockerfile


def test_desktop_children_never_get_the_meeting_audio_as_microphone(monkeypatch):
    monkeypatch.setenv("PULSE_SOURCE", "meet_sink.monitor")  # what the STT capture sets for itself
    sink = X11CommandSink.__new__(X11CommandSink)
    sink.display_name = ":99"
    assert sink._env()["PULSE_SOURCE"] == "silent_mic.monitor"


# ------------------------------------------------------------------ 2. gates in the driver


async def joined_driver(page: FakePage) -> tuple[PlaywrightMeetDriver, States]:
    in_call(page)
    driver = driver_on(page)
    states = States()
    await asyncio.wait_for(driver.join("https://meet.google.com/abc-defg-hij", None, states), 5)
    return driver, states


@pytest.mark.parametrize(
    "gate",
    [
        lambda p: p.show(GATE_URL, "Verify it's you"),
        lambda p: setattr(p, "captcha_frames", 1),
        lambda p: p.show("https://meet.google.com/abc-defg-hij", "I'm not a robot", button=["Leave call"]),
    ],
    ids=["signin-url", "recaptcha-iframe", "gate-text"],
)
async def test_watcher_reports_a_gate_mid_meeting_and_its_end(fast_polls, gate):
    page = FakePage()
    driver, states = await joined_driver(page)
    try:
        gate(page)
        await wait_until(lambda: "needs_login" in states.names)

        page.locator = lambda _sel: (_ for _ in ()).throw(RuntimeError("page unreadable"))  # type: ignore[assignment]
        await asyncio.sleep(0.1)  # unreadable polls never end the gate
        assert states.names[-1] == "needs_login"

        del page.locator  # back to FakePage.locator
        in_call(page)
        await wait_until(lambda: "in_meeting" in states.names)
        assert states.names == ["needs_login", "in_meeting"]
        assert page.automation == []  # the watcher never clicks, types or navigates
    finally:
        await driver.close()


async def test_watcher_sees_a_gate_in_another_tab(fast_polls):
    page = FakePage()
    driver, states = await joined_driver(page)
    driver._context = SimpleNamespace(pages=[page, FakePage(url="https://www.google.com/sorry/index?q=x")])
    try:
        await wait_until(lambda: "needs_login" in states.names)
    finally:
        driver._context = None
        await driver.close()


async def test_unreadable_page_text_never_counts_as_no_gate(fast_polls):
    page = FakePage()
    prejoin(page)
    page.body = "Verify it's you"

    async def unreadable(timeout: int = 0) -> str:
        raise RuntimeError("inner_text failed")

    original_locator = page.locator

    def locator(selector: str):
        loc = original_locator(selector)
        if selector == "body":
            loc.inner_text = unreadable
        return loc

    page.locator = locator  # type: ignore[assignment]
    driver = driver_on(page, login_timeout_s=0.2)
    assert await driver._detect(page) == "unreadable"
    join = asyncio.create_task(driver.join("https://meet.google.com/abc-defg-hij", "Bot", States()))
    await asyncio.sleep(0.15)
    assert page.automation == []  # no mic/camera click, no name, no "Join now"
    join.cancel()
    await asyncio.gather(join, return_exceptions=True)
    await driver.close()


async def test_flapping_gate_does_not_restart_the_login_clock_or_navigate(fast_polls):
    page = FakePage()
    prejoin(page)  # behind the gate sits a clickable green room
    driver = driver_on(page, login_timeout_s=0.2)
    polls = 0

    async def flapping(_page: FakePage) -> str:
        # gate, then forever: two clean polls (fewer than _GATE_CLEAR_POLLS), gate again
        nonlocal polls
        polls += 1
        return "needs_login" if polls % 3 == 1 else "prejoin"

    driver._detect = flapping  # type: ignore[method-assign]
    states = States()
    try:
        with pytest.raises(LoginTimeoutError):
            await asyncio.wait_for(driver.join(MEET, None, states), 3)
    finally:
        await driver.close()
    assert polls > 3 * meet_driver._GATE_CLEAR_POLLS  # flapped many times, yet the clock never restarted
    assert states.names == ["needs_login"]
    assert page.automation == []


async def test_sign_in_landing_on_meet_home_navigates_back_and_joins(fast_polls):
    page = FakePage()
    page.show(GATE_URL, "Sign in", button=["Next"], textbox=["Email or phone"])

    async def goto(url: str, **kwargs: Any) -> None:
        page.actions.append(("goto", url))
        if url == MEET and len(page.actions) > 1:  # not the initial navigation
            prejoin(page)
            page.url = MEET

    page.goto = goto  # type: ignore[assignment]
    driver = driver_on(page)
    states = States()
    join = asyncio.create_task(driver.join(MEET, "Bot", states))
    await wait_until(lambda: "needs_login" in states.names)
    page.show("https://meet.google.com/", "New meeting", button=["New meeting"])  # signed in, Meet home
    try:
        await asyncio.wait_for(join, 5)
        assert states.names == ["needs_login", "joining"]
        assert page.actions.count(("goto", MEET)) == 2  # initial + back to the meeting after sign-in
        assert ("click", "Join now") in page.actions
    finally:
        await driver.close()


async def test_watcher_treats_a_page_that_stays_unreadable_as_a_gate(fast_polls):
    page = FakePage()
    driver, states = await joined_driver(page)
    try:
        page.locator = lambda _sel: (_ for _ in ()).throw(RuntimeError("page unreadable"))  # type: ignore[assignment]
        await wait_until(lambda: "needs_login" in states.names)
    finally:
        await driver.close()


# ------------------------------------------------------------------ 2. gates in the session


class InMeetingDriver(FakeMeetDriver):
    def __init__(self) -> None:
        super().__init__()
        self.on_state: Any = None

    async def join(self, meet_url, display_name, on_state):
        self.on_state = on_state


class PauseFailsEngine(FakeEngine):
    async def pause(self) -> None:
        raise RuntimeError("cannot pause")


async def meeting(make_worker, engine: FakeEngine, **settings: Any):
    driver = InMeetingDriver()
    worker = await make_worker(driver_factory=lambda _s, _c: driver, engine_factory=lambda _s, _c: engine, **settings)
    await worker.create()
    await worker.wait_status("in_meeting")
    return worker, driver


async def test_gate_mid_meeting_pauses_the_engine_and_denies_approvals(make_worker, recorder):
    engine = FakeEngine()
    worker, driver = await meeting(make_worker, engine)
    decision = asyncio.create_task(engine.hooks.request_approval("click 10 10", "click", "medium"))
    await worker.wait_status("awaiting_approval")

    await driver.on_state("needs_login", "CAPTCHA on screen")
    assert engine.paused is True
    assert await asyncio.wait_for(decision, 2) is False
    status = await worker.status()
    assert status["status"] == "needs_login" and status["pendingApproval"] is None
    assert await engine.hooks.request_approval("click 1 1", "click", "low") is False
    assert (await worker.post("/sessions/sess_1/command", {"text": "go"})).status_code == 409
    assert (await worker.post("/sessions/sess_1/resume")).status_code == 409  # nobody resumes behind a gate

    await driver.on_state("in_meeting", "Verification completed")
    assert engine.paused is False
    assert (await worker.status())["status"] == "in_meeting"
    await wait_until(lambda: recorder.find("needs_login"))
    assert recorder.find("needs_login")[0]["status"] == "needs_login"


async def test_gate_keeps_a_user_pause(make_worker):
    engine = FakeEngine()
    worker, driver = await meeting(make_worker, engine)
    await worker.post("/sessions/sess_1/pause")
    await driver.on_state("needs_login", "gate")
    await driver.on_state("in_meeting", "gate gone")
    assert engine.paused is True
    assert (await worker.status())["status"] == "paused"


async def test_gate_mid_meeting_times_out_and_repeat_reports_do_not_reset_it(make_worker, recorder):
    engine = FakeEngine()
    worker, driver = await meeting(make_worker, engine, needs_login_timeout_s=1)
    await driver.on_state("needs_login", "gate")
    for _ in range(6):  # transient polls within the same episode
        await asyncio.sleep(0.2)
        await driver.on_state("needs_login", "gate")
    await worker.wait_status("error", timeout=3)
    await wait_until(lambda: recorder.find("needs_login_timeout"))
    assert engine.stopped is True


async def test_engine_that_cannot_pause_behind_a_gate_ends_the_session(make_worker, recorder):
    worker, driver = await meeting(make_worker, PauseFailsEngine())
    await driver.on_state("needs_login", "gate")
    await worker.wait_status("error")
    await wait_until(lambda: recorder.find("engine_error"))


async def test_initial_gate_does_not_pause_an_unstarted_engine(make_worker):
    class GateThenJoin(FakeMeetDriver):
        async def join(self, meet_url, display_name, on_state):
            await on_state("needs_login", "gate")
            await on_state("joining", "signed in")

    engine = FakeEngine()
    worker = await make_worker(driver_factory=lambda _s, _c: GateThenJoin(), engine_factory=lambda _s, _c: engine)
    await worker.create()
    await worker.wait_status("in_meeting")
    assert engine.paused is False


# ------------------------------------------------------------------ 3. auth before body parsing


@pytest.mark.parametrize("path", ["/sessions", "/sessions/x/approvals/y", "/sessions/x/command"])
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}], ids=["missing", "wrong"])
async def test_unauthenticated_malformed_json_is_401_not_422(make_worker, path, headers):
    worker = await make_worker()
    response = await worker.client.post(
        path, content=b"{bad", headers={"Content-Type": "application/json", **headers}
    )
    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized"
    assert response.headers["www-authenticate"] == "Bearer"


async def test_authenticated_malformed_json_is_still_422_and_healthz_stays_public(make_worker):
    worker = await make_worker()
    response = await worker.client.post(
        "/sessions", content=b"{bad", headers={"Content-Type": "application/json", **AUTH}
    )
    assert response.status_code == 422
    assert (await worker.client.get("/healthz")).status_code == 200
    assert (await worker.client.post("/healthz")).status_code == 401  # only GET /healthz is public


async def test_missing_worker_secret_is_503_before_parsing(make_worker):
    worker = await make_worker(worker_secret="")
    response = await worker.client.post("/sessions", content=b"{bad", headers={"Content-Type": "application/json"})
    assert response.status_code == 503
    assert response.json()["error"] == "worker_secret_not_configured"


# ------------------------------------------------------------------ 4. wake words


def engine_with(decider: Any, display_name: str = "Co-Worker") -> tuple[FreefallCoworkerEngine, list[str]]:
    events: list[str] = []
    engine = FreefallCoworkerEngine(Settings(freefall_provider="fake:demo"))
    engine.hooks = SimpleNamespace(emit=lambda t, m, meta=None: events.append(t))
    engine.context = SimpleNamespace(display_name=display_name)
    engine.decider = decider
    return engine, events


def local_decider() -> Any:
    from freefall.decide.local import LocalDecider

    return LocalDecider()


class StubDecider:
    name = "openai"

    def __init__(self, probability: float) -> None:
        self.probability = probability

    async def decide(self, questions, text):
        return [SimpleNamespace(name="addressed_to_agent", probability=self.probability, score=None)]


@pytest.mark.parametrize(
    ("text", "display_name"),
    [
        ("My assistants at the office are great people", "Co-Worker"),
        ("Das ist maximal unwichtig fuer uns", "Max"),
        ("anybuddy home tonight", "Co-Worker"),
        ("We talked about freefall the product yesterday", "Co-Worker"),
        ("Schick bitte das Angebot raus", "Bot"),
        ("Erstelle den Robot Report", "Bot"),
    ],
)
async def test_unaddressed_speech_never_starts_a_task_offline(text, display_name):
    engine, events = engine_with(local_decider(), display_name)
    assert await engine._route_utterance(text, source="transcript") is None
    assert not engine.queue and "task_detected" not in events


@pytest.mark.parametrize(
    ("text", "display_name", "expected"),
    [
        ("Hey Bot, erstelle eine Tabelle", "Bot", "erstelle eine Tabelle"),
        ("Coworker, mach eine Notiz", "Co-Worker", "mach eine Notiz"),
        ("okay co-worker: schreib einen Bericht", "Co-Worker", "schreib einen Bericht"),
    ],
)
async def test_explicit_address_starts_a_task_offline(text, display_name, expected):
    engine, events = engine_with(local_decider(), display_name)
    task = await engine._route_utterance(text, source="transcript")
    assert task is not None and task.text == expected
    assert "task_detected" in events


async def test_online_decider_must_judge_the_utterance_addressed():
    low, _ = engine_with(StubDecider(0.4))
    assert await low._route_utterance("coworker, open the browser", source="transcript") is None
    high, _ = engine_with(StubDecider(0.9))
    task = await high._route_utterance("could the coworker open the browser", source="transcript")
    assert task is not None and task.meta["probability"] == 0.9
    unmentioned, _ = engine_with(StubDecider(0.99))
    assert await unmentioned._route_utterance("open the browser", source="transcript") is None


# ------------------------------------------------------------------ 5. MCP defaults, formulas


async def test_mcp_app_exposes_only_meeting_tools_by_default():
    names = {t.name for t in await build_mcp_app(resolve=bridge_with()).list_tools()}
    assert MEETING_TOOLS <= names
    assert not {n for n in names if n.startswith("freefall_")}
    via_bridge = {t.name for t in await bridge_with().build_mcp_app().list_tools()}
    assert not {n for n in via_bridge if n.startswith("freefall_")}
    # Positive control: the opt-in really adds them, so the default-off check is not vacuous.
    opted_in = {t.name for t in await build_mcp_app(object(), resolve=bridge_with(), include_freefall_tools=True).list_tools()}
    assert {n for n in opted_in if n.startswith("freefall_")}
    with pytest.raises(ValueError, match="gated freefall_bridge"):
        build_mcp_app(resolve=bridge_with(), include_freefall_tools=True)


async def test_spreadsheet_headers_and_cells_never_become_formulas():
    from openpyxl import load_workbook

    sink = RecordingSink()
    payloads = ['=HYPERLINK("http://evil","x")', "+1+1", "-2+3", "@SUM(A1)", "\tcmd", "\rcmd"]
    await bridge_with(sink).create_spreadsheet(
        "T", [{"name": "S", "columns": payloads, "rows": [payloads, ["plain", 5, -5]]}]
    )
    sheet = load_workbook(io.BytesIO(base64.b64decode(sink.artifacts[0].contentBase64)))["S"]
    for row in sheet.iter_rows(min_row=1, max_row=2):
        for cell in row:
            assert cell.data_type != "f"
            assert str(cell.value).startswith("'")
    assert [c.value for c in sheet[3]][:3] == ["plain", 5, -5]  # numbers stay numbers
