"""Session lifecycle: one live meeting at a time, driven by a MeetDriver and a CoworkerEngine.

Stage 2 (Google Meet driver) and Stage 3 (Freefall engine) plug in through the `MeetDriver`
and `CoworkerEngine` protocols and the factory arguments of `SessionManager`; this module
imports neither.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol
from uuid import uuid4

import httpx

from .approvals import SafetyGateBridge
from .callbacks import CallbackClient
from .config import SECRET_ENV_VARS, Settings
from .models import (
    ApprovalDecision,
    ApprovalDecisionResponse,
    CallbackArtifactPayload,
    CallbackEventItem,
    CallbackEventPayload,
    CreateSessionRequest,
    CreateSessionResponse,
    PauseResponse,
    PendingApproval,
    ResumeResponse,
    RiskLevel,
    ScreenShareResponse,
    ScreenshotSource,
    SessionStatus,
    SessionStatusResponse,
    StopResponse,
    TranscriptChunk,
    utc_iso,
)

log = logging.getLogger(__name__)

_STEP_TIMEOUT_S = 15.0
_FLUSH_TIMEOUT_S = 30.0

_REDACTED = "[redacted]"
_MIN_SECRET_VALUE_LEN = 12  # shorter literals (a word-like VNC password) would blank ordinary text
_SECRET_PATTERNS = (
    # 16+ token chars: "a basic spreadsheet" in task text stays readable.
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{16,}"), r"\1 " + _REDACTED),
    (re.compile(r"(?i)(://)[^/\s:@]+:[^/\s@]+@"), r"\1" + _REDACTED + "@"),  # URL userinfo
    (
        re.compile(r"(?i)([?&#](?:[a-z_]*token|[a-z_]*key|key|secret|password|passwd|sig|signature|auth)=)[^&#\s]+"),
        r"\1" + _REDACTED,
    ),
    (re.compile(r"\b(sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{30,}|gsk_[A-Za-z0-9]{20,})"), _REDACTED),
)


def redact(text: str, *extra_secrets: str | None) -> str:
    """Mask bearer tokens, URL credentials, secret query params and known secret values."""
    for name in SECRET_ENV_VARS:
        value = os.environ.get(name, "")
        if len(value) >= _MIN_SECRET_VALUE_LEN:
            text = text.replace(value, _REDACTED)
    for value in extra_secrets:
        if value and len(value) >= _MIN_SECRET_VALUE_LEN:
            text = text.replace(value, _REDACTED)
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def safe_error(exc: BaseException | str, limit: int = 300) -> str:
    """An exception message fit for a callback event: redacted, then capped."""
    text = str(exc) or (type(exc).__name__ if isinstance(exc, BaseException) else "")
    return redact(text)[:limit]


# --------------------------------------------------------------------------- errors


class CoworkerError(Exception):
    """Domain error rendered by the API as `{"error": code, "message": message}`."""

    status_code = 500
    code = "internal_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code


class WorkerBusyError(CoworkerError):
    status_code, code = 429, "worker_busy"


class SessionExistsError(CoworkerError):
    status_code, code = 409, "session_exists"


class SessionNotFoundError(CoworkerError):
    status_code, code = 404, "session_not_found"


class InvalidStateError(CoworkerError):
    status_code, code = 409, "invalid_state"


class ApprovalNotFoundError(CoworkerError):
    status_code, code = 404, "approval_not_found"


class UpstreamError(CoworkerError):
    """The driver or engine failed (or did not do what was asked)."""

    status_code, code = 502, "upstream_error"


class DriverUnavailableError(CoworkerError):
    status_code, code = 503, "driver_unavailable"


# ------------------------------------------------------------------------ protocols

# "needs_login" may also arrive after join (a gate mid-meeting); "in_meeting" reports it cleared.
DriverState = Literal["joining", "awaiting_admit", "needs_login", "in_meeting", "left", "error"]
DriverStateCallback = Callable[[DriverState, str], Awaitable[None]]


@dataclass(frozen=True)
class SessionContext:
    session_id: str
    meeting_id: str
    meet_url: str
    display_name: str | None
    title: str | None
    language: str | None
    mcp_server_url: str | None
    pat_token: str | None = field(default=None, repr=False)


class MeetDriver(Protocol):
    """Browser side of a session (Stage 2). `leave`/`close` must be safe to call at any time."""

    async def join(self, meet_url: str, display_name: str | None, on_state: DriverStateCallback) -> None:
        """Return once admitted to the meeting; raise on failure.

        Report intermediate states via `on_state` ("awaiting_admit", "needs_login", ...), and
        later "left" (removed / meeting ended) or "error" while in the meeting.
        """
        ...

    async def set_screen_share(self, enabled: bool) -> bool:
        """Start or stop presenting; return the actual screen-share state afterwards."""
        ...

    async def screenshot(self, source: ScreenshotSource) -> bytes:
        """PNG of the whole X display ("desktop") or the Meet tab ("page")."""
        ...

    async def leave(self) -> None: ...

    async def close(self) -> None: ...


class EngineHooks(Protocol):
    """What the engine may call back into the session."""

    def emit(self, type: str, message: str, meta: dict[str, Any] | None = None) -> None: ...

    async def request_approval(self, action: str, reason: str, risk: RiskLevel) -> bool: ...

    def set_task_active(self, active: bool) -> None: ...

    async def upload_artifact(
        self, *, kind: str, title: str, filename: str, mime_type: str, content: bytes
    ) -> bool: ...


class CoworkerEngine(Protocol):
    """Agent side of a session (Stage 3, Freefall). `stop` must be safe to call at any time."""

    async def start(self, context: SessionContext, hooks: EngineHooks) -> None:
        """Start background work and return promptly."""
        ...

    async def ingest_transcript(self, chunks: list[TranscriptChunk]) -> None: ...

    async def submit_command(self, text: str) -> None: ...

    async def pause(self) -> None: ...

    async def resume(self) -> None: ...

    async def stop(self) -> None: ...


DriverFactory = Callable[[Settings, SessionContext], MeetDriver]
EngineFactory = Callable[[Settings, SessionContext], CoworkerEngine]

# --------------------------------------------------------------------------- session

Phase = Literal["joining", "awaiting_admit", "needs_login", "meeting"]


@dataclass(eq=False)
class _Session:
    ctx: SessionContext
    callbacks: CallbackClient
    driver: MeetDriver
    engine: CoworkerEngine
    preview_url: str | None
    approvals: SafetyGateBridge = field(default_factory=SafetyGateBridge)
    phase: Phase = "joining"
    terminal_status: Literal["left", "error"] | None = None
    closing: bool = False
    paused: bool = False
    admitted: bool = False  # driver.join returned
    engine_started: bool = False
    gate_paused: bool = False  # the engine was paused by a login/CAPTCHA gate, not by a user
    task_active: bool = False
    screen_sharing: bool = False
    run_task: asyncio.Task[None] | None = None
    watchdog_task: asyncio.Task[None] | None = None
    deliveries: set[asyncio.Task[Any]] = field(default_factory=set)
    teardown_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def status(self) -> SessionStatus:
        if self.terminal_status is not None:
            return self.terminal_status
        if self.phase != "meeting":
            return self.phase
        if self.paused:
            return "paused"
        if self.approvals.pending is not None:
            return "awaiting_approval"
        return "working" if self.task_active else "in_meeting"

    @property
    def active(self) -> bool:
        return self.terminal_status is None

    @property
    def in_meeting(self) -> bool:
        return self.phase == "meeting" and not self.closing and self.terminal_status is None


class _SessionHooks:
    def __init__(self, manager: SessionManager, session: _Session) -> None:
        self._manager = manager
        self._session = session

    def emit(self, type: str, message: str, meta: dict[str, Any] | None = None) -> None:
        if self._session.active:
            self._manager._emit(self._session, type, message, meta)

    async def request_approval(self, action: str, reason: str, risk: RiskLevel) -> bool:
        if self._session.closing or not self._session.active or self._session.phase == "needs_login":
            return False
        return await self._session.approvals.request_approval(
            action, reason, risk, timeout_s=float(self._manager.settings.approval_timeout_s)
        )

    def set_task_active(self, active: bool) -> None:
        session = self._session
        if session.task_active == active:
            return
        session.task_active = active
        if active:
            self._manager._refresh(session, "task_started", "Started working on a task")
        else:
            self._manager._refresh(session, "task_finished", "Finished the current task")

    async def upload_artifact(
        self, *, kind: str, title: str, filename: str, mime_type: str, content: bytes
    ) -> bool:
        session = self._session
        if not session.active:
            return False
        payload = CallbackArtifactPayload(
            sessionId=session.ctx.session_id,
            meetingId=session.ctx.meeting_id,
            kind=kind,
            title=title,
            filename=filename,
            mimeType=mime_type,
            sizeBytes=len(content),
            contentBase64=base64.b64encode(content).decode("ascii"),
        )
        return await session.callbacks.send_artifact(payload)


# --------------------------------------------------------------------------- manager


class SessionManager:
    """Owns all sessions; at most one is active (status not in {"left", "error"})."""

    def __init__(
        self,
        settings: Settings,
        *,
        driver_factory: DriverFactory | None = None,
        engine_factory: EngineFactory | None = None,
        http_client: httpx.AsyncClient | None = None,
        max_retained: int = 20,
    ) -> None:
        if settings.fake_driver and (driver_factory is None or engine_factory is None):
            from .fakes import FakeEngine, FakeMeetDriver

            driver_factory = driver_factory or (lambda _s, _c: FakeMeetDriver())
            engine_factory = engine_factory or (lambda _s, _c: FakeEngine())
        self.settings = settings
        self._driver_factory = driver_factory
        self._engine_factory = engine_factory
        self._http_client = http_client
        self._max_retained = max_retained
        self._sessions: dict[str, _Session] = {}
        self._background: set[asyncio.Task[Any]] = set()

    # ----------------------------------------------------------------- queries

    @property
    def active_count(self) -> int:
        return sum(1 for s in self._sessions.values() if s.active)

    def get_session(self, session_id: str) -> SessionStatusResponse:
        session = self._get(session_id)
        return SessionStatusResponse(
            sessionId=session.ctx.session_id,
            status=session.status,
            screenSharing=session.screen_sharing,
            paused=session.paused,
            previewUrl=session.preview_url,
            pendingApproval=session.approvals.pending,
        )

    # --------------------------------------------------------------- lifecycle

    async def start_session(self, req: CreateSessionRequest) -> CreateSessionResponse:
        # No await until the session is registered: check-and-insert stays atomic.
        if req.sessionId in self._sessions:
            raise SessionExistsError(f"session {req.sessionId} already exists")
        if self.active_count:
            raise WorkerBusyError("this worker already runs an active session")
        if self._driver_factory is None or self._engine_factory is None:
            raise DriverUnavailableError("no meet driver / engine configured on this worker")

        ctx = SessionContext(
            session_id=req.sessionId,
            meeting_id=req.meetingId,
            meet_url=req.meetUrl,
            display_name=req.displayName,
            title=req.title,
            language=req.language,
            mcp_server_url=req.mcpServerUrl,
            pat_token=req.patToken,
        )
        try:
            driver = self._driver_factory(self.settings, ctx)
            engine = self._engine_factory(self.settings, ctx)
        except Exception as exc:
            log.exception("could not construct driver/engine for session %s", req.sessionId)
            raise DriverUnavailableError(f"driver/engine construction failed: {type(exc).__name__}") from exc

        session = _Session(
            ctx=ctx,
            callbacks=CallbackClient(req.callbackUrl, req.callbackToken, client=self._http_client),
            driver=driver,
            engine=engine,
            preview_url=self.settings.novnc_public_url,
        )
        session.approvals = SafetyGateBridge(
            on_requested=lambda pending: self._on_approval_requested(session, pending),
            on_resolved=lambda pending, ok, why: self._on_approval_resolved(session, pending, ok, why),
        )
        self._sessions[req.sessionId] = session
        self._prune()

        preview = {"previewUrl": session.preview_url} if session.preview_url else {}
        self._refresh(session, "session_joining", "Joining Google Meet", **preview)
        session.run_task = asyncio.create_task(self._run(session), name=f"session-run:{req.sessionId}")
        return CreateSessionResponse(sessionId=req.sessionId, status=session.status, previewUrl=session.preview_url)

    async def stop_session(self, session_id: str) -> StopResponse:
        session = self._get(session_id)
        # Idempotent: a session that already ended ("left" or "error") is torn down already.
        await self._terminate(session, "left", "session_left", "Left the meeting")
        return StopResponse()

    async def shutdown(self) -> None:
        for session in list(self._sessions.values()):
            if session.active:
                await self._terminate(session, "left", "session_left", "Worker shutting down")
        if self._background:
            await asyncio.wait(set(self._background), timeout=_FLUSH_TIMEOUT_S)

    # ---------------------------------------------------------------- controls

    async def screenshot(self, session_id: str, source: ScreenshotSource = "desktop") -> bytes:
        session = self._get(session_id)
        if not session.active or session.closing:
            raise InvalidStateError("session has ended")
        try:
            png = await asyncio.wait_for(session.driver.screenshot(source), timeout=_STEP_TIMEOUT_S)
        except Exception as exc:
            log.warning("screenshot(%s) failed for %s: %r", source, session_id, exc)
            raise UpstreamError(f"{source} screenshot failed", code="screenshot_failed") from exc
        if not png:
            raise UpstreamError(f"{source} screenshot was empty", code="screenshot_failed")
        return png

    async def ingest_transcript(self, session_id: str, chunks: list[TranscriptChunk]) -> int:
        session = self._require_meeting(session_id)
        try:
            await session.engine.ingest_transcript(chunks)
        except Exception as exc:
            log.exception("engine rejected transcript for %s", session_id)
            raise UpstreamError("engine failed to ingest transcript", code="engine_error") from exc
        return len(chunks)

    async def enqueue_command(self, session_id: str, text: str) -> None:
        session = self._require_meeting(session_id)
        try:
            await session.engine.submit_command(text)
        except Exception as exc:
            log.exception("engine rejected command for %s", session_id)
            raise UpstreamError("engine failed to accept command", code="engine_error") from exc
        self._emit(session, "command_received", "Command received", {"length": len(text)})

    async def set_screen_share(self, session_id: str, enabled: bool) -> ScreenShareResponse:
        session = self._require_meeting(session_id)
        try:
            actual = await asyncio.wait_for(session.driver.set_screen_share(enabled), timeout=60.0)
        except Exception as exc:
            log.warning("screen share toggle failed for %s: %r", session_id, exc)
            raise UpstreamError("screen share toggle failed", code="screen_share_failed") from exc
        changed = actual != session.screen_sharing
        session.screen_sharing = bool(actual)
        if changed:
            message = "Started screen sharing" if actual else "Stopped screen sharing"
            self._refresh(session, "screen_share_changed", message, screenSharing=session.screen_sharing)
        if actual != enabled:
            raise UpstreamError(
                f"screen share is {'on' if actual else 'off'} after requesting {'on' if enabled else 'off'}",
                code="screen_share_failed",
            )
        return ScreenShareResponse(screenSharing=session.screen_sharing)

    async def pause(self, session_id: str) -> PauseResponse:
        session = self._require_meeting(session_id)
        if not session.paused:
            try:
                await session.engine.pause()
            except Exception as exc:
                log.exception("engine pause failed for %s", session_id)
                raise UpstreamError("engine failed to pause", code="engine_error") from exc
            session.paused = True
            self._refresh(session, "paused", "Co-worker paused")
        return PauseResponse()

    async def resume(self, session_id: str) -> ResumeResponse:
        session = self._require_meeting(session_id)
        if session.paused:
            try:
                await session.engine.resume()
            except Exception as exc:
                log.exception("engine resume failed for %s", session_id)
                raise UpstreamError("engine failed to resume", code="engine_error") from exc
            session.paused = False
            self._refresh(session, "resumed", "Co-worker resumed")
        # A pending approval implies a running task; the response only knows these two states.
        busy = session.task_active or session.approvals.pending is not None
        return ResumeResponse(status="working" if busy else "in_meeting")

    def resolve_approval(
        self, session_id: str, approval_id: str, decision: ApprovalDecision, reason: str | None = None
    ) -> ApprovalDecisionResponse:
        session = self._get(session_id)
        try:
            session.approvals.resolve(approval_id, decision, reason)
        except KeyError as exc:
            raise ApprovalNotFoundError(f"approval {approval_id} is not pending") from exc
        return ApprovalDecisionResponse(approvalId=approval_id, decision=decision)

    # --------------------------------------------------------------- internals

    def _get(self, session_id: str) -> _Session:
        session = self._sessions.get(session_id)
        if session is None:
            raise SessionNotFoundError(f"session {session_id} not found")
        return session

    def _require_meeting(self, session_id: str) -> _Session:
        session = self._get(session_id)
        if not session.in_meeting:
            raise InvalidStateError(f"session is {session.status}, not in the meeting")
        return session

    def _prune(self) -> None:
        ended = [sid for sid, s in self._sessions.items() if not s.active]
        for sid in ended[: max(0, len(self._sessions) - self._max_retained)]:
            del self._sessions[sid]

    async def _run(self, session: _Session) -> None:
        ctx = session.ctx
        try:
            await session.driver.join(
                ctx.meet_url, ctx.display_name, lambda state, msg: self._on_driver_state(session, state, msg)
            )
            if session.closing or not session.active:
                return
            session.admitted = True
            await session.engine.start(ctx, _SessionHooks(self, session))
            session.engine_started = True
            if session.closing or not session.active:
                return
            if session.phase == "needs_login":  # a gate appeared while the engine started
                await self._hold_for_gate(session)
                return
            session.phase = "meeting"
            self._refresh(session, "joined", "Joined the meeting")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("session %s failed while joining", ctx.session_id)
            await self._terminate(
                session, "error", "join_failed", f"Could not join the meeting: {type(exc).__name__}"
            )

    async def _on_driver_state(self, session: _Session, state: DriverState, message: str) -> None:
        if session.closing or not session.active:
            return
        if state in ("left", "error"):
            # Separate task: the driver must not wait on its own teardown.
            final: Literal["left", "error"] = "left" if state == "left" else "error"
            event = "meeting_left" if state == "left" else "driver_error"
            self._spawn(self._terminate(session, final, event, message or f"Driver reported {state}"))
            return
        if state == "needs_login":
            if session.phase != "needs_login":
                session.phase = "needs_login"
                self._refresh(session, state, message or "Google sign-in or verification required")
            await self._hold_for_gate(session)
            return
        if state == "in_meeting":
            if session.admitted and session.phase == "needs_login":
                await self._leave_gate(session, message)
            return
        if session.admitted:
            log.warning("ignoring driver state %r after join for %s", state, session.ctx.session_id)
            return
        session.phase = state
        self._refresh(session, state, message or state.replace("_", " "))

    async def _hold_for_gate(self, session: _Session) -> None:
        """A login/CAPTCHA gate is showing: the engine must not act, nothing may be approved."""
        session.approvals.cancel_all("needs_login")
        if not session.engine_started or session.paused or session.gate_paused:
            return
        session.gate_paused = True  # before the await: a gate that clears meanwhile still resumes
        try:
            await session.engine.pause()
        except Exception:
            log.exception("engine pause failed behind a login gate for %s", session.ctx.session_id)
            # Fail closed: an engine that cannot be paused must not keep driving the desktop.
            self._spawn(self._terminate(session, "error", "engine_error", "Could not pause the co-worker"))

    async def _leave_gate(self, session: _Session, message: str) -> None:
        if not session.engine_started:
            session.phase = "joining"  # _run finishes the join once the engine is up
            self._refresh(session, "joining", message or "Sign-in completed")
            return
        session.phase = "meeting"
        if session.gate_paused:
            session.gate_paused = False
            try:
                await session.engine.resume()
            except Exception:
                log.exception("engine resume after a login gate failed for %s", session.ctx.session_id)
                session.paused = True  # visible as "paused"; a user can retry /resume
        self._refresh(session, "joined", message or "Back in the meeting")

    def _on_approval_requested(self, session: _Session, pending: PendingApproval) -> None:
        self._refresh(
            session,
            "approval_requested",
            f"Approval needed: {pending.action}",
            {"approvalId": pending.id, "risk": pending.risk},
            pendingApproval=pending,
        )

    def _on_approval_resolved(
        self, session: _Session, pending: PendingApproval, approved: bool, reason: str | None
    ) -> None:
        decision = "approve" if approved else "deny"
        self._refresh(
            session,
            "approval_resolved",
            f"Approval {'granted' if approved else 'denied'}: {pending.action}",
            {"approvalId": pending.id, "decision": decision, "reason": reason},
            pendingApproval=None,
        )

    def _refresh(
        self,
        session: _Session,
        event_type: str,
        message: str,
        meta: dict[str, Any] | None = None,
        **fields: Any,
    ) -> None:
        """Publish the current derived status plus an event; (dis)arm the login watchdog."""
        if session.closing or not session.active:
            return
        self._arm_watchdog(session)
        self._emit(session, event_type, message, meta, status=session.status, **fields)

    def _emit(
        self,
        session: _Session,
        event_type: str,
        message: str,
        meta: dict[str, Any] | None = None,
        **fields: Any,
    ) -> None:
        # Last line of defence: nothing secret leaves the worker in an event, whoever wrote it.
        secrets = (session.ctx.pat_token, session.callbacks.token)
        message = redact(message, *secrets)
        if meta is not None:
            meta = {k: redact(v, *secrets) if isinstance(v, str) else v for k, v in meta.items()}
        payload = CallbackEventPayload(
            sessionId=session.ctx.session_id,
            meetingId=session.ctx.meeting_id,
            # Only set keys are serialized (exclude_unset): omit meta rather than send null.
            event=CallbackEventItem(
                id=f"evt_{uuid4().hex[:16]}",
                ts=utc_iso(),
                type=event_type,
                message=message,
                **({"meta": meta} if meta is not None else {}),
            ),
            **fields,
        )
        # Tasks start in creation order and the client lock is FIFO, so delivery order holds.
        task = asyncio.create_task(session.callbacks.send_event(payload))
        session.deliveries.add(task)
        task.add_done_callback(session.deliveries.discard)

    def _arm_watchdog(self, session: _Session) -> None:
        if session.status == "needs_login":
            if session.watchdog_task is None:
                session.watchdog_task = asyncio.create_task(self._needs_login_watchdog(session))
        elif session.watchdog_task is not None:
            if session.watchdog_task is not asyncio.current_task():
                session.watchdog_task.cancel()
            session.watchdog_task = None

    async def _needs_login_watchdog(self, session: _Session) -> None:
        timeout = self.settings.needs_login_timeout_s
        await asyncio.sleep(timeout)
        if session.active and session.status == "needs_login":
            await self._terminate(
                session,
                "error",
                "needs_login_timeout",
                f"Google login was not completed within {timeout // 60} minutes",
                {"timeoutSeconds": timeout},
            )

    async def _terminate(
        self,
        session: _Session,
        final: Literal["left", "error"],
        event_type: str,
        message: str,
        meta: dict[str, Any] | None = None,
    ) -> None:
        """Tear down engine and browser once, then publish the final status."""
        async with session.teardown_lock:
            if not session.active:
                return
            session.closing = True
            current = asyncio.current_task()
            for task in (session.watchdog_task, session.run_task):
                if task is not None and task is not current and not task.done():
                    task.cancel()
                    await asyncio.wait({task})  # unlike `await task`, keeps our own cancellation
            session.watchdog_task = None
            session.approvals.cancel_all("session_stopped" if final == "left" else "session_error")

            await self._step(session, "engine.stop", session.engine.stop())
            await self._step(session, "driver.leave", session.driver.leave())
            await self._step(session, "driver.close", session.driver.close())

            session.terminal_status = final
            session.screen_sharing = False
            session.task_active = False
            self._emit(
                session, event_type, message, meta, status=final, screenSharing=False, pendingApproval=None
            )
            self._spawn(self._close_callbacks(session))

    async def _step(self, session: _Session, name: str, aw: Awaitable[Any]) -> None:
        try:
            await asyncio.wait_for(aw, timeout=_STEP_TIMEOUT_S)
        except Exception:
            log.exception("%s failed during teardown of %s", name, session.ctx.session_id)

    async def _close_callbacks(self, session: _Session) -> None:
        if session.deliveries:
            await asyncio.wait(set(session.deliveries), timeout=_FLUSH_TIMEOUT_S)
        await session.callbacks.aclose()

    def _spawn(self, coro: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
