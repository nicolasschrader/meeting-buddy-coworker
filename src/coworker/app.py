"""FastAPI surface of the worker: the HTTP contract Meeting Buddy talks to."""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import Settings, get_settings
from .meet_driver import create_meet_driver
from .models import (
    ApprovalDecisionRequest,
    ApprovalDecisionResponse,
    CommandRequest,
    CommandResponse,
    CreateSessionRequest,
    CreateSessionResponse,
    HealthResponse,
    PauseResponse,
    ResumeResponse,
    ScreenShareRequest,
    ScreenShareResponse,
    ScreenshotSource,
    SessionStatusResponse,
    StopResponse,
    TranscriptRequest,
    TranscriptResponse,
)
from .session import (
    CoworkerEngine,
    CoworkerError,
    DriverFactory,
    EngineFactory,
    SessionContext,
    SessionManager,
)


_HTTP_ERROR_CODES = {401: "unauthorized", 404: "not_found", 405: "method_not_allowed"}


def _error(status_code: int, code: str, message: str, **extra: object) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if status_code == 401 else None
    return JSONResponse({"error": code, "message": message, **extra}, status_code=status_code, headers=headers)


def _auth_error(request: Request, settings: Settings) -> JSONResponse | None:
    """The error response for a request without the worker's bearer token, else None."""
    if not settings.auth_configured:
        return _error(503, "worker_secret_not_configured", "WORKER_SECRET is not configured on this worker")
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    token = token.strip()
    expected = settings.worker_secret.strip()
    if (
        scheme.lower() != "bearer"
        or not token
        or not secrets.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))
    ):
        return _error(401, "unauthorized", "missing or invalid bearer token")
    return None


class FreefallNotInstalledError(RuntimeError):
    """The worker image lacks Freefall (`pip install '.[freefall]'`); sessions cannot start."""


def _freefall_engine(settings: Settings, ctx: SessionContext) -> CoworkerEngine:
    # Imported per session: `coworker.app` stays importable without Freefall, and a missing
    # install fails session start (503) instead of falling back to a fake engine.
    try:
        from .freefall_engine import create_freefall_engine
    except ImportError as exc:
        raise FreefallNotInstalledError(f"freefall is not installed: {exc}") from exc
    return create_freefall_engine(settings, ctx)


def default_factories(settings: Settings) -> tuple[DriverFactory, EngineFactory]:
    """Fake Meet driver only with COWORKER_FAKE_DRIVER=1; the Freefall engine always (fake:demo included)."""
    if settings.fake_driver:
        from .fakes import FakeMeetDriver

        return (lambda _s, _c: FakeMeetDriver()), _freefall_engine
    return create_meet_driver, _freefall_engine


def _manager(request: Request) -> SessionManager:
    return request.app.state.manager


def create_app(settings: Settings | None = None, manager: SessionManager | None = None) -> FastAPI:
    settings = settings or get_settings()
    if manager is None:
        driver_factory, engine_factory = default_factories(settings)
        manager = SessionManager(settings, driver_factory=driver_factory, engine_factory=engine_factory)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield
        await manager.shutdown()

    # No unauthenticated OpenAPI/docs endpoints on a worker that controls a browser.
    app = FastAPI(
        title="meeting-buddy-coworker", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.settings = settings
    app.state.manager = manager

    @app.middleware("http")
    async def _require_worker_secret(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        # Before routing and body parsing: an unauthenticated caller gets 401, never 422, and the
        # worker never reads its body.
        if not (request.method == "GET" and request.url.path == "/healthz"):
            error = _auth_error(request, settings)
            if error is not None:
                return error
        return await call_next(request)

    @app.exception_handler(CoworkerError)
    async def _coworker_error(_request: Request, exc: CoworkerError) -> JSONResponse:
        return _error(exc.status_code, exc.code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        # Never echo `input`: request bodies carry callback and PAT tokens.
        details = [{"loc": list(e.get("loc", ())), "msg": e.get("msg", ""), "type": e.get("type", "")} for e in exc.errors()]
        return _error(422, "invalid_request", "request validation failed", details=details)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _error(exc.status_code, _HTTP_ERROR_CODES.get(exc.status_code, "http_error"), str(exc.detail))

    @app.get("/healthz", response_model=HealthResponse)
    async def healthz(request: Request) -> HealthResponse:
        return HealthResponse(activeSessions=_manager(request).active_count)

    router = APIRouter()

    @router.post("/sessions", status_code=202, response_model=CreateSessionResponse)
    async def create_session(body: CreateSessionRequest, request: Request) -> CreateSessionResponse:
        return await _manager(request).start_session(body)

    @router.get("/sessions/{session_id}", response_model=SessionStatusResponse)
    async def get_session(session_id: str, request: Request) -> SessionStatusResponse:
        return _manager(request).get_session(session_id)

    @router.get("/sessions/{session_id}/screenshot", response_class=Response)
    async def screenshot(
        session_id: str, request: Request, source: ScreenshotSource = Query("desktop")
    ) -> Response:
        png = await _manager(request).screenshot(session_id, source)
        return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store"})

    @router.post("/sessions/{session_id}/transcript", status_code=202, response_model=TranscriptResponse)
    async def transcript(session_id: str, body: TranscriptRequest, request: Request) -> TranscriptResponse:
        accepted = await _manager(request).ingest_transcript(session_id, body.chunks)
        return TranscriptResponse(accepted=accepted)

    @router.post("/sessions/{session_id}/command", status_code=202, response_model=CommandResponse)
    async def command(session_id: str, body: CommandRequest, request: Request) -> CommandResponse:
        await _manager(request).enqueue_command(session_id, body.text)
        return CommandResponse()

    @router.post("/sessions/{session_id}/screen-share", response_model=ScreenShareResponse)
    async def screen_share(session_id: str, body: ScreenShareRequest, request: Request) -> ScreenShareResponse:
        return await _manager(request).set_screen_share(session_id, body.enabled)

    @router.post("/sessions/{session_id}/pause", response_model=PauseResponse)
    async def pause(session_id: str, request: Request) -> PauseResponse:
        return await _manager(request).pause(session_id)

    @router.post("/sessions/{session_id}/resume", response_model=ResumeResponse)
    async def resume(session_id: str, request: Request) -> ResumeResponse:
        return await _manager(request).resume(session_id)

    @router.post("/sessions/{session_id}/approvals/{approval_id}", response_model=ApprovalDecisionResponse)
    async def decide_approval(
        session_id: str, approval_id: str, body: ApprovalDecisionRequest, request: Request
    ) -> ApprovalDecisionResponse:
        return _manager(request).resolve_approval(session_id, approval_id, body.decision, body.reason)

    @router.post("/sessions/{session_id}/stop", response_model=StopResponse)
    async def stop(session_id: str, request: Request) -> StopResponse:
        return await _manager(request).stop_session(session_id)

    app.include_router(router)
    return app
