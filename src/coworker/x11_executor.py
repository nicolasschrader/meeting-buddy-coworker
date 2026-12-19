"""Freefall `CommandSink` for a Linux/X11 desktop (Xvfb), driven by xdotool/xclip/xdg-open.

Freefall's Python package has no Linux input backend, so this sink plans each command with
Freefall's own pure `plan_events` (same events, held-key tracking and drag-back release as its
`Executor`) and posts them through `xdotool`. Dry-run (or a `fake:*` provider) records the
events and spawns nothing.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import shutil
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from freefall.act.events import HeldState, OSEvent, plan_events
from freefall.act.events import release_all as plan_release_all
from freefall.act.executor import ExecResult
from freefall.act.mapping import Mapping
from freefall.brain.loop import STOPPED_BEFORE_SEND
from freefall.clock import SessionClock
from freefall.commands import ELEMENT_VERBS, Command
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame

from .config import child_env

log = logging.getLogger(__name__)

# Verbs that turn into OS input events (Freefall's act/executor.py INPUT_VERBS).
INPUT_VERBS = frozenset({"move", "click", "double", "drag", "scroll", "type", "press", "hold", "release", "wait"})
_PROC_TIMEOUT_S = 5.0
_BUTTONS = {"left": "1", "middle": "2", "right": "3"}

# Freefall key name (freefall.act.keys.KEY_CODES) -> X keysym. "fn" has no X equivalent.
KEYSYMS: dict[str, str | None] = {
    **{c: c for c in "abcdefghijklmnopqrstuvwxyz0123456789"},
    "=": "equal",
    "+": "plus",
    "-": "minus",
    "]": "bracketright",
    "[": "bracketleft",
    "'": "apostrophe",
    ";": "semicolon",
    "\\": "backslash",
    ",": "comma",
    "/": "slash",
    ".": "period",
    "`": "grave",
    "return": "Return",
    "tab": "Tab",
    "space": "space",
    "delete": "BackSpace",
    "escape": "Escape",
    "forwarddelete": "Delete",
    "home": "Home",
    "end": "End",
    "pageup": "Prior",
    "pagedown": "Next",
    "left": "Left",
    "right": "Right",
    "down": "Down",
    "up": "Up",
    "help": "Help",
    "capslock": "Caps_Lock",
    **{f"f{n}": f"F{n}" for n in range(1, 13)},
    "volumeup": "XF86AudioRaiseVolume",
    "volumedown": "XF86AudioLowerVolume",
    "mute": "XF86AudioMute",
    "cmd": "Super_L",
    "rightcmd": "Super_R",
    "shift": "Shift_L",
    "rightshift": "Shift_R",
    "option": "Alt_L",
    "rightoption": "Alt_R",
    "control": "Control_L",
    "rightcontrol": "Control_R",
    "fn": None,
}

# `open "<name>"` targets on the co-worker desktop (lower case). No terminal is offered.
APP_LAUNCHERS: dict[str, list[str]] = {
    "libreoffice calc": ["soffice", "--calc"],
    "calc": ["soffice", "--calc"],
    "tabelle": ["soffice", "--calc"],
    "libreoffice writer": ["soffice", "--writer"],
    "writer": ["soffice", "--writer"],
    "libreoffice impress": ["soffice", "--impress"],
    "impress": ["soffice", "--impress"],
}
_REAPERS: set[asyncio.Task[Any]] = set()
_BROWSER_NAMES = frozenset({"chromium", "chrome", "google chrome", "browser", "google meet", "meet"})


def is_fake_provider(provider: str | None) -> bool:
    """`fake` or `fake:<script>`: a scripted model that never looks at the screen."""
    return (provider or "").partition(":")[0].strip().lower() == "fake"


def default_work_dirs() -> tuple[str, ...]:
    data = os.environ.get("COWORKER_DATA_DIR", "/data")
    return (
        os.environ.get("COWORKER_WORK_DIR", os.path.join(data, "work")),
        os.environ.get("COWORKER_ARTIFACT_DIR", os.path.join(data, "artifacts")),
    )


class X11CommandSink:
    """Freefall `CommandSink`: `held`, `killswitch`, `async execute`, sync `release_all`.

    One instance per Brain run (its `KillSwitch` cannot be reset). `release_all()` must be
    synchronous for Freefall, so live key-ups are scheduled on the loop in order; `arelease_all()`
    awaits them (used on stop).
    """

    def __init__(
        self,
        *,
        clock: SessionClock,
        killswitch: KillSwitch | None = None,
        display: DisplayGeometry | None = None,
        dry_run: bool = False,
        provider: str | None = None,
        display_name: str | None = None,
        is_paused: Callable[[], bool] | None = None,
        on_command: Callable[[Command, ExecResult], None] | None = None,
        work_dirs: tuple[str, ...] | None = None,
    ) -> None:
        self.clock = clock
        self.killswitch = killswitch or KillSwitch()
        self.display = display
        provider = provider if provider is not None else os.environ.get("FREEFALL_PROVIDER", "")
        self.dry_run = bool(dry_run or is_fake_provider(provider))
        self.display_name = display_name or os.environ.get("DISPLAY", ":99")
        self._is_paused = is_paused or (lambda: False)
        self._on_command = on_command
        self.work_dirs = tuple(work_dirs) if work_dirs is not None else default_work_dirs()
        self.held = HeldState()
        self.pointer: tuple[float, float] | None = None
        self.pressed_at: tuple[float, float] | None = None
        # Dry-run record: every command seen, every planned event, every open/copy target.
        self.executed: list[Command] = []
        self.posted: list[OSEvent] = []
        self.opened: list[str] = []
        self._post_lock = asyncio.Lock()
        self._pending: set[asyncio.Task[Any]] = set()

    # ------------------------------------------------------------------ protocol

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult:
        res = ExecResult(cmd)
        acts = cmd.verb in INPUT_VERBS or cmd.verb in {"open", "copy"}
        if acts and (self.killswitch.stopped or self._is_paused()):
            # Brain skips the line as "stopped before it was sent", not as a failure.
            res.error = STOPPED_BEFORE_SEND
            return res
        self.executed.append(cmd)
        try:
            if cmd.verb in ELEMENT_VERBS:
                res.error = "element commands need a client with an element table"
            elif cmd.verb == "open":
                await self._open(cmd, res)
            elif cmd.verb == "copy":
                await self._copy(cmd, frame, res)
            elif cmd.verb in INPUT_VERBS:
                await self._input(cmd, frame, res)
            else:  # say, done, note, task, inspect, point, drawings: no OS input
                res.posted_t = self.clock.now()
        except asyncio.CancelledError:
            self.release_all()
            raise
        self._notify(cmd, res)
        return res

    def release_all(self) -> list[OSEvent]:
        """Let go of every held key and button (a held button is dragged back to where it
        went down, as Freefall's Executor does). Posts even after the kill switch."""
        back = self.pressed_at if self.held.button else None
        self.pressed_at = None
        evs = plan_release_all(self.held)
        if back is not None and evs:
            x, y = back
            evs = [OSEvent("mouse_drag", x, y, button=evs[0].button)] + [
                OSEvent("mouse_up", x, y, button=e.button) if e.kind == "mouse_up" else e for e in evs
            ]
            self.pointer = back
        if not evs:
            return evs
        if self.dry_run:
            self.posted.extend(evs)
            return evs
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            log.warning("release_all outside an event loop; %d X11 events not posted", len(evs))
            return evs
        task = loop.create_task(self._post_quietly(list(evs)))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        return evs

    async def arelease_all(self) -> list[OSEvent]:
        evs = self.release_all()
        await self.aclose()
        return evs

    async def aclose(self) -> None:
        """Wait (bounded) for scheduled key-ups to reach X."""
        if self._pending:
            await asyncio.wait(set(self._pending), timeout=_PROC_TIMEOUT_S)

    # ------------------------------------------------------------------ input

    async def _input(self, cmd: Command, frame: Frame | None, res: ExecResult) -> None:
        try:
            mapping = Mapping.for_frame(frame) if frame is not None else None
            res.events = plan_events(cmd, mapping, deepcopy(self.held))
        except Exception as exc:
            res.error = str(exc)
            return
        posted = 0
        try:
            for index, ev in enumerate(res.events, 1):
                if self.killswitch.stopped or self._is_paused():
                    res.error = "stopped by kill switch"
                    break
                if ev.kind == "sleep":
                    await asyncio.sleep(ev.ms / 1000.0)
                    continue
                ev = self._clamped(ev)
                if self.dry_run:
                    self.posted.append(ev)
                else:
                    async with self._post_lock:
                        await self._post(ev)
                posted = index
                self._track(ev)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            res.error = str(exc) or type(exc).__name__
        if res.error:
            del res.events[posted:]
            self.release_all()
        res.posted_t = self.clock.now()
        res.injected = not self.dry_run and res.error is None

    def _track(self, ev: OSEvent) -> None:
        if ev.kind == "key_down" and ev.key not in self.held.keys:
            self.held.keys.append(ev.key)
        elif ev.kind == "key_up" and ev.key in self.held.keys:
            self.held.keys.remove(ev.key)
        elif ev.kind == "mouse_down":
            self.held.button = ev.button
            self.pressed_at = (ev.x, ev.y) if ev.x is not None and ev.y is not None else self.pointer
        elif ev.kind == "mouse_up":
            self.held.button = None
            self.pressed_at = None
        if ev.x is not None and ev.y is not None:
            self.pointer = (ev.x, ev.y)

    def _clamped(self, ev: OSEvent) -> OSEvent:
        """Keep pointer events on the X screen (Freefall's Mapping already clamps to the shot)."""
        if self.display is None or ev.x is None or ev.y is None:
            return ev
        d = self.display
        x = min(max(ev.x, d.x), d.x + d.width_pt - 1)
        y = min(max(ev.y, d.y), d.y + d.height_pt - 1)
        if (x, y) == (ev.x, ev.y):
            return ev
        out = deepcopy(ev)
        out.x, out.y = x, y
        return out

    async def _post_quietly(self, evs: list[OSEvent]) -> None:
        async with self._post_lock:
            for ev in evs:
                try:
                    await self._post(ev)
                except Exception as exc:
                    log.warning("releasing %s failed: %s", ev.describe(), exc)

    async def _post(self, ev: OSEvent) -> None:
        for argv in xdotool_argv(ev):
            await self._run(argv)

    # ------------------------------------------------------------------ open / copy

    async def _open(self, cmd: Command, res: ExecResult) -> None:
        target = str(cmd.args.get("text", "")).strip()
        argv, kind, name, error = self._classify_open(target)
        if error:
            res.error = error
            return
        if self.dry_run:
            self.opened.append(target)
        else:
            try:
                await self._spawn(argv)
            except Exception as exc:
                res.error = f"open failed: {exc}"
                return
        res.posted_t = self.clock.now()
        res.injected = not self.dry_run
        res.opened_app, res.opened_kind = name, kind

    def _classify_open(self, target: str) -> tuple[list[str], str, str, str | None]:
        """(argv, opened_kind, opened_app, error)."""
        lowered = target.lower()
        scheme = urlsplit(target).scheme.lower() if "://" in target or ":" in target[:12] else ""
        if scheme in ("http", "https"):
            return ["xdg-open", target], "url", target, None
        if target.startswith("/"):
            real = os.path.realpath(target)
            for root in self.work_dirs:
                root_real = os.path.realpath(root)
                if real == root_real or real.startswith(root_real + os.sep):
                    kind = "folder" if os.path.isdir(real) else "app"
                    return ["xdg-open", real], kind, Path(real).name, None
            return [], "", "", "open: path outside the work folders"
        if scheme:
            return [], "", "", "open: not available on this desktop"
        if lowered in APP_LAUNCHERS:
            return list(APP_LAUNCHERS[lowered]), "app", target, None
        if lowered in _BROWSER_NAMES:
            argv = ["xdotool", "search", "--onlyvisible", "--class", "chromium", "windowactivate"]
            return argv, "app", "Chromium", None
        available = ", ".join(sorted({*APP_LAUNCHERS, "chromium"}))
        return [], "", "", f'open: unknown app "{target}"; available: {available}'

    async def _copy(self, cmd: Command, frame: Frame | None, res: ExecResult) -> None:
        if frame is None:
            res.error = "copy needs a screenshot"
            return
        try:
            png = crop_png(frame, cmd.args["x"], cmd.args["y"], cmd.args["w"], cmd.args["h"])
        except Exception as exc:
            res.error = f"copy failed: {exc}"
            return
        if self.dry_run:
            self.opened.append(f"clipboard:image/png:{len(png)}")
        else:
            try:
                await self._run(["xclip", "-selection", "clipboard", "-t", "image/png", "-i"], stdin=png)
            except Exception as exc:
                res.error = f"copy failed: {exc}"
                return
        res.posted_t = self.clock.now()
        res.injected = not self.dry_run

    # ------------------------------------------------------------------ processes

    def _env(self) -> dict[str, str]:
        # The server's own PULSE_SOURCE is the meeting audio (STT); a browser opened via xdg-open
        # must never get it as its microphone.
        return child_env(DISPLAY=self.display_name, PULSE_SOURCE="silent_mic.monitor")

    async def _run(self, argv: list[str], *, stdin: bytes | None = None) -> None:
        """Run one tool to completion; raise on a missing binary, timeout or non-zero exit."""
        if self.dry_run:  # defensive: dry-run never reaches a process
            raise RuntimeError("dry-run sink must not spawn processes")
        if shutil.which(argv[0]) is None:
            raise RuntimeError(f"{argv[0]} is not installed")
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            env=self._env(),
        )
        try:
            _, err = await asyncio.wait_for(proc.communicate(stdin), timeout=_PROC_TIMEOUT_S)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            proc.kill()
            await proc.wait()
            raise
        if proc.returncode != 0:
            detail = (err or b"").decode("utf-8", "replace").strip()[:200]
            raise RuntimeError(f"{argv[0]} {argv[1] if len(argv) > 1 else ''} failed ({proc.returncode}): {detail}")

    async def _spawn(self, argv: list[str]) -> None:
        """Start a long-lived program (xdg-open, soffice) detached; fail only on a quick error."""
        if shutil.which(argv[0]) is None:
            raise RuntimeError(f"{argv[0]} is not installed")
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=self._env(),
            start_new_session=True,
        )
        try:
            code = await asyncio.wait_for(proc.wait(), timeout=0.5)
        except asyncio.TimeoutError:
            reaper = asyncio.get_running_loop().create_task(proc.wait())  # reap it later, no zombie
            _REAPERS.add(reaper)
            reaper.add_done_callback(_REAPERS.discard)
            return
        if code != 0:
            raise RuntimeError(f"{argv[0]} exited with {code}")

    def _notify(self, cmd: Command, res: ExecResult) -> None:
        if self._on_command is None:
            return
        try:
            self._on_command(cmd, res)
        except Exception:
            log.exception("on_command hook failed for %s", cmd.verb)


