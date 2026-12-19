"""HTTP contract models shared by the API, the session manager and the callbacks."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator

SessionStatus = Literal[
    "joining",
    "awaiting_admit",
    "needs_login",
    "in_meeting",
    "working",
    "awaiting_approval",
    "paused",
    "left",
    "error",
]
RiskLevel = Literal["low", "medium", "high"]
ApprovalDecision = Literal["approve", "deny"]
ScreenshotSource = Literal["desktop", "page"]

TERMINAL_STATUSES: frozenset[str] = frozenset({"left", "error"})

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_MEET_HOST = "meet.google.com"
_MEET_PATH_RE = re.compile(r"^/[A-Za-z0-9._~/-]+$")


def utc_iso() -> str:
    """Current UTC time as ISO-8601 with millisecond precision and a `Z` suffix."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def validate_meet_url(value: str) -> str:
    """Accept only `https://meet.google.com/<path>`; no port, credentials or other hosts."""
    if value != value.strip() or any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in value):
        raise ValueError("meetUrl must not contain whitespace or control characters")
    parts = urlsplit(value)
    if parts.scheme != "https":
        raise ValueError("meetUrl must use https")
    # Exact netloc match rules out ports, userinfo, trailing dots and other hosts at once.
    if parts.netloc.lower() != _MEET_HOST:
        raise ValueError("meetUrl host must be exactly meet.google.com")
    if len(parts.path) < 2 or not _MEET_PATH_RE.fullmatch(parts.path):
        raise ValueError("meetUrl must contain a meeting path")
    return value


def _validate_http_url(value: str, field: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"{field} must be an absolute http(s) URL")
    return value


class PendingApproval(BaseModel):
    id: str
    action: str
    reason: str
    risk: RiskLevel
    requestedAt: str


class CreateSessionRequest(BaseModel):
    sessionId: str
    meetingId: str = Field(min_length=1, max_length=256)
    meetUrl: str = Field(max_length=2048)
    displayName: str | None = Field(default=None, max_length=200)
    title: str | None = Field(default=None, max_length=500)
    language: str | None = Field(default=None, max_length=32)
    callbackUrl: str = Field(max_length=2048)
    callbackToken: str = Field(min_length=1, max_length=4096)
    mcpServerUrl: str | None = Field(default=None, max_length=2048)
    patToken: str | None = Field(default=None, max_length=4096)

    @field_validator("sessionId")
    @classmethod
    def _check_session_id(cls, value: str) -> str:
        if not _SESSION_ID_RE.fullmatch(value):
            raise ValueError("sessionId must be 1..128 chars of [A-Za-z0-9_.:-]")
        return value

    @field_validator("meetUrl")
    @classmethod
    def _check_meet_url(cls, value: str) -> str:
        return validate_meet_url(value)

    @field_validator("callbackUrl")
    @classmethod
    def _check_callback_url(cls, value: str) -> str:
        return _validate_http_url(value, "callbackUrl")

    @field_validator("mcpServerUrl")
    @classmethod
    def _check_mcp_url(cls, value: str | None) -> str | None:
        return None if value is None else _validate_http_url(value, "mcpServerUrl")


class CreateSessionResponse(BaseModel):
    sessionId: str
    status: SessionStatus
    previewUrl: str | None = None


class SessionStatusResponse(BaseModel):
    sessionId: str
    status: SessionStatus
    screenSharing: bool
    paused: bool
    previewUrl: str | None = None
    pendingApproval: PendingApproval | None = None


class TranscriptChunk(BaseModel):
    text: str = Field(max_length=20_000)
    speaker: str | None = Field(default=None, max_length=200)
    tsMs: int | None = Field(default=None, ge=0)


class TranscriptRequest(BaseModel):
    chunks: list[TranscriptChunk] = Field(min_length=1, max_length=500)


class TranscriptResponse(BaseModel):
    accepted: int


class CommandRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)

    @field_validator("text")
    @classmethod
    def _strip(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("text must not be blank")
        return stripped


class CommandResponse(BaseModel):
    accepted: Literal[True] = True


class ScreenShareRequest(BaseModel):
    enabled: bool


class ScreenShareResponse(BaseModel):
    screenSharing: bool


class PauseResponse(BaseModel):
    paused: Literal[True] = True
    status: Literal["paused"] = "paused"


class ResumeResponse(BaseModel):
    paused: Literal[False] = False
    status: Literal["in_meeting", "working"]


class ApprovalDecisionRequest(BaseModel):
    decision: ApprovalDecision
    reason: str | None = Field(default=None, max_length=2000)


class ApprovalDecisionResponse(BaseModel):
    approvalId: str
    decision: ApprovalDecision


class StopResponse(BaseModel):
    status: Literal["left"] = "left"


class HealthResponse(BaseModel):
    ok: Literal[True] = True
    engine: Literal["freefall"] = "freefall"
    activeSessions: int


class ErrorResponse(BaseModel):
    error: str
    message: str


class CallbackEventItem(BaseModel):
    id: str
    ts: str
    type: str
    message: str
    meta: dict[str, Any] | None = None


class CallbackEventPayload(BaseModel):
    """Partial session update. Serialize with `model_dump(exclude_unset=True)`, so only keys
    passed to the constructor are sent (`pendingApproval=None` explicitly clears it)."""

    sessionId: str
    meetingId: str
    status: SessionStatus | None = None
    screenSharing: bool | None = None
    previewUrl: str | None = None
    pendingApproval: PendingApproval | None = None
    event: CallbackEventItem | None = None


class CallbackArtifactPayload(BaseModel):
    sessionId: str
    meetingId: str
    kind: str
    title: str
    filename: str
    mimeType: str
    sizeBytes: int = Field(ge=0)
    contentBase64: str
