"""Session lifecycle: login gate + watchdog, stop during approval, driver events, callback delivery."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from conftest import CALLBACK_TOKEN, CALLBACK_URL, PREVIEW_URL, is_subsequence, wait_until
from coworker.callbacks import CallbackClient
from coworker.fakes import FakeEngine, FakeMeetDriver
from coworker.models import CallbackArtifactPayload, CallbackEventItem, CallbackEventPayload


def engines_into(engines: list[FakeEngine]):
    def factory(_s, _c):
        engine = FakeEngine()
        engines.append(engine)
        return engine

    return factory


class LoginGateDriver(FakeMeetDriver):
    """Reports needs_login and waits for a human who never comes (or until `cleared`)."""

    def __init__(self) -> None:
        super().__init__()
        self.cleared = asyncio.Event()
        self.closed = False

    async def join(self, meet_url, display_name, on_state):
        await on_state("needs_login", "Google sign-in required; complete it via noVNC")
        await self.cleared.wait()
        await on_state("joining", "Sign-in completed")

    async def close(self) -> None:
        self.closed = True


class ControllableDriver(FakeMeetDriver):
    def __init__(self) -> None:
        super().__init__()
        self.on_state = None

    async def join(self, meet_url, display_name, on_state):
        self.on_state = on_state
        await on_state("awaiting_admit", "Waiting for the host")


class FailingJoinDriver(FakeMeetDriver):
    async def join(self, meet_url, display_name, on_state):
        raise RuntimeError("chromium crashed")


# ------------------------------------------------------------------ needs_login


async def test_needs_login_exposes_preview_url_then_times_out_to_error(make_worker, recorder):
    driver = LoginGateDriver()
    worker = await make_worker(
        driver_factory=lambda _s, _c: driver, engine_factory=engines_into([]), needs_login_timeout_s=1
    )
    assert (await worker.create()).status_code == 202

    status = await worker.wait_status("needs_login")
    assert status["previewUrl"] == PREVIEW_URL
    await wait_until(lambda: recorder.find("needs_login"))
    gate_event = recorder.find("needs_login")[0]
    assert gate_event["status"] == "needs_login"
    # The first event of the session already carries the noVNC preview link.
    assert recorder.find("session_joining")[0]["previewUrl"] == PREVIEW_URL

    status = await worker.wait_status("error", timeout=5)
    assert status["previewUrl"] == PREVIEW_URL
    await wait_until(lambda: recorder.find("needs_login_timeout"))
    timeout_event = recorder.find("needs_login_timeout")[0]
    assert timeout_event["status"] == "error"
    assert timeout_event["event"]["meta"] == {"timeoutSeconds": 1}
    assert driver.closed is True
    assert worker.manager.active_count == 0


async def test_login_completed_before_timeout_disarms_watchdog(make_worker, recorder):
    driver = LoginGateDriver()
    worker = await make_worker(
        driver_factory=lambda _s, _c: driver, engine_factory=engines_into([]), needs_login_timeout_s=1
    )
    await worker.create()
    await worker.wait_status("needs_login")
    driver.cleared.set()
    await worker.wait_status("in_meeting")
    await asyncio.sleep(1.3)  # past the login timeout
    assert (await worker.status())["status"] == "in_meeting"
    assert not recorder.find("needs_login_timeout")


# ------------------------------------------------------------------ stop / failures


async def test_stop_during_pending_approval_denies_it_and_clears_state(make_worker, recorder):
    engines: list[FakeEngine] = []
    worker = await make_worker(engine_factory=engines_into(engines))
    await worker.create()
    await worker.wait_status("in_meeting")
    decision = asyncio.create_task(engines[0].hooks.request_approval("press control+q", "quits an app", "high"))
    status = await worker.wait_status("awaiting_approval")
    approval_id = status["pendingApproval"]["id"]

    response = await worker.post("/sessions/sess_1/stop")
    assert response.status_code == 200
    assert await asyncio.wait_for(decision, 2) is False  # denied, never approved

    final = await worker.status()
    assert final["status"] == "left" and final["pendingApproval"] is None
    late = await worker.post(f"/sessions/sess_1/approvals/{approval_id}", {"decision": "approve"})
    assert late.status_code == 404

    await wait_until(lambda: recorder.find("session_left"))
    requested = recorder.find("approval_requested")[0]
    assert requested["pendingApproval"]["id"] == approval_id
    # Teardown publishes no separate approval_resolved; the final event clears the approval.
    assert is_subsequence(["approval_requested", "session_left"], recorder.event_types())
    left = recorder.find("session_left")[0]
    assert left == {**left, "status": "left", "screenSharing": False, "pendingApproval": None}
    assert engines[0].stopped is True
    # Hooks are inert after stop: a late request is denied without asking anyone.
    assert await engines[0].hooks.request_approval("x", "y", "low") is False


async def test_join_failure_reports_error(make_worker, recorder):
    worker = await make_worker(driver_factory=lambda _s, _c: FailingJoinDriver(), engine_factory=engines_into([]))
    await worker.create()
    await worker.wait_status("error")
    await wait_until(lambda: recorder.find("join_failed"))
    assert recorder.find("join_failed")[0]["event"]["message"] == "Could not join the meeting: RuntimeError"


async def test_driver_reporting_left_ends_the_session(make_worker, recorder):
    driver = ControllableDriver()
    engines: list[FakeEngine] = []
    worker = await make_worker(driver_factory=lambda _s, _c: driver, engine_factory=engines_into(engines))
    await worker.create()
    await worker.wait_status("in_meeting")
    await driver.on_state("left", "Removed from the meeting")
    await worker.wait_status("left")
    await wait_until(lambda: recorder.find("meeting_left"))
    assert engines[0].stopped is True and driver.left is True


async def test_session_event_stream_is_ordered_and_authenticated(make_worker, recorder):
    worker = await make_worker(engine_factory=engines_into([]))
    await worker.create()
    await worker.wait_status("in_meeting")
    await worker.post("/sessions/sess_1/screen-share", {"enabled": True})
    await worker.post("/sessions/sess_1/stop")
    await wait_until(lambda: recorder.find("session_left"))

    assert is_subsequence(
        ["session_joining", "awaiting_admit", "joined", "screen_share_changed", "session_left"],
        recorder.event_types(),
    )
    statuses = [e.get("status") for e in recorder.events if "status" in e]
    assert statuses[0] == "joining" and statuses[-1] == "left"
    assert {r["authorization"] for r in recorder.requests} == {f"Bearer {CALLBACK_TOKEN}"}
    assert {r["url"] for r in recorder.requests} == {f"{CALLBACK_URL}/events"}
    for event in recorder.events:
        assert event["sessionId"] == "sess_1" and event["meetingId"] == "meet_1"
        assert event["event"]["id"].startswith("evt_") and event["event"]["ts"].endswith("Z")


# ------------------------------------------------------------------ CallbackClient


def event(n: int) -> CallbackEventPayload:
    return CallbackEventPayload(
        sessionId="s",
        meetingId="m",
        event=CallbackEventItem(id=f"evt_{n}", ts="2026-01-01T00:00:00.000Z", type="info", message=str(n)),
    )


async def test_callback_client_preserves_call_order_under_slow_delivery():
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = httpx.Response(200, content=request.content).json()
        if body["event"]["id"] == "evt_0":
            await asyncio.sleep(0.1)  # the first delivery is slow; later ones must wait for it
        seen.append(body["event"]["id"])
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = CallbackClient("https://cb.example/x/", "tok", client=http)
        tasks = [asyncio.create_task(client.send_event(event(n))) for n in range(10)]
        assert all(await asyncio.gather(*tasks))
    assert seen == [f"evt_{n}" for n in range(10)]


@pytest.mark.parametrize("retry_status", [500, 502, 503, 429])
async def test_callback_client_retries_transient_failures(recorder, retry_status):
    recorder.statuses = [retry_status, retry_status]
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler)) as http:
        client = CallbackClient("https://cb.example/x/", "tok-1", client=http, max_retries=2)
        assert await client.send_event(event(1)) is True
    assert len(recorder.requests) == 3
    assert all(r["authorization"] == "Bearer tok-1" for r in recorder.requests)
    assert all(r["url"] == "https://cb.example/x/events" for r in recorder.requests)
    assert "meta" not in recorder.requests[0]["body"]["event"]  # unset keys are not sent


async def test_callback_client_gives_up_after_max_retries_without_raising(recorder):
    recorder.statuses = [500] * 10
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler)) as http:
        client = CallbackClient("https://cb.example/x", "tok", client=http, max_retries=2)
        assert await client.send_event(event(1)) is False
    assert len(recorder.requests) == 3


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
async def test_callback_client_does_not_retry_client_errors(recorder, status):
    recorder.statuses = [status]
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler)) as http:
        client = CallbackClient("https://cb.example/x", "tok", client=http)
        assert await client.send_event(event(1)) is False
    assert len(recorder.requests) == 1


async def test_callback_client_retries_transport_errors_then_delivers_artifact():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("refused", request=request)
        assert request.url.path == "/x/artifacts"
        assert request.headers["authorization"] == "Bearer tok"
        return httpx.Response(201)

    payload = CallbackArtifactPayload(
        sessionId="s", meetingId="m", kind="spec", title="T", filename="t.md",
        mimeType="text/markdown", sizeBytes=2, contentBase64="aGk=",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = CallbackClient("https://cb.example/x", "tok", client=http)
        assert await client.send_artifact(payload) is True
    assert calls == 2


async def test_callback_client_closes_only_its_own_http_client():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as http:
        await CallbackClient("https://cb.example", "t", client=http).aclose()
        assert not http.is_closed
    own = CallbackClient("https://cb.example", "t")
    await own.aclose()
    assert own._client.is_closed
