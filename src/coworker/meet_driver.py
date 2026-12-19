"""Google Meet driver: a persistent Chromium profile on the Xvfb display, driven by Playwright.

Implements `session.MeetDriver`. Security rule: Google sign-in pages, CAPTCHAs and "verify it's
you" challenges are never automated. The driver reports `needs_login`, stops clicking and only
reads the page until a human has cleared the gate through noVNC.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .config import Settings, child_env
from .models import ScreenshotSource
from .session import DriverState, DriverStateCallback, SessionContext, UpstreamError

if TYPE_CHECKING:  # Playwright is imported lazily so tests and the fake driver never need it.
    from playwright.async_api import BrowserContext, Locator, Page, Playwright

log = logging.getLogger(__name__)

# "unreadable": the page could not be read at all; "unknown": read, but nothing recognised.
MeetState = Literal[
    "prejoin", "needs_login", "awaiting_admit", "active", "denied", "ended", "unknown", "unreadable"
]

_POLL_S = 1.5
_WATCH_S = 3.0
_NAV_TIMEOUT_MS = 45_000
_CLICK_TIMEOUT_MS = 5_000
_JOIN_RETRY_S = 20.0
# Consecutive clean polls before a gate counts as gone: Google interstitials flicker between pages.
_GATE_CLEAR_POLLS = 3
# Time from opening the page to being admitted, not counting time spent behind a login gate.
_ADMIT_TIMEOUT_S = 15 * 60


# ---------------------------------------------------------------------------- errors


class ScreenShareError(UpstreamError):
    status_code, code = 502, "screen_share_failed"


class ScreenshotError(UpstreamError):
    status_code, code = 502, "screenshot_failed"


class MeetJoinError(RuntimeError):
    """Joining failed; the session reports `Could not join the meeting: <class name>`."""


class MuteVerificationError(MeetJoinError):
    """Microphone or camera could not be confirmed off; joining unmuted is never allowed."""


class JoinDeniedError(MeetJoinError):
    pass


class MeetingEndedError(MeetJoinError):
    pass


class AdmitTimeoutError(MeetJoinError):
    pass


class LoginTimeoutError(MeetJoinError):
    pass


class _GateShowing(RuntimeError):
    """A gate appeared mid-join; the join loop retries on its next poll."""


class BrowserClosedError(MeetJoinError):
    pass


# --------------------------------------------------------------- UI labels (EN + DE)


def _rx(*patterns: str) -> re.Pattern[str]:
    return re.compile("|".join(f"(?:{p})" for p in patterns), re.IGNORECASE)


JOIN_LABELS = _rx(r"^\s*join now\s*$", r"^\s*jetzt teilnehmen\s*$", r"^\s*join here too\s*$",
                  r"^\s*hier auch teilnehmen\s*$")
ASK_LABELS = _rx(r"^\s*ask to join\s*$", r"^\s*teilnahme anfragen\s*$")
NO_DEVICES_LABELS = _rx(r"continue without (microphone|mic) and camera",
                        r"ohne mikrofon und kamera (fortfahren|weiter)")
NAME_LABELS = _rx(r"your name", r"ihr name", r"dein name")
LEAVE_LABELS = _rx(r"leave call", r"anruf verlassen", r"besprechung verlassen")
PRESENT_LABELS = _rx(r"^\s*share screen", r"^\s*present now", r"^\s*bildschirm teilen",
                     r"^\s*jetzt präsentieren")
STOP_PRESENT_LABELS = _rx(r"stop presenting", r"stop sharing", r"präsentation beenden",
                          r"präsentieren beenden", r"teilen beenden", r"freigabe beenden")
ENTIRE_SCREEN_LABELS = _rx(r"entire screen", r"gesamte[rn]? bildschirm")
MIC_OFF_LABELS = _rx(r"turn off microphone", r"mikrofon (deaktivieren|ausschalten)")
MIC_ON_LABELS = _rx(r"turn on microphone", r"mikrofon (aktivieren|einschalten)")
CAM_OFF_LABELS = _rx(r"turn off camera", r"kamera (deaktivieren|ausschalten)")
CAM_ON_LABELS = _rx(r"turn on camera", r"kamera (aktivieren|einschalten)")

# Anything that looks like sign-in, CAPTCHA or identity verification. Err on the side of
# detecting too much: a false positive only stalls the join until a human looks.
GATE_URL = _rx(r"^https?://accounts\.google\.[^/]+/", r"^https?://(www\.)?google\.[^/]+/sorry",
               r"recaptcha", r"captcha", r"/challenge", r"servicelogin", r"/signin")
GATE_TEXT = _rx(
    r"verify it'?s you", r"bestätigen sie, dass sie es sind", r"bestätige, dass du es bist",
    r"unusual traffic", r"ungewöhnliche[nr]? (daten)?verkehr", r"i'?m not a robot", r"ich bin kein roboter",
    r"couldn'?t sign you in", r"anmeldung nicht möglich", r"this browser or app may not be secure",
    r"browser oder diese app ist möglicherweise nicht sicher", r"sign in to join", r"to join this call, sign in",
    r"melden sie sich an, um", r"melde dich an, um", r"captcha",
)
SIGN_IN_LABELS = _rx(r"^\s*sign in\s*$", r"^\s*anmelden\s*$")
DENIED_TEXT = _rx(
    r"you can'?t join this (video )?call", r"denied your request", r"no one responded to your request",
    r"sie können (an diesem anruf|diesem videoanruf) nicht teilnehmen",
    r"du kannst (an diesem anruf|diesem videoanruf) nicht teilnehmen", r"anfrage wurde abgelehnt",
    r"niemand hat auf (ihre|deine) anfrage", r"you'?ve been removed", r"sie wurden .*entfernt",
    r"du wurdest .*entfernt",
)
ENDED_TEXT = _rx(
    r"you left the meeting", r"you'?ve left the (call|meeting)", r"the call has ended", r"call ended",
    r"return to home screen", r"sie haben die besprechung verlassen", r"du hast die besprechung verlassen",
    r"(der )?anruf wurde beendet", r"besprechung wurde beendet", r"zurück zum startbildschirm",
)
WAITING_TEXT = _rx(
    r"asking to be (let|admitted) in", r"you'?ll join the call when someone lets you in",
    r"waiting for the host", r"please wait until a meeting host", r"teilnahme wird angefragt",
    r"wenn (sie|dich) jemand", r"bis (ein|der) (organisator|gastgeber)",
)
PRESENTING_TEXT = _rx(r"you are presenting", r"you'?re presenting", r"sie präsentieren", r"du präsentierst")


def classify_url(url: str) -> MeetState | None:
    """Gate check that needs no DOM; `None` means "look at the page"."""
    return "needs_login" if GATE_URL.search(url) else None


# ----------------------------------------------------------------------------- driver


class PlaywrightMeetDriver:
    """`MeetDriver` backed by a persistent Chromium profile (`/data/profile`) on `DISPLAY`."""

    def __init__(
        self,
        *,
        profile_dir: str,
        display: str = ":99",
        login_timeout_s: float = 1800.0,
        capture_source: str = "Entire screen",
        pulse_sink: str = "meet_sink",
        pulse_source: str = "silent_mic.monitor",
    ) -> None:
        self._profile_dir = profile_dir
        self._display = display
        self._login_timeout_s = login_timeout_s
        self._capture_source = capture_source
        self._pulse_sink = pulse_sink
        self._pulse_source = pulse_source
        self._pw: Playwright | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._meet_url: str | None = None
        self._watcher: asyncio.Task[None] | None = None
        self._closing = False
        self._last_state: DriverState | None = None

    # ------------------------------------------------------------------ protocol

    async def join(self, meet_url: str, display_name: str | None, on_state: DriverStateCallback) -> None:
        self._meet_url = meet_url
        page = await self._launch()
        await page.goto(meet_url, wait_until="domcontentloaded", timeout=_NAV_TIMEOUT_MS)

        admit_budget = float(_ADMIT_TIMEOUT_S)
        login_started: float | None = None
        clean_polls = 0
        last_join_click = 0.0
        while True:
            loop_started = time.monotonic()
            state = await self._detect(page)

            if login_started is not None:
                if loop_started - login_started > self._login_timeout_s:
                    raise LoginTimeoutError("Google login was not completed in time")
                # Passive (never click, type or navigate) until the gate has been gone for several
                # polls in a row; an unreadable page never counts as "gone".
                clean_polls = 0 if state in ("needs_login", "unreadable") else clean_polls + 1
                if clean_polls < _GATE_CLEAR_POLLS:
                    await asyncio.sleep(_POLL_S)
                    continue
                login_started, clean_polls = None, 0
                await self._report(on_state, "joining", "Sign-in completed; joining the meeting")
                if not self._on_meeting_page(page.url):
                    # Google often lands on the Meet home page after sign-in.
                    await page.goto(meet_url, wait_until="domcontentloaded", timeout=_NAV_TIMEOUT_MS)
                    continue
            elif state == "needs_login":
                login_started = loop_started
                await self._report(on_state, "needs_login",
                                   "Google sign-in or verification required; complete it via noVNC")
                await asyncio.sleep(_POLL_S)
                continue

            if state == "active":
                break
            if state == "denied":
                raise JoinDeniedError("the meeting host denied or ignored the join request")
            if state == "ended":
                raise MeetingEndedError("the meeting ended before the bot was admitted")
            if state == "awaiting_admit":
                await self._report(on_state, "awaiting_admit", "Waiting for the host to admit the co-worker")
            elif state == "prejoin" and loop_started - last_join_click > _JOIN_RETRY_S:
                try:
                    if await self._join_muted(page, display_name):
                        last_join_click = time.monotonic()
                except MuteVerificationError:
                    raise
                except Exception:  # the green room re-rendered mid-click; retry on the next poll
                    log.warning("join attempt failed; retrying", exc_info=True)

            await asyncio.sleep(_POLL_S)
            admit_budget -= time.monotonic() - loop_started
            if admit_budget <= 0:
                raise AdmitTimeoutError("was not admitted to the meeting in time")

        self._watcher = asyncio.create_task(self._watch(on_state), name="meet-driver-watch")

    async def set_screen_share(self, enabled: bool) -> bool:
        page = self._require_page(ScreenShareError)
        if await self._is_presenting(page) == enabled:
            return enabled
        if enabled:
            if not await self._click(page, PRESENT_LABELS):
                raise ScreenShareError("Meet present / share-screen button not found")
            # Some Meet versions open a menu first; Chromium's own picker is auto-accepted by
            # --auto-select-desktop-capture-source.
            await asyncio.sleep(0.8)
            await self._click(page, ENTIRE_SCREEN_LABELS, role="menuitem")
        elif not await self._click(page, STOP_PRESENT_LABELS):
            raise ScreenShareError("Meet stop-presenting button not found")

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            if await self._is_presenting(page) == enabled:
                return enabled
        raise ScreenShareError(f"Meet did not {'start' if enabled else 'stop'} presenting after the click")

    async def screenshot(self, source: ScreenshotSource) -> bytes:
        return await (self.screenshot_page() if source == "page" else self.screenshot_desktop())

    async def screenshot_page(self) -> bytes:
        page = self._require_page(ScreenshotError)
        try:
            png = await page.screenshot(type="png", timeout=10_000)
        except Exception as exc:
            raise ScreenshotError(f"page screenshot failed: {type(exc).__name__}") from exc
        if not png:
            raise ScreenshotError("page screenshot was empty")
        return png

    async def screenshot_desktop(self) -> bytes:
        with tempfile.TemporaryDirectory(prefix="coworker-shot-") as tmp:
            path = Path(tmp) / "desktop.png"
            try:
                proc = await asyncio.create_subprocess_exec(
                    "scrot", "--overwrite", "--silent", str(path),
                    env=child_env(DISPLAY=self._display),
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
                )
                _, err = await asyncio.wait_for(proc.communicate(), timeout=10.0)
            except (OSError, asyncio.TimeoutError) as exc:
                raise ScreenshotError(f"desktop screenshot failed: {type(exc).__name__}") from exc
            if proc.returncode != 0 or not path.exists():
                raise ScreenshotError(f"scrot exited {proc.returncode}: {err.decode(errors='replace')[:200]}")
            png = path.read_bytes()
        if not png:
            raise ScreenshotError("desktop screenshot was empty")
        return png

    async def leave(self) -> None:
        self._closing = True
        await self._stop_watcher()
        page = self._page
        if page is None or page.is_closed():
            return
        try:
            if await self._click(page, LEAVE_LABELS):
                await asyncio.sleep(1.0)
        except Exception:
            log.warning("could not click Leave call", exc_info=True)

    async def close(self) -> None:
        self._closing = True
        await self._stop_watcher()
        context, pw = self._context, self._pw
        self._context = self._page = self._pw = None
        if context is not None:
            try:
                await context.close()
            except Exception:
                log.warning("closing the browser context failed", exc_info=True)
        if pw is not None:
            try:
                await pw.stop()
            except Exception:
                log.warning("stopping Playwright failed", exc_info=True)

    # ------------------------------------------------------------------ browser

    async def _launch(self) -> Page:
        from playwright.async_api import async_playwright

        Path(self._profile_dir).mkdir(parents=True, exist_ok=True)
        # A container restart leaves Chromium's profile lock behind; Chromium refuses to start on it.
        for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            Path(self._profile_dir, name).unlink(missing_ok=True)

        self._pw = await async_playwright().start()
        self._context = await self._pw.chromium.launch_persistent_context(
            self._profile_dir,
            headless=False,
            no_viewport=True,
            permissions=["microphone", "camera"],
            # `env` replaces the whole environment: keep it minus secrets, route audio explicitly.
            env=child_env(
                DISPLAY=self._display,
                PULSE_SINK=self._pulse_sink,  # meeting audio -> meet_sink -> STT
                PULSE_SOURCE=self._pulse_source,  # Chromium's "mic" only ever hears silence
            ),
            args=[
                "--lang=en-US",
                "--window-position=0,0",
                "--window-size=1280,800",
                "--no-first-run",
                "--no-default-browser-check",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--autoplay-policy=no-user-gesture-required",
                "--use-fake-ui-for-media-stream",
                f"--auto-select-desktop-capture-source={self._capture_source}",
            ],
        )
        self._page = self._context.pages[0] if self._context.pages else await self._context.new_page()
        return self._page

    def _require_page(self, error: type[UpstreamError]) -> Page:
        page = self._page
        if page is None or page.is_closed():
            raise error("the Meet page is not open")
        return page

    def _on_meeting_page(self, url: str) -> bool:
        return bool(self._meet_url) and url.split("?")[0].rstrip("/") == self._meet_url.split("?")[0].rstrip("/")

    # ------------------------------------------------------------------ detection

    async def _detect(self, page: Page) -> MeetState:
        """Read-only classification of the current page."""
        if page.is_closed():
            return "ended"
        if classify_url(page.url):
            return "needs_login"
        try:
            captcha_frames = await page.locator('iframe[src*="recaptcha"], iframe[title*="reCAPTCHA" i]').count()
        except Exception:  # page mid-navigation: nothing to act on until the next poll
            return "unreadable"
        if captcha_frames:
            return "needs_login"
        text = await self._body_text(page)
        if text is None:  # never fail open into "no gate"
            return "unreadable"
        if GATE_TEXT.search(text):
            return "needs_login"
        # Before the text checks: chat or captions in a live call may contain "call ended".
        if await self._visible(page, LEAVE_LABELS):
            return "active"
        if DENIED_TEXT.search(text):
            return "denied"
        if ENDED_TEXT.search(text):
            return "ended"
        if WAITING_TEXT.search(text):
            return "awaiting_admit"
        if await self._visible(page, JOIN_LABELS) or await self._visible(page, ASK_LABELS):
            return "prejoin"
        if await self._visible(page, SIGN_IN_LABELS):
            return "needs_login"
        return "unknown"

    async def _body_text(self, page: Page) -> str | None:
        """The page text, or None when it cannot be read."""
        try:
            return await page.locator("body").inner_text(timeout=5_000)
        except Exception:
            return None

    async def _is_presenting(self, page: Page) -> bool:
        if await self._visible(page, STOP_PRESENT_LABELS):
            return True
        return bool(PRESENTING_TEXT.search(await self._body_text(page) or ""))

    # ------------------------------------------------------------------ joining

    async def _join_muted(self, page: Page, display_name: str | None) -> bool:
        """Turn mic and camera off (verified), set the guest name and click Join / Ask to join."""
        if await self._gated(page):
            return False
        await self._click(page, NO_DEVICES_LABELS)
        await self._ensure_off(page, "microphone", MIC_OFF_LABELS, MIC_ON_LABELS)
        await self._ensure_off(page, "camera", CAM_OFF_LABELS, CAM_ON_LABELS)

        if display_name:
            name_box = page.get_by_role("textbox", name=NAME_LABELS).first
            if await self._is_visible(name_box) and not await self._gated(page):
                await name_box.fill(display_name, timeout=_CLICK_TIMEOUT_MS)

        # Toggles can flip back while the green room settles; check once more right before joining.
        if await self._visible(page, MIC_OFF_LABELS) or await self._visible(page, CAM_OFF_LABELS):
            raise MuteVerificationError("microphone or camera turned back on before joining")
        if await self._gated(page):
            return False
        return await self._click(page, JOIN_LABELS) or await self._click(page, ASK_LABELS)

    async def _ensure_off(self, page: Page, device: str, off: re.Pattern[str], on: re.Pattern[str]) -> None:
        if await self._visible(page, off):
            if await self._gated(page):
                raise _GateShowing(f"a gate appeared while turning off the {device}")
            await self._click(page, off)
            await asyncio.sleep(0.5)
        if await self._visible(page, off):
            raise MuteVerificationError(f"could not turn off the {device} before joining")
        if not await self._visible(page, on):
            # No device (or a disabled toggle): nothing can be sent, so it counts as off.
            log.info("%s toggle not found; treating it as off", device)

    async def _gated(self, page: Page) -> bool:
        # Never click on a page that cannot be read or classified.
        return await self._detect(page) in ("needs_login", "unknown", "unreadable")

    # ------------------------------------------------------------------ in-meeting watch

    async def _watch(self, on_state: DriverStateCallback) -> None:
        gated, clean_polls, unreadable_polls = False, 0, 0
        while not self._closing:
            await asyncio.sleep(_WATCH_S)
            if self._closing:
                return
            page = self._page
            try:
                if page is None or page.is_closed():
                    await self._report(on_state, "error", "The browser closed unexpectedly")
                    return
                state = await self._detect(page)
                if state != "needs_login" and self._other_page_gated(page):
                    state = "needs_login"
            except asyncio.CancelledError:
                raise
            except Exception:
                if self._closing:
                    return
                log.warning("meet watcher check failed", exc_info=True)
                continue
            if self._closing:
                return
            if state in ("ended", "denied"):
                await self._report(on_state, "left", "Removed from the meeting or the meeting ended")
                return
            # A page that stays unreadable may be hiding a gate: fail closed after a few polls.
            unreadable_polls = unreadable_polls + 1 if state == "unreadable" else 0
            if unreadable_polls >= _GATE_CLEAR_POLLS:
                state = "needs_login"
            if state == "needs_login":
                # The session pauses the engine: the agent never acts on a sign-in or CAPTCHA page.
                gated, clean_polls = True, 0
                await self._report(on_state, "needs_login",
                                   "Google sign-in or verification appeared; complete it via noVNC")
            elif gated:
                clean_polls = clean_polls + 1 if state == "active" else 0
                if clean_polls >= _GATE_CLEAR_POLLS:
                    gated, clean_polls = False, 0
                    await self._report(on_state, "in_meeting", "Verification completed; back in the meeting")

    def _other_page_gated(self, meet_page: Page) -> bool:
        """A sign-in or CAPTCHA URL in any other tab of the browser (URL check only, no DOM)."""
        context = self._context
        pages = context.pages if context is not None else []
        return any(p is not meet_page and not p.is_closed() and classify_url(p.url) for p in pages)

    async def _stop_watcher(self) -> None:
        task, self._watcher = self._watcher, None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            await asyncio.wait({task})

    async def _report(self, on_state: DriverStateCallback, state: DriverState, message: str) -> None:
        if state == self._last_state:
            return
        self._last_state = state
        await on_state(state, message)

    # ------------------------------------------------------------------ helpers

    @staticmethod
    async def _is_visible(locator: Locator) -> bool:
        try:
            return await locator.is_visible()
        except Exception:
            return False

    async def _visible(self, page: Page, name: re.Pattern[str], role: Any = "button") -> bool:
        return await self._is_visible(page.get_by_role(role, name=name).first)

    async def _click(self, page: Page, name: re.Pattern[str], role: Any = "button") -> bool:
        target = page.get_by_role(role, name=name).first
        if not await self._is_visible(target):
            return False
        await target.click(timeout=_CLICK_TIMEOUT_MS)
        return True


def create_meet_driver(settings: Settings, ctx: SessionContext) -> PlaywrightMeetDriver:
    """`session.DriverFactory`: builds the driver without launching anything."""
    del ctx  # one browser per worker; the Meet URL arrives with `join`
    return PlaywrightMeetDriver(
        profile_dir=settings.profile_dir,
        display=settings.display,
        login_timeout_s=float(settings.needs_login_timeout_s),
        capture_source=os.environ.get("COWORKER_CAPTURE_SOURCE", "Entire screen"),
    )
