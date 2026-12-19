"""Human-in-the-loop safety gate: the engine asks, the backend decides, timeouts deny."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Literal
from uuid import uuid4

from .models import PendingApproval, RiskLevel, utc_iso

log = logging.getLogger(__name__)

OnRequested = Callable[[PendingApproval], None]
# (pending, approved, reason); reason is the decision reason or a denial cause like "timeout".
OnResolved = Callable[[PendingApproval, bool, str | None], None]


class SafetyGateBridge:
    """Holds at most one pending approval. Anything but an explicit "approve" is a denial."""

    def __init__(
        self,
        *,
        on_requested: OnRequested | None = None,
        on_resolved: OnResolved | None = None,
    ) -> None:
        self._on_requested = on_requested
        self._on_resolved = on_resolved
        self._pending: PendingApproval | None = None
        self._future: asyncio.Future[bool] | None = None

    @property
    def pending(self) -> PendingApproval | None:
        return self._pending

    async def request_approval(
        self, action: str, reason: str, risk: RiskLevel, *, timeout_s: float = 600.0
    ) -> bool:
        """Wait for a decision. Timeout, `cancel_all` or a hook error return `False`.

        Cancellation of the calling task re-raises `CancelledError` (after cleanup) so task
        cancellation keeps working; it never approves.
        """
        if self._pending is not None:
            log.warning("approval for %r denied: another approval is already pending", action)
            return False

        pending = PendingApproval(
            id=f"apr_{uuid4().hex[:12]}", action=action, reason=reason, risk=risk, requestedAt=utc_iso()
        )
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._pending, self._future = pending, future
        try:
            if self._on_requested is not None:
                self._on_requested(pending)
            return await asyncio.wait_for(future, timeout=timeout_s) is True
        except asyncio.TimeoutError:
            self._finish(future, False, "timeout")
            return False
        except asyncio.CancelledError:
            self._finish(future, False, "cancelled")
            raise
        except Exception:
            log.exception("approval %s failed; denying", pending.id)
            self._finish(future, False, "error")
            return False

    def resolve(self, approval_id: str, decision: Literal["approve", "deny"], reason: str | None = None) -> bool:
        """Apply a decision. Raises `KeyError` if `approval_id` is not the pending approval."""
        pending, future = self._pending, self._future
        if pending is None or future is None or pending.id != approval_id or future.done():
            raise KeyError(approval_id)
        approved = decision == "approve"
        self._finish(future, approved, reason)
        return approved

    def cancel_all(self, reason: str = "session_stopped") -> None:
        """Deny whatever is pending; the waiting `request_approval` returns `False`."""
        if self._future is not None:
            self._finish(self._future, False, reason)

    def _finish(self, future: asyncio.Future[bool], approved: bool, reason: str | None) -> None:
        """Clear the pending approval once, settle its future and notify. Idempotent."""
        if self._future is not future or self._pending is None:
            return
        pending = self._pending
        self._pending, self._future = None, None
        if not future.done():
            future.set_result(approved)
        if self._on_resolved is None:
            return
        try:
            self._on_resolved(pending, approved, reason)
        except Exception:
            log.exception("on_resolved hook failed for approval %s", pending.id)
