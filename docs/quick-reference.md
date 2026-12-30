# Quick reference: how WhatsApp Radar works

WhatsApp Radar reads new messages from chosen WhatsApp chats (and optionally Gmail), decides which ones need action, and sends one digest to Telegram. It also runs two family checks on Google Calendar and traffic. It is read-only towards WhatsApp. Installing it: [start-here.md](start-here.md).

```
WhatsApp ─▶ Node sidecar ─▶ data/linked_device/ ─▶ scan job ─▶ SQLite ─▶ Telegram digest
                                                                  ▲
                                          tray ─▶ web app (:8455) ┘
```

## Processes

| Process | Started by | Does |
| --- | --- | --- |
| Tray (`scripts\launcher.py tray`) | `tray.bat` | owns the web app, keeps the sidecar alive, runs the Cloudflare tunnel when one is configured |
| Web app (`app.webapp.serve`) | the tray, which adopts one already listening; `scripts\webapp.bat` runs it alone | serves the phone PWA and its API; Run now starts CLI runs |
| Messaging sidecar (`node index.js` in `assets/sidecar/`) | the tray's supervisor, a live scan or resync that finds it stopped, Reconnect in Settings, or `npm start` | holds the WhatsApp linked-device session and writes chats and messages to a local buffer |
| Scan job (`scripts\launcher.py scan`) | App Launcher Jobs, Run now, or by hand | sync → keyword prefilter → classifier → digest → delivery, then advances each chat's cursor |
| Family checks (`calendar-scan`, `traffic-check`) | their own App Launcher jobs, the Family tab, or by hand | deterministic calendar and traffic alerts; no language model |

The scan is not a service: it runs once and exits. The three scheduled jobs are described in the [README](../README.md#home-stack-wiring-app-launcher).

## Ports

| Port | Serves | Notes |
| --- | --- | --- |
| 8455 | web app and API | HTTPS once a certificate exists, plain HTTP before that |
| 8000 | `local-llm-hub` (a separate app) | used by the `hub` classifier, summaries and transcription |

The sidecar listens on no port; it and the Python code meet through files in its buffer.

## Where state lives

| State | Location |
| --- | --- |
| Message database and `reprocess` backups | the app's own folder under the fleet runtime-data root, outside the checkout (`src/runtime_data.py`; `.\scripts\wr.bat status` prints the path). Overrides: `WR_DB_PATH`, `WHATSAPP_RADAR_DATA_DIR`, `FLEET_DATA_ROOT` |
| Usage log, update setting, module bundle | the same runtime-data folder |
| WhatsApp session | `auth/` |
| Google tokens | `auth/gmail/`, `auth/calendar/` |
| Google OAuth client | one shared file outside every repo ([google-access.md](google-access.md)) |
| Sidecar buffer, its log and process id | `data/linked_device/` |
| Calendar event backups | `data/calendar_backups/` |
| Settings | `config/default.json` (committed), overridden by `config/local.json`, overridden by the environment and `.env` |
| Web app secrets, Telegram pair, passkeys | `config/webapp_config.json`; the login password's hash is `config/app_password.json` |
| TLS certificate | `webapp/certificates/` |
| Run records and logs | `webapp/runs/`, `webapp/tray.log`, `webapp/webapp.log`, `webapp/cli.log` |

Everything above except `config/default.json` is git-ignored or outside the checkout. The database is outside git-derived backup, so it needs its own backup source.

## Restart matrix

The restart is `.\tray.bat --restart`: it stops this app's tray, frees port 8455 and starts both again. An agent uses `.\.venv\Scripts\python.exe -m src.restart_check restart --port 8455`, which also fails unless a new process serves the current commit.

| You changed | Restart |
| --- | --- |
| Python under `app/` or `src/` | the tray; the next CLI run picks it up by itself |
| Static files under `app/webapp/static/` | the tray, which restamps the asset hash and rebuilds the module bundle |
| `.env` | the tray; a running process keeps the values it first read |
| `config/local.json`, from the app or by hand | nothing for a CLI run or a family rule; the tray after changing the connector, database path or buffer path |
| `assets/sidecar/index.js` or its packages | the sidecar: stop its `node` process (id in `data/linked_device/sidecar.pid` when the app started it); the tray's supervisor starts a new one |
| TLS certificate or bearer token | the tray |
| Login password | nothing |

The build the running process serves: `GET /api/version` returns `git_sha`, `built_at` and `asset_hash`. Compare `git_sha` with `git rev-parse --short HEAD` before calling a change live.

## Go deeper

- [webapp.md](webapp.md): the app tab by tab, endpoints, logs, the HTTPS certificate.
- [scan-and-classification.md](scan-and-classification.md): the scan, preflight, the classifier and alert memory.
- [linked-device.md](linked-device.md): the sidecar, its buffer contract and the unofficial-library risk.
- [family-checks.md](family-checks.md): calendar, traffic and travel blocks.
- [manual.md](manual.md): the commands and troubleshooting.
- [layout.md](layout.md) and [architecture.mmd](architecture.mmd): where code goes and the module map.
