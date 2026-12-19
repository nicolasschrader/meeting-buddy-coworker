"""HTTP contract of the worker: all 11 endpoints, auth, error codes and shapes."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys

import pytest

from conftest import (
    AUTH,
    CALLBACK_TOKEN,
    PAT_TOKEN,
    PREVIEW_URL,
    SECRET,
    session_body,
    wait_until,
)
from coworker.fakes import FakeEngine, FakeMeetDriver

SESSION_ROUTES = [
    ("GET", "/sessions/sess_1", None),
    ("GET", "/sessions/sess_1/screenshot", None),
    ("POST", "/sessions/sess_1/transcript", {"chunks": [{"text": "hi"}]}),
    ("POST", "/sessions/sess_1/command", {"text": "do it"}),
    ("POST", "/sessions/sess_1/screen-share", {"enabled": True}),
    ("POST", "/sessions/sess_1/pause", {}),
    ("POST", "/sessions/sess_1/resume", {}),
    ("POST", "/sessions/sess_1/approvals/apr_x", {"decision": "approve"}),
    ("POST", "/sessions/sess_1/stop", {}),
]
AUTH_ROUTES = [("POST", "/sessions", session_body())] + SESSION_ROUTES


def fake_engine_factory(engines: list[FakeEngine]):
    def factory(_settings, _ctx):
        engine = FakeEngine()
        engines.append(engine)
        return engine

    return factory


class NeverAdmittedDriver(FakeMeetDriver):
    async def join(self, meet_url, display_name, on_state):
        await on_state("awaiting_admit", "waiting")
        await asyncio.Event().wait()


class BrokenShareDriver(FakeMeetDriver):
    async def set_screen_share(self, enabled):
        raise RuntimeError("present button missing")


class StuckShareDriver(FakeMeetDriver):
    async def set_screen_share(self, enabled):
        return False


class BrokenShotDriver(FakeMeetDriver):
    async def screenshot(self, source):
        raise RuntimeError("scrot crashed")


@pytest.fixture
async def worker(make_worker):
    engines: list[FakeEngine] = []
    w = await make_worker(engine_factory=fake_engine_factory(engines))
    w.engines = engines
    return w


async def joined(worker, **overrides):
    response = await worker.create(**overrides)
    assert response.status_code == 202, response.text
    await worker.wait_status("in_meeting", session_id=overrides.get("sessionId", "sess_1"))
    return response


# ------------------------------------------------------------------ health


async def test_healthz_is_public_and_counts_active_sessions(worker):
    response = await worker.client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "engine": "freefall", "activeSessions": 0}

    await joined(worker)
    assert (await worker.client.get("/healthz")).json() == {"ok": True, "engine": "freefall", "activeSessions": 1}

    await worker.post("/sessions/sess_1/stop")
    assert (await worker.client.get("/healthz")).json()["activeSessions"] == 0


async def test_no_openapi_or_docs_routes(worker):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert (await worker.client.get(path)).status_code == 401  # nothing unauthenticated but /healthz
        response = await worker.client.get(path, headers=AUTH)
        assert response.status_code == 404
        assert response.json()["error"] == "not_found"


# ------------------------------------------------------------------ auth


@pytest.mark.parametrize(("method", "path", "body"), AUTH_ROUTES)
@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {SECRET}"}, {"Authorization": "Bearer "}],
    ids=["missing", "wrong-token", "wrong-scheme", "empty-token"],
)
async def test_every_authenticated_route_rejects_bad_tokens(worker, method, path, body, headers):
    response = await worker.client.request(method, path, json=body, headers=headers)
    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized"
    assert response.headers["www-authenticate"] == "Bearer"
    assert worker.manager.active_count == 0


async def test_unconfigured_secret_fails_closed(make_worker):
    worker = await make_worker(worker_secret="")
    response = await worker.client.post("/sessions", json=session_body(), headers={"Authorization": "Bearer "})
    assert response.status_code == 503
    assert response.json()["error"] == "worker_secret_not_configured"
    # Even a guess of the empty string is refused.
    response = await worker.client.get("/sessions/sess_1", headers={"Authorization": "Bearer x"})
    assert response.status_code == 503


# ------------------------------------------------------------------ lifecycle happy path


async def test_full_session_contract(worker):
    response = await worker.create()
    assert response.status_code == 202
    assert response.json() == {"sessionId": "sess_1", "status": "joining", "previewUrl": PREVIEW_URL}

    status = await worker.wait_status("in_meeting")
    assert status == {
        "sessionId": "sess_1",
        "status": "in_meeting",
        "screenSharing": False,
        "paused": False,
        "previewUrl": PREVIEW_URL,
        "pendingApproval": None,
    }

    shot = await worker.client.get("/sessions/sess_1/screenshot", headers=AUTH)
    assert shot.status_code == 200
    assert shot.headers["content-type"] == "image/png"
    assert shot.headers["cache-control"] == "no-store"
    assert shot.content.startswith(b"\x89PNG")
    shot = await worker.client.get("/sessions/sess_1/screenshot?source=page", headers=AUTH)
    assert shot.status_code == 200
    bad_source = await worker.client.get("/sessions/sess_1/screenshot?source=webcam", headers=AUTH)
    assert bad_source.status_code == 422

    chunks = [{"text": "Hallo zusammen", "speaker": "Anna", "tsMs": 10}, {"text": "Los gehts"}]
    response = await worker.post("/sessions/sess_1/transcript", {"chunks": chunks})
    assert response.status_code == 202
    assert response.json() == {"accepted": 2}
    assert [c.text for c in worker.engines[0].transcript] == ["Hallo zusammen", "Los gehts"]

    response = await worker.post("/sessions/sess_1/command", {"text": "  open the sheet  "})
    assert response.status_code == 202
    assert response.json() == {"accepted": True}
    assert worker.engines[0].commands == ["open the sheet"]

    response = await worker.post("/sessions/sess_1/screen-share", {"enabled": True})
    assert response.status_code == 200
    assert response.json() == {"screenSharing": True}
    assert (await worker.status())["screenSharing"] is True

    response = await worker.post("/sessions/sess_1/pause")
    assert response.status_code == 200
    assert response.json() == {"paused": True, "status": "paused"}
    assert (await worker.status())["status"] == "paused"
    assert worker.engines[0].paused is True

    response = await worker.post("/sessions/sess_1/resume")
    assert response.status_code == 200
    assert response.json() == {"paused": False, "status": "in_meeting"}

    response = await worker.post("/sessions/sess_1/stop")
    assert response.status_code == 200
    assert response.json() == {"status": "left"}
    final = await worker.status()
    assert final["status"] == "left"
    assert final["screenSharing"] is False
    assert worker.engines[0].stopped is True

    # Idempotent stop on an ended session.
    again = await worker.post("/sessions/sess_1/stop")
    assert again.status_code == 200 and again.json() == {"status": "left"}


async def test_approval_endpoint_resolves_pending_approval(worker):
    await joined(worker)
    hooks = worker.engines[0].hooks
    pending = asyncio.create_task(hooks.request_approval("press control+w", "closes a tab", "high"))
    status = await worker.wait_status("awaiting_approval")
    approval = status["pendingApproval"]
    assert approval["action"] == "press control+w"
    assert approval["risk"] == "high"
    assert approval["reason"] == "closes a tab"
    assert approval["id"].startswith("apr_")
    assert approval["requestedAt"].endswith("Z")

    wrong = await worker.post("/sessions/sess_1/approvals/apr_nope", {"decision": "approve"})
    assert wrong.status_code == 404
    assert wrong.json()["error"] == "approval_not_found"

    invalid = await worker.post(f"/sessions/sess_1/approvals/{approval['id']}", {"decision": "maybe"})
    assert invalid.status_code == 422

    response = await worker.post(f"/sessions/sess_1/approvals/{approval['id']}", {"decision": "approve", "reason": "ok"})
    assert response.status_code == 200
    assert response.json() == {"approvalId": approval["id"], "decision": "approve"}
    assert await asyncio.wait_for(pending, 2) is True
    assert (await worker.status())["pendingApproval"] is None

    # Already resolved: a second decision is a 404, never a second approval.
    replay = await worker.post(f"/sessions/sess_1/approvals/{approval['id']}", {"decision": "deny"})
    assert replay.status_code == 404


# ------------------------------------------------------------------ 409 / 429 / 404


async def test_duplicate_session_id_is_409(worker):
    await joined(worker)
    response = await worker.create()
    assert response.status_code == 409
    assert response.json()["error"] == "session_exists"


async def test_second_active_session_is_429_worker_busy(worker):
    await joined(worker)
    response = await worker.create(sessionId="sess_2")
    assert response.status_code == 429
    assert response.json()["error"] == "worker_busy"

    await worker.post("/sessions/sess_1/stop")
    response = await worker.create(sessionId="sess_2")
    assert response.status_code == 202


@pytest.mark.parametrize(("method", "path", "body"), SESSION_ROUTES)
async def test_unknown_session_is_404(worker, method, path, body):
    response = await worker.client.request(method, path.replace("sess_1", "sess_missing"), json=body, headers=AUTH)
    assert response.status_code == 404
    assert response.json()["error"] == "session_not_found"


async def test_unknown_route_is_404_json(worker):
    response = await worker.client.get("/nope", headers=AUTH)
    assert response.status_code == 404
    assert response.json() == {"error": "not_found", "message": "Not Found"}


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/sessions/sess_1/transcript", {"chunks": [{"text": "hi"}]}),
        ("POST", "/sessions/sess_1/command", {"text": "do it"}),
        ("POST", "/sessions/sess_1/screen-share", {"enabled": True}),
        ("POST", "/sessions/sess_1/pause", {}),
        ("POST", "/sessions/sess_1/resume", {}),
    ],
)
async def test_meeting_controls_before_admission_are_409(make_worker, method, path, body):
    worker = await make_worker(
        driver_factory=lambda _s, _c: NeverAdmittedDriver(), engine_factory=fake_engine_factory([])
    )
    assert (await worker.create()).status_code == 202
    await worker.wait_status("awaiting_admit")
    response = await worker.client.request(method, path, json=body, headers=AUTH)
    assert response.status_code == 409
    assert response.json()["error"] == "invalid_state"


async def test_controls_after_stop_are_409(worker):
    await joined(worker)
    await worker.post("/sessions/sess_1/stop")
    for path, body in [
        ("/sessions/sess_1/command", {"text": "x"}),
        ("/sessions/sess_1/transcript", {"chunks": [{"text": "x"}]}),
        ("/sessions/sess_1/screen-share", {"enabled": True}),
    ]:
        response = await worker.post(path, body)
        assert response.status_code == 409, path
        assert response.json()["error"] == "invalid_state"
    shot = await worker.client.get("/sessions/sess_1/screenshot", headers=AUTH)
    assert shot.status_code == 409


# ------------------------------------------------------------------ 422 validation


@pytest.mark.parametrize(
    "meet_url",
    [
        "http://meet.google.com/abc-defg-hij",
        "https://meet.google.com.evil.example/abc",
        "https://evil.example/meet.google.com/abc",
        "https://meet.google.com:8443/abc-defg-hij",
        "https://user:pw@meet.google.com/abc-defg-hij",
        "https://meet.google.com/",
        "https://meet.google.com",
        " https://meet.google.com/abc-defg-hij",
        "https://meet.google.com/abc defg",
        "https://meet.google.com/abc\n",
        "javascript:alert(1)",
        "https://meet.google.com./abc-defg-hij",
    ],
)
async def test_invalid_meet_url_is_422_without_leaking_tokens(worker, meet_url):
    response = await worker.create(meetUrl=meet_url)
    assert response.status_code == 422
    data = response.json()
    assert data["error"] == "invalid_request"
    assert any(d["loc"][-1] == "meetUrl" for d in data["details"])
    assert all(set(d) == {"loc", "msg", "type"} for d in data["details"])
    assert CALLBACK_TOKEN not in response.text
    assert PAT_TOKEN not in response.text
    assert worker.manager.active_count == 0


async def test_other_validation_errors_never_echo_input(worker):
    response = await worker.client.post(
        "/sessions",
        json=session_body(callbackUrl="ftp://x", sessionId="bad id!", callbackToken=CALLBACK_TOKEN),
        headers=AUTH,
    )
    assert response.status_code == 422
    fields = {d["loc"][-1] for d in response.json()["details"]}
    assert {"callbackUrl", "sessionId"} <= fields
    assert CALLBACK_TOKEN not in response.text and PAT_TOKEN not in response.text

    missing = await worker.client.post("/sessions", json={"meetUrl": "x", "patToken": PAT_TOKEN}, headers=AUTH)
    assert missing.status_code == 422
    assert PAT_TOKEN not in missing.text


async def test_blank_command_and_empty_transcript_are_422(worker):
    await joined(worker)
    assert (await worker.post("/sessions/sess_1/command", {"text": "   "})).status_code == 422
    assert (await worker.post("/sessions/sess_1/transcript", {"chunks": []})).status_code == 422


# ------------------------------------------------------------------ 502 upstream


async def test_screen_share_driver_error_is_502(make_worker):
    worker = await make_worker(driver_factory=lambda _s, _c: BrokenShareDriver(), engine_factory=fake_engine_factory([]))
    await joined(worker)
    response = await worker.post("/sessions/sess_1/screen-share", {"enabled": True})
    assert response.status_code == 502
    assert response.json()["error"] == "screen_share_failed"
    assert (await worker.status())["screenSharing"] is False


async def test_screen_share_not_taking_effect_is_502(make_worker):
    worker = await make_worker(driver_factory=lambda _s, _c: StuckShareDriver(), engine_factory=fake_engine_factory([]))
    await joined(worker)
    response = await worker.post("/sessions/sess_1/screen-share", {"enabled": True})
    assert response.status_code == 502
    assert response.json()["error"] == "screen_share_failed"


async def test_screenshot_driver_error_is_502(make_worker):
    worker = await make_worker(driver_factory=lambda _s, _c: BrokenShotDriver(), engine_factory=fake_engine_factory([]))
    await joined(worker)
    response = await worker.client.get("/sessions/sess_1/screenshot", headers=AUTH)
    assert response.status_code == 502
    assert response.json()["error"] == "screenshot_failed"


# ------------------------------------------------------------------ production wiring


async def test_default_wiring_boots_real_freefall_engine_with_fake_driver(monkeypatch, recorder):
    """`create_app()` from env alone: COWORKER_FAKE_DRIVER=1 + FREEFALL_PROVIDER=fake:demo."""
    import httpx

    from coworker.app import create_app
    from coworker.config import get_settings
    from coworker.freefall_engine import FreefallCoworkerEngine

    monkeypatch.setenv("WORKER_SECRET", SECRET)
    monkeypatch.setenv("COWORKER_FAKE_DRIVER", "1")
    monkeypatch.setenv("FREEFALL_PROVIDER", "fake:demo")
    monkeypatch.setenv("FREEFALL_DECIDER", "local")
    get_settings.cache_clear()
    app = create_app()
    manager = app.state.manager
    assert app.state.settings.fake_driver is True
    assert app.state.settings.freefall_provider == "fake:demo"

    # Route this manager's callbacks to the recorder (the app builds its own clients otherwise).
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler)) as cb_http:
        manager._http_client = cb_http
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://worker") as client:
            try:
                response = await client.post("/sessions", json=session_body(), headers=AUTH)
                assert response.status_code == 202, response.text

                async def in_meeting() -> bool:
                    r = await client.get("/sessions/sess_1", headers=AUTH)
                    return r.json()["status"] == "in_meeting"

                await wait_until(in_meeting)
                session = manager._sessions["sess_1"]
                assert isinstance(session.driver, FakeMeetDriver)
                assert isinstance(session.engine, FreefallCoworkerEngine)
                await wait_until(lambda: recorder.find("engine_started"))
                meta = recorder.find("engine_started")[0]["event"]["meta"]
                assert meta["provider"] == "fake:demo"
                assert meta["decider"] == "local"
                assert meta["dryRun"] is True
            finally:
                await manager.shutdown()


async def test_production_wiring_uses_playwright_driver_without_launching():
    from coworker.app import default_factories
    from coworker.freefall_engine import FreefallCoworkerEngine
    from coworker.meet_driver import PlaywrightMeetDriver
    from coworker.session import SessionContext

    from conftest import make_settings

    settings = make_settings(fake_driver=False, profile_dir="/tmp/never-created-profile")
    driver_factory, engine_factory = default_factories(settings)
    ctx = SessionContext("s", "m", "https://meet.google.com/a-b-c", None, None, None, None)
    driver = driver_factory(settings, ctx)
    assert isinstance(driver, PlaywrightMeetDriver)
    assert driver._pw is None and driver._page is None  # nothing launched yet
    assert isinstance(engine_factory(settings, ctx), FreefallCoworkerEngine)


async def test_missing_freefall_fails_session_start_with_503(monkeypatch, make_worker):
    """No silent fallback: without Freefall, POST /sessions is a 503 and nothing is registered."""
    worker = await make_worker()
    monkeypatch.setitem(sys.modules, "coworker.freefall_engine", None)  # import now raises ImportError
    response = await worker.create()
    assert response.status_code == 503
    assert response.json()["error"] == "driver_unavailable"
    assert "FreefallNotInstalledError" in response.json()["message"]
    assert worker.manager.active_count == 0


def test_importing_app_does_not_import_freefall_or_playwright():
    code = (
        "import sys, json, coworker.app, coworker.main;"
        "print(json.dumps(['freefall' in sys.modules, 'playwright.async_api' in sys.modules]))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True)
    assert json.loads(out.stdout.strip().splitlines()[-1]) == [False, False]
