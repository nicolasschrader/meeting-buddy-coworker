"""Shared fixtures: hermetic env, a recording callback backend, and an in-process worker app."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from coworker import callbacks as callbacks_module
from coworker.app import create_app, default_factories
from coworker.config import Settings, get_settings
from coworker.mcp_bridge import set_active_bridge
from coworker.session import SessionManager

SECRET = "test-worker-secret"
AUTH = {"Authorization": f"Bearer {SECRET}"}
CALLBACK_URL = "https://buddy.example/api/coworker/sess_1"
CALLBACK_TOKEN = "cb-token-SENSITIVE-123"
PAT_TOKEN = "pat-token-SENSITIVE-456"
MEET_URL = "https://meet.google.com/abc-defg-hij"
PREVIEW_URL = "https://novnc.example/vnc.html"


@pytest.fixture(autouse=True)
def hermetic_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """No ambient FREEFALL_*/COWORKER_* config, Freefall state in tmp, synthetic capture."""
    for name in list(os.environ):
        if name.startswith(("FREEFALL_", "COWORKER_")) or name in ("WORKER_SECRET", "NOVNC_PUBLIC_URL"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FREEFALL_DATA_DIR", str(tmp_path / "freefall"))
    monkeypatch.setenv("FREEFALL_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("COWORKER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("COWORKER_CAPTURE", "synthetic")
    monkeypatch.chdir(tmp_path)  # Freefall also reads ./freefall.toml
    monkeypatch.setattr(callbacks_module, "_BASE_BACKOFF_S", 0.0)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
    set_active_bridge(None)


# ------------------------------------------------------------------ callback recorder


@dataclass
class CallbackRecorder:
    """The Meeting Buddy backend: records every callback POST, answers 200 (or a scripted status)."""

    requests: list[dict[str, Any]] = field(default_factory=list)
    statuses: list[int] = field(default_factory=list)  # consumed first, then 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(
            {
                "path": request.url.path,
                "url": str(request.url),
                "authorization": request.headers.get("authorization"),
                "body": json.loads(request.content or b"{}"),
            }
        )
        status = self.statuses.pop(0) if self.statuses else 200
        return httpx.Response(status, json={"ok": status < 400})

    @property
    def events(self) -> list[dict[str, Any]]:
        return [r["body"] for r in self.requests if r["path"].endswith("/events")]

    @property
    def artifacts(self) -> list[dict[str, Any]]:
        return [r["body"] for r in self.requests if r["path"].endswith("/artifacts")]

    def event_types(self) -> list[str]:
        return [e["event"]["type"] for e in self.events if "event" in e]

    def find(self, event_type: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e.get("event", {}).get("type") == event_type]


@pytest.fixture
def recorder() -> CallbackRecorder:
    return CallbackRecorder()


@pytest.fixture
async def callback_http(recorder: CallbackRecorder) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler)) as client:
        yield client


# ------------------------------------------------------------------ settings / app


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "worker_secret": SECRET,
        "fake_driver": True,
        "freefall_provider": "fake:demo",
        "freefall_decider": "local",
        "novnc_public_url": PREVIEW_URL,
        "approval_timeout_s": 30,
    }
    values.update(overrides)
    return Settings(**values)


@dataclass
class Worker:
    app: Any
    manager: SessionManager
    client: httpx.AsyncClient
    recorder: CallbackRecorder

    async def create(self, **overrides: Any) -> httpx.Response:
        return await self.client.post("/sessions", json=session_body(**overrides), headers=AUTH)

    async def status(self, session_id: str = "sess_1") -> dict[str, Any]:
        response = await self.client.get(f"/sessions/{session_id}", headers=AUTH)
        assert response.status_code == 200, response.text
        return response.json()

    async def wait_status(self, *statuses: str, session_id: str = "sess_1", timeout: float = 10.0) -> dict[str, Any]:
        last: dict[str, Any] = {}

        async def check() -> bool:
            nonlocal last
            last = await self.status(session_id)
            return last["status"] in statuses

        await wait_until(check, timeout=timeout, message=lambda: f"status {statuses}, last {last}")
        return last

    async def post(self, path: str, body: dict[str, Any] | None = None) -> httpx.Response:
        return await self.client.post(path, json=body if body is not None else {}, headers=AUTH)


WorkerFactory = Callable[..., Awaitable[Worker]]


@pytest.fixture
async def make_worker(recorder: CallbackRecorder, callback_http: httpx.AsyncClient) -> AsyncIterator[WorkerFactory]:
    """Build a worker app. Default factories are the production wiring (`default_factories`)."""
    managers: list[SessionManager] = []
    clients: list[httpx.AsyncClient] = []

    async def build(*, driver_factory: Any = None, engine_factory: Any = None, **settings_overrides: Any) -> Worker:
        settings = make_settings(**settings_overrides)
        default_driver, default_engine = default_factories(settings)
        manager = SessionManager(
            settings,
            driver_factory=driver_factory or default_driver,
            engine_factory=engine_factory or default_engine,
            http_client=callback_http,
        )
        app = create_app(settings, manager)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://worker")
        managers.append(manager)
        clients.append(client)
        return Worker(app=app, manager=manager, client=client, recorder=recorder)

    yield build
    for manager in managers:
        await manager.shutdown()
    for client in clients:
        await client.aclose()


# ------------------------------------------------------------------ helpers


def session_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "sessionId": "sess_1",
        "meetingId": "meet_1",
        "meetUrl": MEET_URL,
        "displayName": "Co-Worker",
        "title": "Weekly sync",
        "language": "de",
        "callbackUrl": CALLBACK_URL,
        "callbackToken": CALLBACK_TOKEN,
        "patToken": PAT_TOKEN,
    }
    body.update(overrides)
    return {k: v for k, v in body.items() if v is not None}


async def wait_until(
    predicate: Callable[[], Any], *, timeout: float = 10.0, interval: float = 0.02, message: Any = None
) -> None:
    """Poll a (sync or async) predicate until truthy; fail with `message` on timeout."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        result = predicate()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return
        if loop.time() > deadline:
            detail = message() if callable(message) else message
            raise AssertionError(f"timed out after {timeout}s: {detail or 'condition not met'}")
        await asyncio.sleep(interval)


def is_subsequence(needles: list[str], haystack: list[str]) -> bool:
    it = iter(haystack)
    return all(any(n == h for h in it) for n in needles)
