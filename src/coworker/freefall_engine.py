"""`CoworkerEngine` on real Freefall: Brain + SafetyGate + capture + voice, acting on the X11 desktop.

Per session: Freefall config, provider, decider, clock, capture ring, voice loop, task queue.
Per task run: a fresh `KillSwitch`, `X11CommandSink`, `SafetyGate` and `Brain` (a denied line
trips Freefall's kill switch, which cannot be reset; gate state must not leak across runs).

Safety: the gate is always `live=True, confirmations=True` with `confirm=self._confirm_action`,
so every risky line goes to the human approval bridge. Dry-run lives only in the sink.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from .config import Settings, child_env
from .mcp_bridge import HooksCallbackSink, MeetingBuddyMCP, SheetSpec, clear_active_bridge, set_active_bridge
from .models import RiskLevel, TranscriptChunk
from .session import EngineHooks, SessionContext, safe_error
from .x11_executor import X11CommandSink, is_fake_provider

log = logging.getLogger(__name__)

_STOP_WAIT_S = 5.0
_DECIDE_TIMEOUT_S = 5.0
_DRAFT_TIMEOUT_S = 90.0
_TRANSCRIPT_KEEP = 200
_QUEUE_MAX = 64  # a flood of wake words must not pile up hours of desktop runs
_DEFAULT_SCREEN = (1280, 800)
WAKE_WORDS = ("co-worker", "coworker", "co worker", "buddy", "freefall", "assistent", "assistant")
LINUX_DESKTOP_HINT = (
    # Only what works in the image: xdg-open has no URL handler there (the one Chromium is the
    # Meet browser), and nothing saves produced files to disk.
    "This is a Linux desktop (X11, fluxbox) shared in a Google Meet call. Use ctrl shortcuts. "
    'open "LibreOffice Calc", open "LibreOffice Writer" and open "Chromium" are available. '
    "The Chromium window holds the meeting: never navigate its meeting tab away."
)
INTERRUPTED_NOTE = (
    "This task was interrupted by a pause after some steps may have run. Re-check the screen and "
    "do not repeat steps that are already done."
)

# An artifact is made only when asked to create one ("öffne das Dokument" stays a desktop task).
_CREATE = re.compile(
    r"\b(erstell\w*|schreib\w*|mach\w*|fass\w*|generier\w*|entw[iu]rf\w*|notier\w*|merk\w*|"
    r"recherchier\w*|zusammenfass\w*|nimm|create|write|make|draft|prepare|produce|generate|"
    r"summari[sz]e|research|take|capture|note|jot)\b",
    re.I,
)
# (pattern, task kind, artifact kind); first match wins.
_TASK_KINDS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"\b(excel|xlsx|spreadsheet|tabelle|sheet|kalkulation)\b", re.I), "spreadsheet", "excel"),
    (re.compile(r"\b(screenshot|bildschirmfoto)\b", re.I), "screenshot", "screenshot"),
    (re.compile(r"\b(research|recherche|recherchiere|researche)\b", re.I), "markdown", "research"),
    (
        re.compile(
            r"\b(markdown|spec|spezifikation|konzept|dokument|document|zusammenfassung|summary|"
            r"protokoll|minutes|pdf|bericht|report)\b",
            re.I,
        ),
        "markdown",
        "spec",
    ),
    (re.compile(r"\b(notiz|note|merke)\b", re.I), "note", "notes"),
)


def classify_task(text: str) -> tuple[str, str]:
    if not _CREATE.search(text):
        return "desktop", "notes"
    for pattern, kind, artifact in _TASK_KINDS:
        if pattern.search(text):
            return kind, artifact
    return "desktop", "notes"


def map_risk(verdict: Any) -> RiskLevel:
    """Freefall `Verdict.risk` -> approval level.

    A value above 1 is read as Freefall's raw 0..4 scale and divided by 4; the result is
    "high" at >= 0.8, "medium" at >= 0.4, else "low". None (a rule-based confirm: send,
    delete, multiline text, unknown focus), a bool, NaN or a non-number are all "high".
    """
    risk = getattr(verdict, "risk", None)
    if risk is None or isinstance(risk, bool):
        return "high"
    try:
        value = float(risk)
    except (TypeError, ValueError):
        return "high"
    if value > 1.0:  # a raw level on Freefall's 0..4 scale
        value = value / 4.0
    if value != value or value >= 0.8:  # NaN or high
        return "high"
    return "medium" if value >= 0.4 else "low"


@dataclass
class _Task:
    text: str
    source: str  # command | transcript | voice
    kind: str
    artifact_kind: str
    id: str = field(default_factory=lambda: f"task_{uuid4().hex[:10]}")
    attempts: int = 0
    meta: dict[str, Any] = field(default_factory=dict)


class _LogPrinter:
    """Freefall `Printer` stand-in: debug log only; user-visible output comes from the sink hook."""

    def __call__(self, msg: str) -> None:
        log.debug("freefall: %s", msg)

    def raw(self, msg: str) -> None:
        log.debug("freefall: %s", msg)


class _VoiceEventTap(list):
    """`VoicePipeline.events` that keeps nothing (the stock list grows for the whole meeting)."""

    def append(self, ev: Any) -> None:  # noqa: D401 - list API
        if getattr(ev, "kind", "") == "stt_error":
            log.warning("speech-to-text failed: %s", getattr(ev, "text", ""))


class SyntheticCapture:
    """Capture backend for tests and dry runs without an X server: a plain generated frame."""

    name = "synthetic"

    def grab(self, display: Any, max_edge: int) -> Any:
        from PIL import Image
        from freefall.capture.gate import fit_size

        w, h = fit_size(int(display.width_pt), int(display.height_pt), max_edge)
        return Image.new("RGB", (w, h), (36, 39, 46))


class ScrotBackend:
    """Fallback X11 grab through `scrot` (argv list, no shell)."""

    name = "scrot"

    def grab(self, display: Any, max_edge: int) -> Any:
        from PIL import Image
        from freefall.capture.gate import downscale

        fd, path = tempfile.mkstemp(prefix="coworker-grab-", suffix=".png")
        os.close(fd)
        try:
            subprocess.run(["scrot", "-o", "-z", path], check=True, timeout=5, capture_output=True, env=child_env())
            with Image.open(path) as img:
                return downscale(img.convert("RGB"), max_edge)
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass


def use_real_display() -> bool:
    """Grab the X server only on Linux with DISPLAY set (a Mac with XQuartz must never be grabbed)."""
    return (
        sys.platform.startswith("linux")
        and bool(os.environ.get("DISPLAY"))
        and os.environ.get("COWORKER_CAPTURE", "x11").lower() != "synthetic"
    )


def x11_display_geometry() -> Any:
    from freefall.types import DisplayGeometry

    w, h = _DEFAULT_SCREEN
    found = False
    if use_real_display():
        try:
            import mss

            with mss.mss() as sct:
                mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                w, h, found = int(mon["width"]), int(mon["height"]), True
        except Exception:
            found = False
        if not found and shutil.which("xdpyinfo"):
            try:
                out = subprocess.run(["xdpyinfo"], capture_output=True, text=True, timeout=5, env=child_env()).stdout
                m = re.search(r"dimensions:\s+(\d+)x(\d+)", out)
                if m:
                    w, h, found = int(m.group(1)), int(m.group(2)), True
            except Exception:
                found = False
    if not found:
        m = re.match(r"(\d+)x(\d+)", os.environ.get("SCREEN_GEOMETRY", ""))
        if m:
            w, h = int(m.group(1)), int(m.group(2))
    return DisplayGeometry(display_id=0, x=0.0, y=0.0, width_pt=float(w), height_pt=float(h), scale=1.0, is_main=True)


def make_capture_backend(display: Any) -> Any:
    if not use_real_display():
        return SyntheticCapture()
    try:
        from freefall.capture.backends import MSSBackend

        backend = MSSBackend()
        backend.grab(display, 320)
        return backend
    except Exception as exc:
        log.warning("mss capture unavailable (%s); using scrot", exc)
    if shutil.which("scrot"):
        return ScrotBackend()
    raise RuntimeError("no X11 capture backend: mss failed and scrot is not installed")


async def pulse_chunks(device: str, rate: int = 16000, chunk_ms: int = 30) -> AsyncIterator[tuple[bytes, int]]:
    """16 kHz mono PCM16 from a PulseAudio source (`meet_sink.monitor`): sounddevice, else parec."""
    os.environ.setdefault("PULSE_SOURCE", device)  # the ALSA pulse plugin records from it
    blocksize = rate * chunk_ms // 1000
    try:
        import sounddevice as sd
    except Exception:
        sd = None
    if sd is not None:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=200)

        def callback(indata: Any, frames: int, t: Any, status: Any) -> None:
            data = bytes(indata)
            loop.call_soon_threadsafe(lambda: queue.full() or queue.put_nowait(data))

        stream = None
        for dev in (device, None):
            try:
                stream = sd.RawInputStream(
                    samplerate=rate, channels=1, dtype="int16", blocksize=blocksize, callback=callback, device=dev
                )
                break
            except Exception as exc:
                log.info("sounddevice input %r unavailable: %s", dev, exc)
        if stream is not None:
            with stream:
                while True:
                    yield await queue.get(), rate
    if shutil.which("parec") is None:
        raise RuntimeError("no audio capture: sounddevice failed and parec is not installed")
    proc = await asyncio.create_subprocess_exec(
        "parec",
        f"--device={device}",
        "--format=s16le",
        f"--rate={rate}",
        "--channels=1",
        f"--latency-msec={chunk_ms}",
        "--raw",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=child_env(),
    )
    try:
        assert proc.stdout is not None
        while True:
            try:
                data = await proc.stdout.readexactly(blocksize * 2)
            except asyncio.IncompleteReadError:
                break
            yield data, rate
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


class FreefallCoworkerEngine:
    """Session-scoped co-worker: transcript/voice/commands -> task queue -> Freefall Brain or tools."""

    def __init__(
        self,
        settings: Settings,
        context: SessionContext | None = None,
        *,
        dry_run: bool | None = None,
        audio_source: AsyncIterator[tuple[bytes, int]] | None = None,
        capture_backend: Any = None,
    ) -> None:
        self.settings = settings
        self.context = context
        fake = is_fake_provider(settings.freefall_provider)
        self.dry_run = bool(settings.freefall_dry_run or fake) if dry_run is None else bool(dry_run or fake)
        self._audio_source = audio_source
        self._capture_backend = capture_backend
        self.hooks: EngineHooks | None = None
        self.mcp: MeetingBuddyMCP | None = None
        self.cfg: Any = None
        self.provider: Any = None
        self.decider: Any = None
        self.clock: Any = None
        self.display: Any = None
        self.ring: Any = None
        self.capturer: Any = None
        self.transcript: deque[TranscriptChunk] = deque(maxlen=_TRANSCRIPT_KEEP)
        self.queue: deque[_Task] = deque()
        self.paused = False
        self._started = False
        self._stopping = False
        self._stopped = False
        self._wake = asyncio.Event()
        self._worker: asyncio.Task[None] | None = None
        self._audio: asyncio.Task[None] | None = None
        self._run: asyncio.Task[None] | None = None
        self._current: _Task | None = None
        self._killswitch: Any = None
        self._sink: X11CommandSink | None = None
        self._brain: Any = None
        self._said: list[str] = []
        self._background: set[asyncio.Task[Any]] = set()
        self._capture_restarted = False

    # ------------------------------------------------------------------ protocol

    async def start(self, context: SessionContext, hooks: EngineHooks) -> None:
        if self._started or self._stopping:
            return
        from freefall.capture import FrameRing
        from freefall.clock import SessionClock
        from freefall.decide import get_decider
        from freefall.providers import get_provider

        self.context, self.hooks = context, hooks
        self.cfg = self._load_config(context)
        self.provider = get_provider(self.cfg.provider, self.cfg)
        try:
            self.decider = get_decider(self.cfg.decider, self.cfg)
        except Exception as exc:
            log.warning("decider %s unavailable (%s); using the offline local decider", self.cfg.decider, exc)
            self.decider = get_decider("local", self.cfg)
        self.clock = SessionClock()
        self.display = await asyncio.to_thread(x11_display_geometry)
        backend = self._capture_backend or await asyncio.to_thread(make_capture_backend, self.display)
        self._capture_backend = backend
        self.ring = FrameRing(self.cfg.ring_size)
        self.capturer = self._new_capturer().start()
        self.mcp = MeetingBuddyMCP.for_context(HooksCallbackSink(hooks), context, screenshot=self.capture_desktop_png)
        set_active_bridge(self.mcp)
        self._started = True
        self._worker = asyncio.create_task(self._worker_loop(), name=f"coworker-worker:{context.session_id}")
        if self._audio_source is not None or str(self.settings.freefall_stt).strip().lower() != "off":
            self._audio = asyncio.create_task(self._audio_loop(), name=f"coworker-audio:{context.session_id}")
        hooks.emit(
            "engine_started",
            "Co-worker engine ready",
            {
                "provider": self.cfg.provider,
                "decider": getattr(self.decider, "name", self.cfg.decider),
                "dryRun": self.dry_run,
                "stt": self.cfg.stt,
                "language": self.cfg.stt_language,
                "capture": getattr(backend, "name", "?"),
            },
        )

    async def ingest_transcript(self, chunks: list[TranscriptChunk]) -> None:
        for chunk in chunks:
            self._buffer(chunk)
            await self._route_utterance(chunk.text, source="transcript", speaker=chunk.speaker)

    async def submit_command(self, text: str) -> None:
        text = (text or "").strip()
        if not text:
            raise ValueError("command text must not be blank")
        self._enqueue(text, source="command")

    enqueue_command = submit_command

    async def pause(self) -> None:
        if self.paused:
            return
        self.paused = True
        task, run = self._current, self._run
        if self._killswitch is not None:
            self._killswitch.trigger("paused")
        acting = task is not None and task.kind == "desktop" and self._brain is not None
        if run is not None and not run.done() and acting:
            # Cancelling denies a pending approval (SafetyGateBridge) and Brain.run releases input.
            run.cancel()
            await asyncio.wait({run}, timeout=_STOP_WAIT_S)
            if task.attempts >= 1:
                self._emit("task_failed", f"Task interrupted twice: {task.text[:200]}", {"taskId": task.id})
            else:
                task.attempts += 1
                self.queue.appendleft(task)

    async def resume(self) -> None:
        if not self.paused:
            return
        self.paused = False
        if self.queue and self.hooks is not None:
            self.hooks.set_task_active(True)
        self._wake.set()

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopping = True
        if self._killswitch is not None:
            self._killswitch.trigger("session stopped")
        tasks = [t for t in (self._run, self._worker, self._audio, *self._background) if t is not None and not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.wait(set(tasks), timeout=_STOP_WAIT_S)
        if self._sink is not None:
            try:
                await asyncio.wait_for(self._sink.arelease_all(), timeout=_STOP_WAIT_S)
            except Exception:
                log.exception("releasing held X11 input failed")
        if self.capturer is not None:
            try:
                await asyncio.wait_for(asyncio.to_thread(self.capturer.stop), timeout=_STOP_WAIT_S)
            except Exception:
                log.exception("stopping the capturer failed")
        if self.mcp is not None:
            clear_active_bridge(self.mcp)
        try:
            from freefall.providers._http import aclose_all

            await asyncio.wait_for(aclose_all(), timeout=2.0)
        except Exception:
            pass
        self.queue.clear()
        self._stopped = True

    # ------------------------------------------------------------------ config

    def _load_config(self, context: SessionContext) -> Any:
        from freefall.config import load_config

        language = (context.language or self.settings.freefall_stt_language or "").strip()
        return load_config(
            overrides={
                "provider": self.settings.freefall_provider,
                "decider": self.settings.freefall_decider,
                "stt": self.settings.freefall_stt,
                "stt_language": language,
                "dry_run": self.dry_run,
            }
        )

    # ------------------------------------------------------------------ approvals

    async def _confirm_action(self, cmd: Any, verdict: Any) -> bool:
        """Freefall `SafetyGate.confirm`: ask the human. Only an explicit approve returns True."""
        if self.hooks is None or self.paused or self._stopping:
            return False
        from freefall.commands import describe_command

        action = describe_command(cmd)
        if cmd.verb in ("type", "el_type") and len(action) > 120:
            action = action[:117] + "..."
        reason = (getattr(verdict, "reason", "") or "Freefall safety gate asks before this action")[:300]
        risk = map_risk(verdict)
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        try:
            approved = await self.hooks.request_approval(action[:300], reason, risk)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("approval request failed; denying %s", cmd.verb)
            return False
        finally:
            brain = self._brain
            if brain is not None:  # waiting for a human is not the task's time budget
                brain.cfg.max_seconds += loop.time() - t0
        return approved is True and not self.paused and not self._stopping

    # ------------------------------------------------------------------ intake

    def _buffer(self, chunk: TranscriptChunk) -> None:
        self.transcript.append(chunk)

    def _wake_words(self) -> tuple[str, ...]:
        name = (self.context.display_name if self.context else None) or ""
        extra = (name.strip().lower(),) if len(name.strip()) >= 3 else ()
        return WAKE_WORDS + extra

    def _wake_alternation(self) -> str:
        return "|".join(re.escape(w) for w in sorted(self._wake_words(), key=len, reverse=True))

    def _mentions_wake_word(self, text: str) -> bool:
        # Whole words only: "Angebot" never wakes a bot named "Bot", nor "maximal" one named "Max".
        return re.search(rf"(?<!\w)(?:{self._wake_alternation()})(?!\w)", text, flags=re.I) is not None

    def _addressed_by_name(self, text: str) -> bool:
        """The utterance opens with the wake word ("Hey Coworker, ..."): an explicit address."""
        return self._address_re().match(text) is not None

    def _address_re(self) -> re.Pattern[str]:
        return re.compile(rf"^\W*(?:(?:hey|hallo|hi|ok|okay)\W+)?(?:{self._wake_alternation()})(?!\w)\W*", re.I)

    def _strip_wake_word(self, text: str) -> str:
        stripped = self._address_re().sub("", text, count=1).strip()
        return stripped or text.strip()

    async def _route_utterance(self, text: str, *, source: str, speaker: str | None = None) -> _Task | None:
        """Addressed to the co-worker? Wake word first (meetings are full of imperatives),
        then Freefall's decider (`addressed_to_agent`, `risk`)."""
        text = (text or "").strip()
        if self.decider is None or not text or not self._mentions_wake_word(text):
            return None
        from freefall.decide.base import addressed_to_agent, risk

        probability: float | None = None
        risk_score: float | None = None
        try:
            answers = await asyncio.wait_for(
                self.decider.decide([addressed_to_agent(), risk()], text=text), timeout=_DECIDE_TIMEOUT_S
            )
            for a in answers:
                if a.name == "addressed_to_agent":
                    probability = a.probability
                elif a.name == "risk" and a.score is not None:
                    risk_score = float(a.score)
        except Exception as exc:
            log.warning("decider failed on an utterance: %s", type(exc).__name__)
        offline = getattr(self.decider, "name", "") == "local"
        # The offline heuristic only spots imperatives and cannot tell who is spoken to, so offline
        # the utterance must open with the wake word; an online decider must judge it addressed.
        addressed = self._addressed_by_name(text) if offline else (probability or 0.0) >= 0.5
        if probability is None or not addressed:
            # Fail closed: speech nobody judged as addressed never starts a task.
            self._emit("utterance_ignored", f"Not taken as a task: {text[:200]}", {"source": source})
            return None
        meta = {"probability": round(probability, 3), "speaker": speaker}
        if risk_score is not None:
            meta["risk"] = round(risk_score, 3)
        self._emit("task_detected", f"Task detected: {text[:200]}", {"source": source, **meta})
        return self._enqueue(self._strip_wake_word(text), source=source, meta=meta)

    def _enqueue(self, text: str, *, source: str, meta: dict[str, Any] | None = None) -> _Task:
        kind, artifact_kind = classify_task(text)
        task = _Task(text=text[:4000], source=source, kind=kind, artifact_kind=artifact_kind, meta=meta or {})
        if len(self.queue) >= _QUEUE_MAX:
            dropped = self.queue.popleft()  # oldest first: the newest request is the one people wait for
            log.warning("task queue full (%d); dropping %s", _QUEUE_MAX, dropped.id)
            self._emit(
                "task_failed",
                f"Dropped, queue full: {dropped.text[:200]}",
                {"taskId": dropped.id, "error": "queue_full"},
            )
        self.queue.append(task)
        self._emit("task_queued", f"Queued: {task.text[:200]}", {"taskId": task.id, "kind": kind, "source": source})
        self._wake.set()
        return task

    # ------------------------------------------------------------------ worker

    async def _worker_loop(self) -> None:
        while not self._stopping:
            if self.paused or not self.queue:
                if self.hooks is not None and not self.queue and self._current is None:
                    self.hooks.set_task_active(False)
                self._wake.clear()
                await self._wake.wait()
                continue
            task = self.queue.popleft()
            self._current = task
            if self.hooks is not None:
                self.hooks.set_task_active(True)
            self._run = asyncio.create_task(self._execute(task), name=f"coworker-task:{task.id}")
            try:
                await asyncio.wait({self._run})
            finally:
                self._run, self._current = None, None

    async def _execute(self, task: _Task) -> None:
        self._emit("task_running", f"Working on: {task.text[:200]}", {"taskId": task.id, "kind": task.kind})
        try:
            if task.kind == "markdown":
                await self._make_markdown(task)
            elif task.kind == "spreadsheet":
                await self._make_spreadsheet(task)
            elif task.kind == "note":
                await self.mcp.post_note(task.text, title="Note")
                self._emit("task_completed", "Note posted", {"taskId": task.id})
            elif task.kind == "screenshot":
                await self.mcp.capture_screenshot(title=task.text[:300])
                self._emit("task_completed", "Screenshot published", {"taskId": task.id})
            else:
                await self._run_desktop(task)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("task %s failed", task.id)
            self._emit("task_failed", f"Task failed: {type(exc).__name__}", {"taskId": task.id, "error": safe_error(exc)})

    async def _run_desktop(self, task: _Task) -> None:
        from freefall.brain import Brain, BrainConfig
        from freefall.safety import KillSwitch, SafetyGate
        from freefall.tasks import TaskStore

        cfg = self.cfg
        killswitch = KillSwitch()
        sink = X11CommandSink(
            clock=self.clock,
            killswitch=killswitch,
            display=self.display,
            dry_run=self.dry_run,
            provider=cfg.provider,
            display_name=self.settings.display,
            is_paused=lambda: self.paused or self._stopping,
            on_command=self._on_command,
        )
        gate = SafetyGate(
            self.decider,
            threshold=cfg.risk_threshold,
            timeout_s=cfg.risk_timeout_s,
            mode="mutating",
            confirm=self._confirm_action,
            live=True,  # never False: live=False silently runs lines the gate wants confirmed
            confirmations=True,
            platform="linux",
            fast_path=cfg.risk_fast_path,
        )
        brain = Brain(
            provider=self.provider,
            decider=self.decider,
            ring=self.ring,
            executor=sink,
            gate=gate,
            clock=self.clock,
            telemetry=None,
            tasks=TaskStore(":memory:"),
            killswitch=killswitch,
            printer=_LogPrinter(),
            config=BrainConfig(
                max_turns=cfg.turns_for("dry-run" if self.dry_run else "drive"),
                max_seconds=cfg.max_seconds,
                max_tokens=cfg.max_tokens,
                frames_per_turn=cfg.frames_per_turn,
                app_response_timeout_s=cfg.app_response_timeout_s,
                coordinate_space=cfg.coordinate_space,
                language=cfg.stt_language,
                dry_run=self.dry_run,
                platform="linux",
                app_client=False,
                draw=False,
                show_events=False,
            ),
        )
        brain.hints.append(LINUX_DESKTOP_HINT)
        if task.attempts:
            brain.feedback.append(INTERRUPTED_NOTE)
        self._killswitch, self._sink, self._brain, self._said = killswitch, sink, brain, []
        try:
            result = await brain.run(task.text)
        finally:
            sink.release_all()
            await sink.aclose()
            self._killswitch, self._brain = None, None
        await self._report_run(task, result, sink)

    async def _report_run(self, task: _Task, result: Any, sink: X11CommandSink) -> None:
        status = result.status
        ok = status in ("done", "asked") or (status == "unverified" and self.dry_run)
        summary = (result.summary or "").strip()
        meta = {
            "taskId": task.id,
            "status": status,
            "turns": result.turns,
            "commands": result.commands,
            "dryRun": self.dry_run,
            **({"error": safe_error(str(result.error))} if result.error else {}),
        }
        if status == "asked" and self._said:
            await self.mcp.post_note(self._said[-1], title="Question from the co-worker")
        if ok:
            lines = [
                f"# Co-worker run: {task.text[:120]}",
                "",
                f"- Status: **{status}**{' (dry run, nothing was sent to the desktop)' if self.dry_run else ''}",
                f"- Turns: {result.turns}, commands: {result.commands}",
            ]
            if summary:
                lines += ["", "## Summary", "", summary]
            if self._said:
                lines += ["", "## Said", ""] + [f"- {s}" for s in self._said]
            actions = [c.raw for c in sink.executed if c.verb not in ("say", "done", "note", "task")]
            if actions:
                lines += ["", "## Actions", "", "```"] + actions[:200] + ["```"]
            await self.mcp.write_markdown(f"Co-worker run {task.id}", "\n".join(lines) + "\n", kind="notes")
            self._emit("task_completed", summary[:500] or f"Task {status}", meta)
        else:
            self._emit("task_failed", summary[:500] or f"Task ended: {status}", meta)

    def _on_command(self, cmd: Any, res: Any) -> None:
        """Sink hook: every line the Brain sends after the safety gate."""
        if cmd.verb == "say":
            text = str(cmd.args.get("text", ""))
            self._said.append(text)
            self._emit("agent_said", text[:500])
        elif cmd.verb == "note" and res.error is None:
            self._spawn(self.mcp.post_note(str(cmd.args.get("text", "")), title="Co-worker note"))
        elif cmd.verb == "done":
            return
        elif cmd.verb in ("click", "double", "drag", "scroll", "type", "press", "hold", "open", "copy"):
            line = cmd.raw if cmd.verb != "type" else f'type "{str(cmd.args.get("text", ""))[:60]}"'
            meta = {"line": line, "ok": res.error is None, "dryRun": self.dry_run}
            if res.error:
                meta["error"] = safe_error(str(res.error), 200)
            self._emit("action", line[:200], meta)

    # ------------------------------------------------------------------ artifacts

    def _context_text(self, limit: int = 12_000) -> str:
        lines = [f"{c.speaker or 'unknown'}: {c.text}" for c in self.transcript]
        text = "\n".join(lines)
        return text[-limit:]

    def _title_for(self, task: _Task) -> str:
        title = re.sub(r"\s+", " ", task.text).strip(" .!?")
        return (title[:80] or "Meeting artifact").strip()

    def _drafts_with_model(self) -> bool:
        return not is_fake_provider(self.cfg.provider)

    async def _draft(self, system: str, user: str, max_tokens: int = 4000) -> str:
        from freefall.types import Message

        async def collect() -> str:
            text, attempt = "", 0
            async for chunk in self.provider.stream(
                [Message("system", system), Message("user", user)], max_tokens=max_tokens
            ):
                offset = getattr(chunk, "offset", None)
                chunk_attempt = getattr(chunk, "attempt", 0)
                if chunk_attempt > attempt:
                    text, attempt = "", chunk_attempt
                if offset is None:
                    text += str(chunk)
                else:
                    text = text[:offset] + str(chunk) + text[offset + len(chunk) :]
            return text

        return (await asyncio.wait_for(collect(), timeout=_DRAFT_TIMEOUT_S)).strip()

    async def _make_markdown(self, task: _Task) -> None:
        title = self._title_for(task)
        context = self._context_text()
        markdown = ""
        if self._drafts_with_model():
            try:
                markdown = await self._draft(
                    "You write concise, well-structured Markdown documents for a team meeting. "
                    f"Write in the meeting's language ({self.cfg.stt_language or 'match the transcript'}). "
                    "Output only the Markdown document.",
                    f"Request: {task.text}\n\nMeeting transcript (most recent last):\n{context or '(none yet)'}",
                )
            except Exception as exc:
                log.warning("markdown draft failed (%s); using the template", type(exc).__name__)
        if not markdown:
            markdown = self._markdown_template(task, title, context)
        result = await self.mcp.write_markdown(
            title, markdown, kind=task.artifact_kind, pdf=bool(re.search(r"\bpdf\b", task.text, re.I))
        )
        names = ", ".join(a["filename"] for a in result["artifacts"])
        self._emit("task_completed", f"Published {names}", {"taskId": task.id, "kind": task.artifact_kind})

    def _markdown_template(self, task: _Task, title: str, context: str) -> str:
        heading = "Research" if task.artifact_kind == "research" else "Spec"
        recent = [f"- **{c.speaker or 'unknown'}**: {c.text}" for c in list(self.transcript)[-30:]]
        return "\n".join(
            [
                f"# {title}",
                "",
                f"_{heading} draft from the meeting{f' “{self.context.title}”' if self.context and self.context.title else ''}._",
                "",
                "## Request",
                "",
                task.text,
                "",
                "## Meeting context",
                "",
                *(recent or ["_No transcript yet._"]),
                "",
                "## Next steps",
                "",
                "- [ ] Review this draft",
                "",
            ]
        )

    async def _make_spreadsheet(self, task: _Task) -> None:
        title = self._title_for(task)
        sheets: list[SheetSpec] = []
        if self._drafts_with_model():
            try:
                raw = await self._draft(
                    "You turn meeting requests into spreadsheets. Reply with strict JSON only: "
                    '{"title": str, "sheets": [{"name": str, "columns": [str], "rows": [[value]]}]}.',
                    f"Request: {task.text}\n\nMeeting transcript:\n{self._context_text(8000) or '(none yet)'}",
                )
                data = json.loads(raw[raw.find("{") : raw.rfind("}") + 1])
                sheets = [SheetSpec.model_validate(s) for s in data.get("sheets", [])]
                title = str(data.get("title") or title)[:120]
            except Exception as exc:
                log.warning("spreadsheet draft failed (%s); using the template", type(exc).__name__)
                sheets = []
        if not sheets:
            rows = [[c.tsMs, c.speaker or "", c.text] for c in self.transcript]
            sheets = [
                SheetSpec(name="Request", columns=["Request", "Source", "Task id"], rows=[[task.text, task.source, task.id]]),
                SheetSpec(name="Transcript", columns=["tsMs", "Speaker", "Text"], rows=rows),
            ]
        meta = await self.mcp.create_spreadsheet(title, sheets, kind=task.artifact_kind)
        self._emit("task_completed", f"Published {meta['filename']}", {"taskId": task.id, "kind": task.artifact_kind})

    # ------------------------------------------------------------------ screenshot

    async def capture_desktop_png(self) -> bytes:
        """PNG of the X desktop (mss, then scrot); else the newest frame; else a generated image."""
        if use_real_display():
            try:
                return await asyncio.to_thread(_grab_mss_png)
            except Exception as exc:
                log.info("mss screenshot failed: %s", exc)
            if shutil.which("scrot"):
                try:
                    return await self._grab_scrot_png()
                except Exception as exc:
                    log.info("scrot screenshot failed: %s", exc)
        newest = self.ring.newest() if self.ring is not None else None
        if newest is not None:
            return await asyncio.to_thread(_jpeg_to_png, newest.jpeg)
        return await asyncio.to_thread(_blank_png, *_DEFAULT_SCREEN)

    async def _grab_scrot_png(self) -> bytes:
        fd, path = tempfile.mkstemp(prefix="coworker-shot-", suffix=".png")
        os.close(fd)
        try:
            proc = await asyncio.create_subprocess_exec(
                "scrot", "-o", "-z", path, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                env=child_env(),
            )
            if await asyncio.wait_for(proc.wait(), timeout=10) != 0:
                raise RuntimeError("scrot failed")
            with open(path, "rb") as fh:
                return fh.read()
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    # ------------------------------------------------------------------ voice

    async def _audio_loop(self) -> None:
        from freefall.audio import VoicePipeline, make_stt
        from freefall.audio.stt import missing_key

        try:
            stt = make_stt(self.cfg.stt, self.cfg)
        except Exception as exc:
            self._emit("info", f"Speech-to-text unavailable: {safe_error(exc)}")
            return
        if missing_key(stt):
            self._emit("info", f"Speech-to-text {stt.name} has no API key; live audio is off")
            return
        restarts = 0
        while not self._stopping:
            pipeline = VoicePipeline(
                stt,
                None,  # every final reaches _route_utterance, which asks the decider once
                partial_every_s=self.cfg.partial_every_s,
                early=False,
                events=_VoiceEventTap(),
                on_final=self._on_voice_final,  # finals only: on_intent would enqueue the same utterance twice
            )
            source = self._audio_source or pulse_chunks(self.settings.pulse_monitor_source)
            try:
                await pipeline.run(source)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("voice input stopped: %s", exc)
                self._emit("info", f"Live audio stopped: {type(exc).__name__}")
            if self._audio_source is not None or restarts >= 5:
                return
            restarts += 1
            await asyncio.sleep(min(30.0, 2.0**restarts))

    async def _on_voice_final(self, text: str) -> None:
        self._buffer(TranscriptChunk(text=text[:20_000], speaker="meeting"))
        await self._route_utterance(text, source="voice", speaker="meeting")

    # ------------------------------------------------------------------ misc

    def _new_capturer(self) -> Any:
        from freefall.capture import ChangeGate
        from freefall.capture.capturer import Capturer

        loop = asyncio.get_running_loop()
        return Capturer(
            self._capture_backend,
            self.display,
            self.clock,
            self.ring,
            fps=self.cfg.fps,
            max_edge=self.cfg.max_edge,
            jpeg_quality=self.cfg.jpeg_quality,
            gate=ChangeGate(self.cfg.change_threshold, self.cfg.heartbeat_s),
            on_capture_lost=lambda: loop.call_soon_threadsafe(self._on_capture_lost),
        )

    def _on_capture_lost(self) -> None:
        if self._stopping:
            return
        if self._killswitch is not None:
            self._killswitch.trigger("screen capture failed")
        if self._sink is not None:
            self._sink.release_all()
        self._emit("error", "Desktop capture was lost", {"restarting": not self._capture_restarted})
        if not self._capture_restarted and self.capturer is not None:
            self._capture_restarted = True
            self._spawn(self._restart_capturer())

    async def _restart_capturer(self) -> None:
        old = self.capturer
        if old is not None:
            await asyncio.to_thread(old.stop)
        if not self._stopping:
            self.capturer = self._new_capturer().start()

    def _emit(self, type: str, message: str, meta: dict[str, Any] | None = None) -> None:
        if self.hooks is not None and not self._stopped:
            self.hooks.emit(type, message, meta)

    def _spawn(self, coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)


def create_freefall_engine(settings: Settings, context: SessionContext) -> FreefallCoworkerEngine:
    """`EngineFactory` for `SessionManager(engine_factory=...)`."""
    return FreefallCoworkerEngine(settings, context)


# ---------------------------------------------------------------------------- image helpers


def _grab_mss_png() -> bytes:
    import mss
    from PIL import Image

    with mss.mss() as sct:
        mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
        shot = sct.grab(mon)
    img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def _jpeg_to_png(jpeg: bytes) -> bytes:
    from PIL import Image

    with Image.open(io.BytesIO(jpeg)) as img:
        out = io.BytesIO()
        img.convert("RGB").save(out, format="PNG")
        return out.getvalue()


def _blank_png(width: int, height: int) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (width, height), (36, 39, 46)).save(out, format="PNG")
    return out.getvalue()
