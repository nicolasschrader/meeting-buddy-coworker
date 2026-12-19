"""In-process stand-ins for the Meet driver and engine (COWORKER_FAKE_DRIVER=1, tests)."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import struct
import tempfile
import zlib
from pathlib import Path

from .config import child_env
from .models import ScreenshotSource, TranscriptChunk
from .session import DriverStateCallback, EngineHooks, SessionContext


def _png_1x1() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    pixels = zlib.compress(b"\x00\x20\x20\x20")
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")


_PNG = _png_1x1()
_SCROT_TIMEOUT_S = 5.0  # well under SessionManager's 15 s step timeout, so the fallback still runs
log = logging.getLogger(__name__)


async def _grab_x11_png(display: str) -> bytes | None:
    """A real PNG of the X display via scrot, or None on any failure."""
    with tempfile.TemporaryDirectory(prefix="coworker-fake-shot-") as tmp:
        path = Path(tmp) / "desktop.png"
        try:
            proc = await asyncio.create_subprocess_exec(
                "scrot", "--overwrite", "--silent", str(path),
                env=child_env(DISPLAY=display),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                code = await asyncio.wait_for(proc.wait(), timeout=_SCROT_TIMEOUT_S)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return None
            png = path.read_bytes() if code == 0 and path.exists() else b""
        except OSError as exc:
            log.info("fake driver: scrot failed (%s); using the 1x1 PNG", type(exc).__name__)
            return None
    return png if png.startswith(b"\x89PNG\r\n\x1a\n") else None


class FakeMeetDriver:
    """Joins instantly, shares instantly; screenshots are a real X grab when possible, else 1x1."""

    def __init__(self) -> None:
        self.screen_sharing = False
        self.left = False

    async def join(self, meet_url: str, display_name: str | None, on_state: DriverStateCallback) -> None:
        await on_state("awaiting_admit", "Waiting to be admitted (fake)")

    async def set_screen_share(self, enabled: bool) -> bool:
        self.screen_sharing = enabled
        return enabled

    async def screenshot(self, source: ScreenshotSource) -> bytes:
        display = os.environ.get("DISPLAY")
        if source == "desktop" and display and shutil.which("scrot"):
            png = await _grab_x11_png(display)
            if png:
                return png
        return _PNG

    async def leave(self) -> None:
        self.left = True

    async def close(self) -> None:
        self.screen_sharing = False


class FakeEngine:
    """Records what it receives; does no work."""

    def __init__(self) -> None:
        self.hooks: EngineHooks | None = None
        self.transcript: list[TranscriptChunk] = []
        self.commands: list[str] = []
        self.paused = False
        self.stopped = False

    async def start(self, context: SessionContext, hooks: EngineHooks) -> None:
        self.hooks = hooks

    async def ingest_transcript(self, chunks: list[TranscriptChunk]) -> None:
        self.transcript.extend(chunks)

    async def submit_command(self, text: str) -> None:
        self.commands.append(text)

    async def pause(self) -> None:
        self.paused = True

    async def resume(self) -> None:
        self.paused = False

    async def stop(self) -> None:
        self.stopped = True
