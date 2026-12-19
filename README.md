# Meeting Buddy Co-Worker

A live co-worker bot for [Meeting Buddy](https://github.com/nicolasschrader/meeting-buddy). It joins a
Google Meet call as a muted guest, listens to the meeting, picks up tasks ("put these numbers in a
spreadsheet", "write up a spec"), works on its own Linux desktop and can share that desktop into the call.
Agent work runs on [Freefall](https://github.com/walidboulanouar/freefall).

*Kurz auf Deutsch:* Ein Docker-Container mit eigenem Linux-Desktop, der als stummgeschalteter Gast in
Google Meet sitzt, zuhört, Aufgaben übernimmt und seinen Bildschirm teilen kann. Logins und CAPTCHAs
erledigt immer ein Mensch über noVNC.

## Architecture

```
Meeting Buddy server ──HTTP (Bearer WORKER_SECRET)──►  coworker-server :8790  (FastAPI)
        ▲                                               │
        └──── callbacks /events, /artifacts ◄───────────┤ SessionManager (one live session)
              (Bearer callbackToken)                    ├─ PlaywrightMeetDriver → Chromium (Meet tab)
                                                        └─ Freefall engine → desktop actions (Safety Gate)

Container desktop:  Xvfb :99 (1280x800) + fluxbox · LibreOffice · PulseAudio
Human access:       x11vnc (localhost:5900) → websockify/noVNC :6080
State:              /data (Chromium profile in /data/profile survives restarts)
```

| Module | Role |
|---|---|
| `coworker/app.py` | HTTP contract, bearer auth, error mapping |
| `coworker/session.py` | Session lifecycle, status derivation, `MeetDriver` / `CoworkerEngine` protocols |
| `coworker/meet_driver.py` | `PlaywrightMeetDriver`: muted join, login gate, admit detection, screen share, screenshots |
| `coworker/approvals.py` | Safety Gate bridge: one pending approval, anything but "approve" denies |
| `coworker/callbacks.py` | Ordered callback delivery to Meeting Buddy |

### Audio routing (PulseAudio)

```
 Meet call audio ──► Chromium ──PULSE_SINK──► meet_sink ──► meet_sink.monitor ──► Freefall STT
                                                              (default source)

 silent_mic (null sink, nothing plays into it) ──► silent_mic.monitor ──PULSE_SOURCE──► Chromium "mic"
```

- Chromium sends the meeting's audio only to `meet_sink`. Its monitor is the default source, so speech
  recognition hears the meeting.
- Chromium's microphone is pinned to `silent_mic.monitor`, which carries silence only. In practice
  Chromium leaves PulseAudio monitor sources out of its device list, so it sees no microphone at all:
  `enumerateDevices()` lists only audio outputs and `getUserMedia({audio: true})` fails with
  `NotFoundError`. It therefore cannot capture `meet_sink.monitor` either. Measured in the container
  with Playwright Chromium 1260 on arm64.
- The driver also turns mic and camera off in Meet before joining, and checks once more that both are
  off right before it clicks Join. If either toggle still reads "on", it refuses to join
  (`MuteVerificationError`).

Check inside a running container that Chromium's audio lands in `meet_sink` (sink `1`) and that Chromium
records nothing:

```bash
docker compose exec coworker pactl list sink-inputs | grep -E 'Sink:|application.name'
docker compose exec coworker pactl list source-outputs | grep -E 'Source:|application.name'
```

## Security rules

- **No CAPTCHA or login automation, ever.** When the Meet tab shows a Google sign-in page
  (`accounts.google.com`), a reCAPTCHA, `google.com/sorry`, a "Verify it's you" / "Bestätigen Sie, dass
  Sie es sind" challenge or similar, the driver reports `needs_login` and stops clicking and typing. It
  then only reads the page URL and DOM until a human has signed in through noVNC. After
  `NEEDS_LOGIN_TIMEOUT_S` (30 min) the session ends with `needs_login_timeout`.
- **Muted join only** (see above).
- **Safety Gate:** risky Freefall actions wait for an explicit human approval (below).
- noVNC refuses to start unless `VNC_PASSWORD` is set. An explicitly empty value runs it without a
  password, which hands the signed-in browser to anyone who can reach port 6080.
- No OpenAPI or docs endpoints. Validation errors never echo request bodies, because they carry tokens.

## Login handoff via noVNC

1. Meeting Buddy starts a session. Its `previewUrl` is `NOVNC_PUBLIC_URL`.
2. If Meet asks for sign-in or verification, the status becomes `needs_login` and Meeting Buddy shows the
   preview link.
3. A human opens the link, enters `VNC_PASSWORD` and signs in to Google in the container's Chromium.
4. The driver sees the Meet page again, reports `joining` and continues. It reopens the meeting URL if
   Google landed on the Meet home page.

The session lives in `/data/profile`, so later sessions usually skip the login.

## Safety Gate approval flow

1. Freefall wants to perform a risky action and calls `request_approval(action, reason, risk)`.
2. The session status becomes `awaiting_approval` and Meeting Buddy receives an `approval_requested`
   event carrying `pendingApproval {id, action, reason, risk, requestedAt}`.
3. A user decides: `POST /sessions/:id/approvals/:approvalId {"decision": "approve"|"deny", "reason"?}`.
4. Only `approve` lets the action run. Denial, timeout (`APPROVAL_TIMEOUT_S`, default 600 s), session stop
   and errors all count as denial. An `approval_resolved` event clears `pendingApproval`.

## HTTP API

All routes except `GET /healthz` require `Authorization: Bearer <WORKER_SECRET>`. Errors look like
`{"error": "<code>", "message": "..."}`.

| Method & path | Body | Success |
|---|---|---|
| `GET /healthz` | – | `200 {ok: true, engine: "freefall", activeSessions}` |
| `POST /sessions` | `{sessionId, meetingId, meetUrl, displayName?, title?, language?, callbackUrl, callbackToken, mcpServerUrl?, patToken?}` | `202 {sessionId, status, previewUrl}` |
| `GET /sessions/:id` | – | `200 {sessionId, status, screenSharing, paused, previewUrl, pendingApproval}` |
| `GET /sessions/:id/screenshot?source=desktop\|page` | – | `200 image/png` |
| `POST /sessions/:id/transcript` | `{chunks: [{text, speaker?, tsMs?}]}` (1–500, text ≤ 20 000) | `202 {accepted}` |
| `POST /sessions/:id/command` | `{text}` (1–4000) | `202 {accepted: true}` |
| `POST /sessions/:id/screen-share` | `{enabled}` | `200 {screenSharing}` |
| `POST /sessions/:id/pause` | – | `200 {paused: true, status: "paused"}` |
| `POST /sessions/:id/resume` | – | `200 {paused: false, status: "in_meeting"\|"working"}` |
| `POST /sessions/:id/approvals/:approvalId` | `{decision: "approve"\|"deny", reason?}` | `200 {approvalId, decision}` |
| `POST /sessions/:id/stop` | – | `200 {status: "left"}` (idempotent) |

- `sessionId`: 1–128 characters of `[A-Za-z0-9_.:-]`. `meetUrl`: only `https://meet.google.com/<path>`.
- **Status values:** `joining`, `awaiting_admit`, `needs_login`, `in_meeting`, `working`,
  `awaiting_approval`, `paused`, `left`, `error` (the last two are final).
- **Error codes:** `401 unauthorized`, `404 session_not_found` / `approval_not_found`,
  `409 session_exists` / `invalid_state`, `422 invalid_request`, `429 worker_busy` (one session per
  worker), `502 screen_share_failed` / `screenshot_failed` / `engine_error`,
  `503 driver_unavailable` / `worker_secret_not_configured`.

### Callbacks to Meeting Buddy

The worker POSTs with `Authorization: Bearer <callbackToken>`, in order, with retries:

- `<callbackUrl>/events`: `{sessionId, meetingId, status?, screenSharing?, previewUrl?, pendingApproval?,
  event: {id, ts, type, message, meta?}}`. Only changed fields are sent, and `pendingApproval: null`
  clears the pending approval. Event types include `session_joining`, `needs_login`, `awaiting_admit`,
  `joined`, `task_started`, `task_finished`, `approval_requested`, `approval_resolved`,
  `screen_share_changed`, `paused`, `resumed`, `command_received`, `meeting_left`, `session_left`,
  `join_failed`, `needs_login_timeout`, `driver_error`.
- `<callbackUrl>/artifacts`: `{sessionId, meetingId, kind, title, filename, mimeType, sizeBytes,
  contentBase64}`.

## Quickstart (standalone Docker)

```bash
cp .env.example .env        # set WORKER_SECRET, VNC_PASSWORD, provider keys
docker compose up -d --build
curl http://localhost:8790/healthz
open "http://localhost:6080/vnc.html"   # watch the desktop / sign in to Google once
```

Start a session:

```bash
curl -X POST http://localhost:8790/sessions \
  -H "Authorization: Bearer $WORKER_SECRET" -H 'content-type: application/json' \
  -d '{"sessionId":"demo-1","meetingId":"m1","meetUrl":"https://meet.google.com/abc-defg-hij",
       "displayName":"Co-Worker","callbackUrl":"https://example.test/cb","callbackToken":"t"}'
```

For API tests without a browser, set `COWORKER_FAKE_DRIVER=1`. It replaces only the Google Meet
browser driver; the real Freefall engine still runs. To keep the engine off any LLM and off the
desktop, also leave `FREEFALL_PROVIDER=fake:demo` (Freefall's scripted dry-run provider).

The image builds for amd64 and arm64 (`python:3.12-slim-bookworm`; Playwright installs its own Chromium).

## Integration with `meeting-buddy/server`

Set these in the Meeting Buddy server environment:

| Variable | Value |
|---|---|
| `COWORKER_WORKER_URL` | Base URL of this worker, e.g. `http://coworker:8790` |
| `COWORKER_WORKER_SECRET` | Same value as `WORKER_SECRET` here |
| `COWORKER_PUBLIC_VNC_URL` | noVNC URL users can open, e.g. `http://localhost:6080/vnc.html` |
| `COWORKER_CALLBACK_URL` | Public base URL of the Meeting Buddy server (defaults to `PUBLIC_URL`) |

The server sends `callbackUrl = <COWORKER_CALLBACK_URL>/v1/coworker/internal/sessions/:id` and a
per-session `callbackToken`. To run both in one compose project, put them on a shared network and use
the service name in `COWORKER_WORKER_URL`.

## Configuration

See [`.env.example`](.env.example) for every variable. The main ones:

| Variable | Default | Purpose |
|---|---|---|
| `WORKER_SECRET` | – (required, ≥ 16 chars) | Bearer token for the control API |
| `PORT` | `8790` | Control API port |
| `NOVNC_PUBLIC_URL` | – | `previewUrl` handed to Meeting Buddy |
| `VNC_PASSWORD` | – (required, may be empty) | noVNC password (8 characters used) |
| `FREEFALL_PROVIDER` | `fake:demo` | Planner model, `vendor:model` |
| `FREEFALL_DECIDER` | `local` | Fast decision model |
| `FREEFALL_STT` | `off` | Speech-to-text backend |
| `FREEFALL_STT_LANGUAGE` | `de` | STT language (ISO 639-1) |
| `FREEFALL_DRY_RUN` | `false` | Plan without acting |
| `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY` | – | Provider keys |
| `COWORKER_FAKE_DRIVER` | `0` | Fake Meet browser driver only; the Freefall engine stays real |
| `NEEDS_LOGIN_TIMEOUT_S` | `1800` | Max time in `needs_login` |
| `APPROVAL_TIMEOUT_S` | `600` | Max time an approval waits |
| `COWORKER_CAPTURE_SOURCE` | `Entire screen` | Screen-share picker source Chromium auto-selects |

## Known limitations

- Meet labels are matched in English and German. The German strings have not yet been checked against
  the live Meet UI.
- Google may refuse sign-in in an automated browser ("This browser or app may not be secure"). The driver
  treats this as a login gate and does not work around it.
- Freefall's Python package has no Linux actuator. Desktop actions go through this worker's own X11
  executor, with Freefall as the planner, decider and Safety Gate.

## License and attribution

MIT, see [LICENSE](LICENSE).

Built on [Freefall](https://github.com/walidboulanouar/freefall) (MIT License, © its authors),
pinned to commit `67d375713405aab12cea4bc5eadab121d822af71`. Freefall is installed as a dependency and
is not vendored. Its copyright and license notice apply to its code.
