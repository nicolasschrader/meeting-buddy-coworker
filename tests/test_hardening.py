"""Review fix round 1: secret-free child envs, redacted events, bounded queue, secret length."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import playwright.async_api
import pytest

from conftest import CALLBACK_TOKEN, PAT_TOKEN, wait_until
from test_freefall_engine import make_frame
from coworker import fakes, main as main_module
from coworker.config import SECRET_ENV_VARS, Settings, child_env
from coworker.freefall_engine import _QUEUE_MAX, FreefallCoworkerEngine
from coworker.meet_driver import PlaywrightMeetDriver
from coworker.session import redact, safe_error

PROVIDER_KEY = "sk-ant-THISISASECRETVALUE0123456789"


@pytest.fixture
def secret_env(monkeypatch):
    for name in SECRET_ENV_VARS:
        monkeypatch.setenv(name, f"secret-value-of-{name.lower()}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", PROVIDER_KEY)
    monkeypatch.setenv("HARMLESS_VAR", "kept")


def assert_no_secrets(env: dict[str, str]) -> None:
    assert not SECRET_ENV_VARS & env.keys()
    joined = "\n".join(env.values())
    assert "secret-value-of-" not in joined and PROVIDER_KEY not in joined


# ------------------------------------------------------------------ child environments


def test_child_env_strips_secrets_and_keeps_the_rest(secret_env):
    env = child_env(DISPLAY=":7")
    assert_no_secrets(env)
    assert env["HARMLESS_VAR"] == "kept" and env["DISPLAY"] == ":7"
    assert child_env({"WORKER_SECRET": "x", "PATH": "/bin"}) == {"PATH": "/bin"}


async def test_x11_tools_get_no_secrets(secret_env, tmp_path, monkeypatch):
    from freefall.clock import SessionClock
    from freefall.commands import parse_line

    from coworker.x11_executor import X11CommandSink

    envs: list[dict[str, str]] = []

    class Proc:
        returncode = 0

        async def communicate(self, stdin=None):
            return b"", b""

        async def wait(self):
            return 0

    async def fake_exec(*argv, **kwargs):
        envs.append(kwargs["env"])
        return Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr("coworker.x11_executor.shutil.which", lambda name: f"/usr/bin/{name}")
    work = tmp_path / "work"
    work.mkdir()
    sink = X11CommandSink(clock=SessionClock(), work_dirs=(str(work),), provider="anthropic:x", display_name=":42")
    for line in ("click 10 10", 'open "LibreOffice Calc"'):
        assert (await sink.execute(parse_line(line), make_frame())).error is None
    assert envs
    for env in envs:
        assert_no_secrets(env)
        assert env["DISPLAY"] == ":42"


async def test_chromium_and_scrot_get_no_secrets(secret_env, tmp_path, monkeypatch):
    launched: dict[str, Any] = {}

    async def launch_persistent_context(profile_dir, **kwargs):
        launched.update(kwargs)
        raise RuntimeError("stop after capturing the launch arguments")

    fake_pw = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch_persistent_context))

    async def start():
        return fake_pw

    monkeypatch.setattr(playwright.async_api, "async_playwright", lambda: SimpleNamespace(start=start))
    driver = PlaywrightMeetDriver(profile_dir=str(tmp_path / "profile"), display=":55")
    with pytest.raises(RuntimeError, match="stop after"):
        await driver._launch()
    env = launched["env"]
    assert_no_secrets(env)
    assert env["DISPLAY"] == ":55" and env["PULSE_SINK"] and env["PULSE_SOURCE"]
    assert env["HARMLESS_VAR"] == "kept"

    scrot_envs: list[dict[str, str]] = []

    async def fake_exec(*argv, **kwargs):
        scrot_envs.append(kwargs["env"])
        raise OSError("no scrot here")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(Exception):
        await driver.screenshot_desktop()
    assert_no_secrets(scrot_envs[0])


# ------------------------------------------------------------------ redaction


def test_safe_error_redacts_and_caps(secret_env):
    raw = (
        "POST https://user:hunter2pass@api.example/v1?access_token=abc123xyz&x=1 failed: "
        f"Authorization: Bearer eyJhbGciOi.payload.sig key={PROVIDER_KEY} "
        "worker=secret-value-of-worker_secret " + "x" * 1000
    )
    text = safe_error(RuntimeError(raw))
    assert len(text) <= 300
    for leaked in ("hunter2pass", "abc123xyz", "eyJhbGciOi", PROVIDER_KEY, "secret-value-of-worker_secret"):
        assert leaked not in text
    assert "Bearer [redacted]" in text and "api.example/v1" in text
    assert safe_error(ValueError()) == "ValueError"
    for plain in (
        "open https://example.com/docs?page=2",
        "Create a basic spreadsheet",
        "a basic summary of the meeting, bearer of bad news",
    ):
        assert redact(plain) == plain


async def test_session_events_redact_session_tokens(make_worker):
    worker = await make_worker()
    assert (await worker.create()).status_code == 202
    await worker.wait_status("in_meeting")
    session = worker.manager._sessions["sess_1"]
    worker.manager._emit(
        session, "info", f"upstream said Bearer {CALLBACK_TOKEN}", {"error": f"pat={PAT_TOKEN}", "n": 3}
    )
    await wait_until(lambda: worker.recorder.find("info"))
    event = worker.recorder.find("info")[-1]["event"]
    assert CALLBACK_TOKEN not in str(event) and PAT_TOKEN not in str(event)
    assert event["meta"]["n"] == 3


# ------------------------------------------------------------------ bounded queue


async def test_queue_is_bounded_and_drops_the_oldest_with_an_event():
    events: list[tuple[str, str, dict[str, Any] | None]] = []
    engine = FreefallCoworkerEngine(Settings(freefall_provider="fake:demo"))
    engine.hooks = SimpleNamespace(emit=lambda t, m, meta=None: events.append((t, m, meta)))
    tasks = [engine._enqueue(f"task {i}", source="command") for i in range(_QUEUE_MAX + 3)]
    assert len(engine.queue) == _QUEUE_MAX
    assert list(engine.queue)[0] is tasks[3] and list(engine.queue)[-1] is tasks[-1]
    dropped = [meta["taskId"] for t, _, meta in events if t == "task_failed" and meta["error"] == "queue_full"]
    assert dropped == [t.id for t in tasks[:3]]


# ------------------------------------------------------------------ fake driver screenshot


async def test_fake_driver_falls_back_to_1x1_without_x11(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    assert await fakes.FakeMeetDriver().screenshot("desktop") == fakes._PNG

    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setattr(fakes.shutil, "which", lambda name: "/usr/bin/scrot")

    async def broken_exec(*argv, **kwargs):
        raise OSError("no X server")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", broken_exec)
    assert await fakes.FakeMeetDriver().screenshot("desktop") == fakes._PNG
    assert await fakes.FakeMeetDriver().screenshot("page") == fakes._PNG


async def test_fake_driver_returns_a_real_x11_grab_when_available(monkeypatch, secret_env):
    real_png = b"\x89PNG\r\n\x1a\n" + b"x" * 64
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setattr(fakes.shutil, "which", lambda name: "/usr/bin/scrot")
    seen: list[dict[str, Any]] = []

    class Proc:
        async def wait(self):
            return 0

    async def scrot_exec(*argv, **kwargs):
        seen.append(kwargs["env"])
        with open(argv[-1], "wb") as fh:
            fh.write(real_png)
        return Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", scrot_exec)
    assert await fakes.FakeMeetDriver().screenshot("desktop") == real_png
    assert seen[0]["DISPLAY"] == ":99"
    assert_no_secrets(seen[0])


# ------------------------------------------------------------------ server startup


@pytest.mark.parametrize("secret", ["short", "fifteen-chars!!", " " * 20 + "abc"])
def test_main_refuses_short_worker_secret(monkeypatch, secret):
    monkeypatch.setattr(main_module, "get_settings", lambda: Settings(worker_secret=secret))
    monkeypatch.setattr(main_module.uvicorn, "run", lambda *a, **k: pytest.fail("server started"))
    with pytest.raises(SystemExit) as exc_info:
        main_module.main()
    assert exc_info.value.code == 2


def test_main_starts_with_a_16_char_secret(monkeypatch):
    started: list[Any] = []
    monkeypatch.setattr(main_module, "get_settings", lambda: Settings(worker_secret="x" * 16))
    monkeypatch.setattr(main_module.uvicorn, "run", lambda *a, **k: started.append(k))
    main_module.main()
    assert started
