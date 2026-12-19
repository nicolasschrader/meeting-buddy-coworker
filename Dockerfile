# syntax=docker/dockerfile:1
# Meeting Buddy Co-Worker: a Linux desktop (Xvfb + fluxbox) with Chromium, LibreOffice and
# PulseAudio, viewable through noVNC on :6080, driven by the FastAPI control server on :8790.
# Python 3.12: Playwright and Freefall (requires >=3.11; its local-stt extra needs 3.12/3.13)
# ship wheels for it on both amd64 and arm64.
FROM python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

RUN apt-get update && apt-get install -y --no-install-recommends \
      tini procps x11-utils \
      xvfb fluxbox x11vnc novnc websockify \
      pulseaudio pulseaudio-utils \
      libreoffice \
      xdotool xclip scrot xdg-utils \
      libportaudio2 \
      libatomic1 \
      fonts-dejavu-core fonts-liberation \
      curl git ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Dependencies first (cached across code changes). Freefall pins exact versions of shared deps
# (httpx, pydantic, mcp, pillow, ...), so it is resolved together with our package.
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install \
      "freefall[voice] @ git+https://github.com/walidboulanouar/freefall.git@67d375713405aab12cea4bc5eadab121d822af71" \
      .
# Chromium version-matched to the installed Playwright, plus its system libraries
# (libatomic1 above: Playwright's bundled node needs it on arm64).
RUN playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 --shell /bin/bash coworker \
 && mkdir -p /data/profile /data/work /home/coworker/.fluxbox \
 && chown -R coworker:coworker /data /home/coworker

COPY --chown=coworker:coworker docker/fluxbox-init /home/coworker/.fluxbox/init
# No COPY --chmod: the legacy builder (no buildx) lacks it.
COPY docker/entrypoint.sh /app/docker/entrypoint.sh
RUN chmod 0755 /app/docker/entrypoint.sh

ENV PORT=8790 \
    DISPLAY=:99 \
    SCREEN_GEOMETRY=1280x800x24 \
    COWORKER_DATA_DIR=/data \
    COWORKER_PROFILE_DIR=/data/profile \
    XDG_RUNTIME_DIR=/tmp/runtime-coworker

USER coworker
VOLUME ["/data"]
EXPOSE 8790 6080
HEALTHCHECK --interval=15s --timeout=3s --start-period=40s --retries=5 \
  CMD curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null || exit 1

# tini reaps the desktop daemons and forwards SIGTERM to coworker-server, which the entrypoint execs.
ENTRYPOINT ["/usr/bin/tini", "--", "/app/docker/entrypoint.sh"]