def xdotool_argv(ev: OSEvent) -> list[list[str]]:
    """The xdotool invocations for one Freefall OS event (keys by name; mac keycodes ignored)."""

    def at() -> list[str]:
        return ["mousemove", "--sync", str(round(ev.x)), str(round(ev.y))] if ev.x is not None and ev.y is not None else []

    button = _BUTTONS.get(ev.button or "left", "1")
    if ev.kind in ("mouse_move", "mouse_drag"):
        return [["xdotool", *at()]] if at() else []
    if ev.kind == "mouse_down":
        return [["xdotool", *at(), "mousedown", button]]
    if ev.kind == "mouse_up":
        return [["xdotool", *at(), "mouseup", button]]
    if ev.kind in ("key_down", "key_up"):
        keysym = KEYSYMS.get(ev.key or "")
        if keysym is None:
            if ev.key in KEYSYMS:  # an explicit no-op such as fn
                return []
            raise ValueError(f"no X keysym for key {ev.key!r}")
        return [["xdotool", "keydown" if ev.kind == "key_down" else "keyup", keysym]]
    if ev.kind == "unicode":
        return [["xdotool", "type", "--delay", "8", "--", ev.text or ""]] if ev.text else []
    if ev.kind == "scroll":
        # Freefall line units: negative dy = down (button 5), negative dx = right (button 7).
        out: list[list[str]] = []
        for amount, neg, pos in ((ev.dy, "5", "4"), (ev.dx, "7", "6")):
            if amount:
                btn = neg if amount < 0 else pos
                out.append(["xdotool", *at(), "click", "--repeat", str(abs(int(amount))), "--delay", "10", btn])
        return out
    if ev.kind == "sleep":
        return []
    raise ValueError(f"unsupported OS event {ev.kind!r}")


def crop_png(frame: Frame, x: int, y: int, w: int, h: int) -> bytes:
    from PIL import Image

    with Image.open(io.BytesIO(frame.jpeg)) as img:
        box = (max(0, x), max(0, y), min(img.width, x + w), min(img.height, y + h))
        if box[2] <= box[0] or box[3] <= box[1]:
            raise ValueError("copy region is outside the screenshot")
        out = io.BytesIO()
        img.crop(box).save(out, format="PNG")
        return out.getvalue()
