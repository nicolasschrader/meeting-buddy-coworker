"""Meeting deliverables: `meeting_*` helpers and MCP tools that publish to the Meeting Buddy backend.

Every artifact and note goes to the session's callback URL (`/artifacts`, `/events`). If the
session names an `mcpServerUrl`, it is also forwarded there (best-effort, never fatal).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
import json
import logging
import re
import textwrap
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any, Protocol
from uuid import uuid4

from pydantic import BaseModel, Field

from .models import CallbackArtifactPayload, CallbackEventItem, CallbackEventPayload, utc_iso

log = logging.getLogger(__name__)

MAX_ARTIFACT_BYTES = 10 * 1024 * 1024
_REMOTE_TIMEOUT_S = 15.0
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,119}$")
MIME_TYPES: dict[str, str] = {
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".json": "application/json",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pdf": "application/pdf",
    ".png": "image/png",
}


class ArtifactError(ValueError):
    """An artifact was rejected before delivery (bad filename, too large, bad base64)."""


class CallbackSink(Protocol):
    """What `CallbackClient` offers; the engine passes an adapter over its session hooks."""

    async def send_artifact(self, payload: CallbackArtifactPayload) -> bool: ...

    async def send_event(self, payload: CallbackEventPayload) -> bool: ...


class EmitAndUpload(Protocol):
    def emit(self, type: str, message: str, meta: dict[str, Any] | None = None) -> None: ...

    async def upload_artifact(
        self, *, kind: str, title: str, filename: str, mime_type: str, content: bytes
    ) -> bool: ...


class HooksCallbackSink:
    """`CallbackSink` over the engine's `EngineHooks`: the session builds the payloads and
    keeps delivery ordered through its own `CallbackClient`."""

    def __init__(self, hooks: EmitAndUpload) -> None:
        self._hooks = hooks

    async def send_artifact(self, payload: CallbackArtifactPayload) -> bool:
        return await self._hooks.upload_artifact(
            kind=payload.kind,
            title=payload.title,
            filename=payload.filename,
            mime_type=payload.mimeType,
            content=base64.b64decode(payload.contentBase64),
        )

    async def send_event(self, payload: CallbackEventPayload) -> bool:
        if payload.event is not None:
            self._hooks.emit(payload.event.type, payload.event.message, payload.event.meta)
        return True


# ----------------------------------------------------------------------------- validation


def validate_filename(filename: str) -> str:
    """Accept a plain file name with a known extension; never a path."""
    name = (filename or "").strip()
    if not name or "/" in name or "\\" in name or ".." in name or name.startswith("."):
        raise ArtifactError(f"invalid filename {filename!r}: no paths, '..' or leading dots")
    if not _FILENAME_RE.fullmatch(name):
        raise ArtifactError(f"invalid filename {filename!r}: use 1..120 chars of [A-Za-z0-9._ -]")
    if extension(name) not in MIME_TYPES:
        raise ArtifactError(f"unsupported file type {extension(name) or '(none)'}; allowed: {', '.join(MIME_TYPES)}")
    return name


def extension(filename: str) -> str:
    dot = filename.rfind(".")
    return filename[dot:].lower() if dot > 0 else ""


def slugify(title: str, ext: str, fallback: str = "artifact") -> str:
    """A safe file name from a title: `Q3 Plan: Größen` + `.md` -> `Q3-Plan-Groessen.md`."""
    text = (title or "").translate(str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss"}))
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-._")[:80] or fallback
    return validate_filename(f"{stem}{ext}")


def mime_for(filename: str) -> str:
    return MIME_TYPES[extension(filename)]


def encode_content(content: bytes) -> tuple[int, str]:
    """(sizeBytes, padded standard base64); enforces the decoded size limit."""
    if len(content) > MAX_ARTIFACT_BYTES:
        raise ArtifactError(f"artifact is {len(content)} bytes; the limit is {MAX_ARTIFACT_BYTES}")
    return len(content), base64.b64encode(content).decode("ascii")


def decode_base64(data: str) -> bytes:
    """Decode standard or URL-safe base64, padding it if needed; enforces the size limit."""
    raw = re.sub(r"\s+", "", data or "")
    if len(raw) > (MAX_ARTIFACT_BYTES * 4) // 3 + 8:
        raise ArtifactError(f"artifact exceeds {MAX_ARTIFACT_BYTES} bytes")
    raw = raw.replace("-", "+").replace("_", "/")
    raw += "=" * (-len(raw) % 4)
    try:
        content = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ArtifactError("contentBase64 is not valid base64") from exc
    if len(content) > MAX_ARTIFACT_BYTES:
        raise ArtifactError(f"artifact is {len(content)} bytes; the limit is {MAX_ARTIFACT_BYTES}")
    return content


# ----------------------------------------------------------------------------- renderers


class SheetSpec(BaseModel):
    name: str = Field(default="Sheet1", max_length=31)
    columns: list[str] = Field(default_factory=list, max_length=200)
    rows: list[list[Any]] = Field(default_factory=list, max_length=50_000)


def render_xlsx(title: str, sheets: list[SheetSpec]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    wb.remove(wb.active)
    used: set[str] = set()
    for index, spec in enumerate(sheets or [SheetSpec()], 1):
        name = re.sub(r"[\[\]:*?/\\]", "-", spec.name or f"Sheet{index}")[:31] or f"Sheet{index}"
        while name in used:
            name = f"{name[:28]}-{index}"
        used.add(name)
        ws = wb.create_sheet(name)
        if spec.columns:
            ws.append([_cell(str(c)) for c in spec.columns])
            for cell in ws[1]:
                cell.font = Font(bold=True)
            ws.freeze_panes = "A2"
        for row in spec.rows:
            ws.append([_cell(v) for v in row])
        for col in ws.columns:
            width = max((len(str(c.value)) for c in col if c.value is not None), default=8)
            ws.column_dimensions[col[0].column_letter].width = min(60, max(8, width + 2))
    wb.properties.title = title[:255]
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _cell(value: Any) -> Any:
    if value is None or isinstance(value, (int, float, bool)):
        return value
    text = str(value)
    # openpyxl stores "=..." as a formula, and spreadsheet apps evaluate +, -, @, tab and CR
    # prefixes too (CSV/formula injection); meeting text never becomes one.
    return "'" + text if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


def render_pdf(title: str, text: str) -> bytes:
    """A plain text PDF (Helvetica, WinAnsi; A4) without external tools."""
    lines: list[str] = [title, ""] if title else []
    for para in text.splitlines() or [""]:
        lines.extend(textwrap.wrap(para, 95, replace_whitespace=False) or [""])
    per_page = 58
    pages = [lines[i : i + per_page] for i in range(0, max(len(lines), 1), per_page)] or [[]]

    def esc(s: str) -> str:
        raw = s.encode("cp1252", "replace").decode("latin-1")
        return raw.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    objects: list[bytes] = [b"", b""]  # 1 catalog, 2 pages: filled below
    font_id = 3
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    page_ids: list[int] = []
    for page in pages:
        body = ["BT /F1 10 Tf 13 TL 50 792 Td"]
        body += [f"({esc(line)}) Tj T*" for line in page]
        body.append("ET")
        stream = "\n".join(body).encode("latin-1")
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        content_id = len(objects)
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 %d 0 R >> >> "
            b"/Contents %d 0 R >>" % (font_id, content_id)
        )
        page_ids.append(len(objects))
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    kids = " ".join(f"{i} 0 R" for i in page_ids).encode()
    objects[1] = b"<< /Type /Pages /Kids [" + kids + b"] /Count %d >>" % len(page_ids)
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % number + obj + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref))
    return out.getvalue()


# ----------------------------------------------------------------------------- bridge

ScreenshotFn = Callable[[], Awaitable[bytes]]


class MeetingBuddyMCP:
    """Publishes meeting deliverables for one session through a `CallbackSink`."""

    def __init__(
        self,
        callbacks: CallbackSink,
        *,
        session_id: str,
        meeting_id: str,
        mcp_server_url: str | None = None,
        pat_token: str | None = None,
        screenshot: ScreenshotFn | None = None,
    ) -> None:
        self.callbacks = callbacks
        self.session_id = session_id
        self.meeting_id = meeting_id
        self.mcp_server_url = mcp_server_url
        self._pat_token = pat_token
        self._screenshot = screenshot
        self.published: list[dict[str, Any]] = []

    @classmethod
    def for_context(cls, callbacks: CallbackSink, context: Any, *, screenshot: ScreenshotFn | None = None) -> MeetingBuddyMCP:
        """From a `session.SessionContext` (duck-typed to avoid an import cycle)."""
        return cls(
            callbacks,
            session_id=context.session_id,
            meeting_id=context.meeting_id,
            mcp_server_url=context.mcp_server_url,
            pat_token=context.pat_token,
            screenshot=screenshot,
        )

    # ------------------------------------------------------------------ helpers

    async def publish_artifact(
        self, *, filename: str, title: str, content: bytes, kind: str = "file", mime_type: str | None = None
    ) -> dict[str, Any]:
        name = validate_filename(filename)
        title = (title or name).strip()[:300] or name
        kind = (kind or "file").strip()[:40] or "file"
        mime = mime_type or mime_for(name)
        size, b64 = encode_content(content)
        payload = CallbackArtifactPayload(
            sessionId=self.session_id,
            meetingId=self.meeting_id,
            kind=kind,
            title=title,
            filename=name,
            mimeType=mime,
            sizeBytes=size,
            contentBase64=b64,
        )
        delivered = await self.callbacks.send_artifact(payload)
        meta = {"filename": name, "title": title, "kind": kind, "mimeType": mime, "sizeBytes": size, "delivered": delivered}
        if delivered:
            await self._event("artifact_published", f"Published {name}", meta)
        else:
            await self._event("artifact_failed", f"Could not deliver {name}", meta)
        if self.mcp_server_url:
            await self._forward(
                "meeting_publish_artifact",
                {**meta, "sessionId": self.session_id, "meetingId": self.meeting_id, "contentBase64": b64},
            )
        self.published.append(meta)
        return meta

    async def post_note(self, text: str, title: str | None = None) -> dict[str, Any]:
        body = (text or "").strip()
        if not body:
            raise ArtifactError("note text must not be blank")
        body = body[:4000]
        meta: dict[str, Any] = {"title": (title or "Note")[:300], "text": body}
        delivered = await self._event("note", body[:2000], meta)
        if self.mcp_server_url:
            await self._forward("meeting_post_note", {**meta, "sessionId": self.session_id, "meetingId": self.meeting_id})
        return {**meta, "delivered": delivered}

    async def write_markdown(
        self, title: str, markdown: str, filename: str | None = None, *, pdf: bool = False, kind: str = "spec"
    ) -> dict[str, Any]:
        name = validate_filename(filename) if filename else slugify(title, ".md")
        if extension(name) != ".md":
            raise ArtifactError("markdown filename must end in .md")
        results = [await self.publish_artifact(filename=name, title=title, content=markdown.encode("utf-8"), kind=kind)]
        if pdf:
            pdf_name = name[: -len(".md")] + ".pdf"
            results.append(
                await self.publish_artifact(filename=pdf_name, title=title, content=render_pdf(title, markdown), kind="pdf")
            )
        return {"artifacts": results}

    async def create_spreadsheet(
        self, title: str, sheets: list[SheetSpec | dict[str, Any]], filename: str | None = None, *, kind: str = "excel"
    ) -> dict[str, Any]:
        specs = [s if isinstance(s, SheetSpec) else SheetSpec.model_validate(s) for s in sheets]
        name = validate_filename(filename) if filename else slugify(title, ".xlsx")
        if extension(name) != ".xlsx":
            raise ArtifactError("spreadsheet filename must end in .xlsx")
        content = await asyncio.to_thread(render_xlsx, title, specs)
        return await self.publish_artifact(filename=name, title=title, content=content, kind=kind)

    async def capture_screenshot(self, title: str | None = None) -> tuple[dict[str, Any], bytes]:
        if self._screenshot is None:
            raise ArtifactError("no screenshot source for this session")
        png = await self._screenshot()
        if not png.startswith(b"\x89PNG"):
            raise ArtifactError("screenshot is not a PNG")
        name = slugify(f"screenshot-{utc_iso()[:19].replace(':', '')}", ".png")
        meta = await self.publish_artifact(filename=name, title=title or "Desktop screenshot", content=png, kind="screenshot")
        return meta, png

    # ------------------------------------------------------------------ delivery

    async def _event(self, type: str, message: str, meta: dict[str, Any] | None = None) -> bool:
        payload = CallbackEventPayload(
            sessionId=self.session_id,
            meetingId=self.meeting_id,
            event=CallbackEventItem(
                id=f"evt_{uuid4().hex[:16]}",
                ts=utc_iso(),
                type=type,
                message=message,
                **({"meta": meta} if meta is not None else {}),
            ),
        )
        try:
            return await self.callbacks.send_event(payload)
        except Exception:
            log.exception("event %s could not be delivered", type)
            return False

    async def _forward(self, tool: str, arguments: dict[str, Any]) -> bool:
        """Call `tool` on the remote Meeting Buddy MCP server. Never raises."""
        try:
            await asyncio.wait_for(self._call_remote(tool, arguments), timeout=_REMOTE_TIMEOUT_S)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("forwarding %s to the remote MCP server failed: %s", tool, type(exc).__name__)
            await self._event("info", "Remote Meeting Buddy MCP forwarding failed", {"tool": tool, "error": type(exc).__name__})
            return False

    async def _call_remote(self, tool: str, arguments: dict[str, Any]) -> None:
        import httpx
        from mcp import ClientSession

        headers = {"Authorization": f"Bearer {self._pat_token}"} if self._pat_token else {}
        try:
            from mcp.client.streamable_http import streamable_http_client as _new_client
        except ImportError:
            _new_client = None
        if _new_client is not None:
            async with httpx.AsyncClient(headers=headers, timeout=_REMOTE_TIMEOUT_S, follow_redirects=False) as client:
                async with _new_client(self.mcp_server_url, http_client=client) as (read, write, _):
                    await self._remote_session(ClientSession, read, write, tool, arguments)
            return
        from mcp.client.streamable_http import streamablehttp_client

        async with streamablehttp_client(self.mcp_server_url, headers=headers, timeout=_REMOTE_TIMEOUT_S) as (read, write, _):
            await self._remote_session(ClientSession, read, write, tool, arguments)

    @staticmethod
    async def _remote_session(session_cls: Any, read: Any, write: Any, tool: str, arguments: dict[str, Any]) -> None:
        async with session_cls(read, write) as session:
            await session.initialize()
            result = await session.call_tool(tool, arguments, read_timeout_seconds=timedelta(seconds=_REMOTE_TIMEOUT_S))
            if getattr(result, "isError", False):
                raise RuntimeError(f"remote tool {tool} returned an error")

    # ------------------------------------------------------------------ MCP

    def build_mcp_app(self, freefall_bridge: Any = None, *, include_freefall_tools: bool = False) -> Any:
        return build_mcp_app(freefall_bridge, resolve=self, include_freefall_tools=include_freefall_tools)


# ----------------------------------------------------------------------------- MCP server

_active: MeetingBuddyMCP | None = None


def set_active_bridge(bridge: MeetingBuddyMCP | None) -> None:
    """The bridge of the session that is live now (one session per worker)."""
    global _active
    _active = bridge


def clear_active_bridge(bridge: MeetingBuddyMCP) -> None:
    global _active
    if _active is bridge:
        _active = None


def get_active_bridge() -> MeetingBuddyMCP | None:
    return _active


Resolver = Callable[[], "MeetingBuddyMCP | None"]


def build_mcp_app(
    freefall_bridge: Any = None,
    *,
    resolve: MeetingBuddyMCP | Resolver | None = None,
    name: str = "meeting-buddy-coworker",
    include_freefall_tools: bool = False,
) -> Any:
    """A FastMCP server with the `meeting_*` tools. Tools act on `resolve` (default: the active session).

    Freefall's own `freefall_*` tools (act, run_task, set_mode) bypass the human approval bridge
    and WORKER_SECRET, so they are added only with `include_freefall_tools=True` and a gated
    `freefall_bridge`."""
    from mcp.types import ImageContent, TextContent

    if isinstance(resolve, MeetingBuddyMCP):
        fixed = resolve
        resolve = lambda: fixed  # noqa: E731
    current: Resolver = resolve or get_active_bridge

    if include_freefall_tools and freefall_bridge is None:
        raise ValueError("freefall_* tools need a gated freefall_bridge")
    freefall_build = None
    if include_freefall_tools:
        try:
            from freefall.mcp import build as freefall_build
        except ImportError:
            freefall_build = None
    if freefall_build is not None:
        m = freefall_build(bridge=freefall_bridge)
    else:
        from mcp.server.fastmcp import FastMCP

        m = FastMCP(name)

    def bridge() -> MeetingBuddyMCP:
        b = current()
        if b is None:
            raise ValueError("no active meeting session on this worker")
        return b

    @m.tool()
    async def meeting_publish_artifact(
        filename: str,
        title: str,
        # Plain `str`, not `str | None`: FastMCP JSON-parses any other string argument, so
        # `text='{"a": 1}'` (a .json file) would arrive as a dict and fail validation.
        content_base64: str = "",
        text: str = "",
        kind: str = "file",
        mime_type: str | None = None,
    ) -> dict:
        """Publish a file (.md .txt .csv .json .xlsx .pdf .png, <= 10 MiB) to the meeting. Pass
        `content_base64` for binary files or `text` for UTF-8 text."""
        if bool(content_base64) == bool(text):
            raise ValueError("pass exactly one of content_base64 or text")
        content = decode_base64(content_base64) if content_base64 else text.encode("utf-8")
        return await bridge().publish_artifact(filename=filename, title=title, content=content, kind=kind, mime_type=mime_type)

    @m.tool()
    async def meeting_post_note(text: str, title: str | None = None) -> dict:
        """Post a short note to the meeting's activity feed."""
        return await bridge().post_note(text, title)

    @m.tool()
    async def meeting_write_markdown(
        title: str, markdown: str, filename: str | None = None, pdf: bool = False, kind: str = "spec"
    ) -> dict:
        """Publish a Markdown document (.md), optionally also as PDF."""
        return await bridge().write_markdown(title, markdown, filename, pdf=pdf, kind=kind)

    @m.tool()
    async def meeting_create_spreadsheet(
        title: str, sheets: list[SheetSpec], filename: str | None = None, kind: str = "excel"
    ) -> dict:
        """Publish an Excel workbook (.xlsx). Each sheet: name, columns, rows."""
        return await bridge().create_spreadsheet(title, sheets, filename, kind=kind)

    @m.tool()
    async def meeting_capture_screenshot(title: str | None = None) -> list:
        """Capture the co-worker desktop as PNG and publish it to the meeting."""
        meta, png = await bridge().capture_screenshot(title)
        return [
            TextContent(type="text", text=json.dumps(meta)),
            ImageContent(type="image", data=base64.b64encode(png).decode("ascii"), mimeType="image/png"),
        ]

    return m


__all__ = [
    "ArtifactError",
    "HooksCallbackSink",
    "MAX_ARTIFACT_BYTES",
    "MeetingBuddyMCP",
    "SheetSpec",
    "build_mcp_app",
    "decode_base64",
    "encode_content",
    "get_active_bridge",
    "render_pdf",
    "render_xlsx",
    "set_active_bridge",
    "slugify",
    "validate_filename",
]
