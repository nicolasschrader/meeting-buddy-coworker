#!/usr/bin/env bash
# Boot order: Xvfb -> fluxbox -> PulseAudio virtual devices -> x11vnc + noVNC -> coworker-server.
set -euo pipefail

log() { echo "[entrypoint] $*" >&2; }

: "${WORKER_SECRET:?WORKER_SECRET must be set}"
# Fail closed: noVNC controls a browser that may hold a signed-in Google profile.
if [[ -z "${VNC_PASSWORD+x}" ]]; then
  log "VNC_PASSWORD is not set. Set a password, or set VNC_PASSWORD= (empty) to run noVNC without one."
  exit 1
fi

export DISPLAY="${DISPLAY:-:99}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/runtime-$(id -un)}"
SCREEN_GEOMETRY="${SCREEN_GEOMETRY:-1280x800x24}"
PROFILE_DIR="${COWORKER_PROFILE_DIR:-/data/profile}"
WORK_DIR="${COWORKER_WORK_DIR:-${COWORKER_DATA_DIR:-/data}/work}"
DISPLAY_NUM="${DISPLAY#:}"

mkdir -p "$XDG_RUNTIME_DIR" "$PROFILE_DIR" "$WORK_DIR"
chmod 700 "$XDG_RUNTIME_DIR"

# A container restart leaves stale X and Chromium locks behind; both refuse to start on them.
rm -f "/tmp/.X${DISPLAY_NUM}-lock" "/tmp/.X11-unix/X${DISPLAY_NUM}"
rm -f "$PROFILE_DIR/SingletonLock" "$PROFILE_DIR/SingletonSocket" "$PROFILE_DIR/SingletonCookie"

# 1. X server
log "Xvfb $DISPLAY ($SCREEN_GEOMETRY)"
Xvfb "$DISPLAY" -screen 0 "$SCREEN_GEOMETRY" -ac +extension RANDR -nolisten tcp >/tmp/xvfb.log 2>&1 &
for _ in $(seq 1 100); do
  [[ -S "/tmp/.X11-unix/X${DISPLAY_NUM}" ]] && xdpyinfo -display "$DISPLAY" >/dev/null 2>&1 && break
  sleep 0.1
done
xdpyinfo -display "$DISPLAY" >/dev/null 2>&1 || { log "Xvfb did not start"; cat /tmp/xvfb.log >&2; exit 1; }

# 2. Window manager
fluxbox >/tmp/fluxbox.log 2>&1 &

# 3. Audio routing
#    Chromium plays the meeting into meet_sink (PULSE_SINK); meet_sink.monitor is the default
#    source, so Freefall STT records the meeting. Chromium's mic is silent_mic.monitor
#    (PULSE_SOURCE), a sink nothing ever plays into, so it only ever carries silence.
log "PulseAudio virtual devices"
pulseaudio --daemonize=yes --exit-idle-time=-1 --disallow-exit --log-target=stderr
for _ in $(seq 1 50); do pactl info >/dev/null 2>&1 && break; sleep 0.1; done
pactl info >/dev/null 2>&1 || { log "PulseAudio did not start"; exit 1; }
pactl load-module module-null-sink sink_name=meet_sink sink_properties=device.description=MeetAudio >/dev/null
pactl load-module module-null-sink sink_name=silent_mic sink_properties=device.description=SilentMic >/dev/null
pactl set-default-sink meet_sink
pactl set-default-source meet_sink.monitor

# 4. Remote desktop for the human login handoff
log "x11vnc + noVNC on :6080"
VNC_ARGS=(-display "$DISPLAY" -forever -shared -rfbport 5900 -localhost -quiet -noxdamage)
if [[ -n "$VNC_PASSWORD" ]]; then
  mkdir -p "$HOME/.vnc"
  x11vnc -storepasswd "$VNC_PASSWORD" "$HOME/.vnc/passwd" >/dev/null 2>&1
  VNC_ARGS+=(-rfbauth "$HOME/.vnc/passwd")
else
  log "WARNING: VNC_PASSWORD is empty; anyone reaching :6080 controls the browser"
  VNC_ARGS+=(-nopw)
fi
x11vnc "${VNC_ARGS[@]}" >/tmp/x11vnc.log 2>&1 &
websockify --web=/usr/share/novnc 6080 localhost:5900 >/tmp/websockify.log 2>&1 &

# 5. Control server. exec: it becomes tini's child and receives SIGTERM directly.
log "coworker-server on :${PORT:-8790}"
exec coworker-server
