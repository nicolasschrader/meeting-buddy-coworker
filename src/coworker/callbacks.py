"""Ordered, retrying delivery of session events and artifacts to the Meeting Buddy backend."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from .models import CallbackArtifactPayload, CallbackEventPayload

log = logging.getLogger(__name__)

_RETRY_STATUS = {429} | set(range(500, 600))
_BASE_BACKOFF_S = 0.25
_DEFAULT_TIMEOUT = httpx.Timeout(10.0, connect=5.0)


class CallbackClient:
    """POSTs to `<callback_url>/events` and `<callback_url>/artifacts` with a bearer token.

    Deliveries are serialized by one lock (held across retries), so the backend sees them in
    call order. Failures are logged and reported as `False`; they never raise.
    """

    def __init__(
        self,
        callback_url: str,
        callback_token: str,
        *,
        client: httpx.AsyncClient | None = None,
        max_retries: int = 2,
    ) -> None:
        self._base_url = callback_url.rstrip("/")
        self.token = callback_token  # redacted from outgoing events
        self._headers = {"Authorization": f"Bearer {callback_token}"}
        self._client = client or httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT)
        self._owns_client = client is None
        self._max_retries = max(0, max_retries)
        self._lock = asyncio.Lock()

    async def send_event(self, payload: CallbackEventPayload) -> bool:
        body = payload.model_dump(mode="json", exclude_unset=True)
        label = f"event:{payload.event.type}" if payload.event else "event:state"
        return await self._post("/events", body, label)

    async def send_artifact(self, payload: CallbackArtifactPayload) -> bool:
        body = payload.model_dump(mode="json")
        return await self._post("/artifacts", body, f"artifact:{payload.kind}")

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _post(self, path: str, body: dict[str, Any], label: str) -> bool:
        url = f"{self._base_url}{path}"
        async with self._lock:
            for attempt in range(self._max_retries + 1):
                retryable = False
                try:
                    response = await self._client.post(url, json=body, headers=self._headers)
                except httpx.TransportError as exc:
                    retryable = True
                    log.warning("callback %s attempt %d failed: %s", label, attempt + 1, type(exc).__name__)
                except Exception:  # never let a callback failure kill the session loop
                    log.exception("callback %s failed unexpectedly", label)
                    return False
                else:
                    if response.is_success:
                        return True
                    retryable = response.status_code in _RETRY_STATUS
                    log.warning(
                        "callback %s attempt %d got HTTP %d", label, attempt + 1, response.status_code
                    )
                if not retryable or attempt == self._max_retries:
                    break
                await asyncio.sleep(_BASE_BACKOFF_S * (2**attempt))
        log.error("callback %s dropped", label)
        return False
