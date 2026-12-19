"""`coworker-server` entrypoint."""

from __future__ import annotations

import logging
import os

import uvicorn

from .app import create_app
from .config import get_settings

log = logging.getLogger("coworker")
_MIN_SECRET_LEN = 16


def main() -> None:
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = get_settings()
    if not settings.auth_configured:
        log.error("WORKER_SECRET is not set; refusing to start")
        raise SystemExit(2)
    if len(settings.worker_secret.strip()) < _MIN_SECRET_LEN:
        log.error("WORKER_SECRET must be at least %d characters; refusing to start", _MIN_SECRET_LEN)
        raise SystemExit(2)
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, log_level=level.lower())


if __name__ == "__main__":
    main()
