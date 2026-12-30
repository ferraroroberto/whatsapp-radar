# Bootstrapping — Stand WhatsApp Radar Up From Zero

> This guide covers WhatsApp, Telegram, the PWA, and App Launcher. For the optional read-only Gmail source, complete [`gmail-bootstrap.md`](gmail-bootstrap.md) after this base setup.

The short numbered path is [`start-here.md`](start-here.md). This is the complete cold-start runbook: take a fresh clone (or a brand-new machine) and bring the whole system online — a new WhatsApp linked device, a new Telegram bot, the admin PWA with phone access, and the App Launcher wiring. Follow it top to bottom and you end with a running radar delivering actionable digests to Telegram.

> **Privacy first.** Everything you pair, ingest, and store stays on this machine: git-ignored paths (`auth/`, `data/`, `config/webapp_config.json`) plus the message database itself, which resolves outside the checkout to the fleet runtime-data root (`C:\sqlite\<app slug>\` by default — see [quick-reference.md](quick-reference.md#where-state-lives)), and so is invisible to `git status` entirely. Never commit credentials, session state, chat names, phone numbers, or message exports. Run `git status --ignored` before any commit. The full rules live in [`CLAUDE.md`](../CLAUDE.md).

For day-to-day operation once this is done, see [`manual.md`](manual.md). For the connector's design and unofficial-library risk, see [`linked-device.md`](linked-device.md).

## What you are building

```
WhatsApp ──▶ Node sidecar (Baileys) ──▶ data/linked_device/*.ndjson ──▶ wr (Python core) ──▶ SQLite
                                                                              │
                                          classifier (stub | hub) ──┤
                                                                              ▼
                                                              Telegram digest (read-only, actionable-only)

           Admin PWA (FastAPI + vanilla JS, :8455) ──▶ Home · Activity · Inbox · Family
                         access: Tailscale TLS (default) · Cloudflare named tunnel (optional)
```

The connection is **read-only by construction** — no code path sends a WhatsApp message, reaction, or read receipt.

## 0 — Prerequisites

- **Python 3.11+** and **Node.js 18+** on the host (Windows is the reference platform).
- A **phone with WhatsApp** to pair as a linked device. Use any account you are authorised to (for personal use, a household member's phone, with their consent). The phone keeps working normally and keeps its own notifications.
- Optional but recommended: [local-llm-hub](../../local-llm-hub) running on `127.0.0.1:8000` for real LLM classification.
- For phone access: **Tailscale** installed (default path), and optionally **cloudflared** + a domain on Cloudflare (public path). `winget install Cloudflare.cloudflared`.

## 1 — Install the Python core

From the repo root:

```powershell
.\setup.bat                 # creates .venv, installs runtime + dev deps, generates PWA icons
```

`setup.bat` is the one-shot installer. If you prefer to do it by hand:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt
.\.venv\Scripts\python.exe scripts\gen_icons.py
```

Verify the offline path works with **no credentials and no network** (sanitized fixture connector + deterministic stub classifier):

```powershell
.\scripts\wr.bat ingest
.\scripts\wr.bat chats
.\scripts\wr.bat review --dry-run
```

You should see a deterministic digest. If this works, the core is sound and everything from here is about pointing it at real data.

## 2 — Provision a new WhatsApp linked device (the sidecar)

The Node sidecar speaks the WhatsApp Web protocol (Baileys) and writes everything it sees to a local buffer; the Python core only reads that buffer.

```powershell
cd assets\sidecar
npm install
npm start        # or: node index.js
```

On first run the sidecar prints a **QR code** in the terminal. On the phone you want to monitor:

**WhatsApp → Settings → Linked devices → Link a device → scan the QR.**

After pairing, the sidecar:

- persists the session under the ignored `auth/` directory — **you only pair once**;
- pulls recent history, then listens for live messages;
- writes the ignored buffer `data/linked_device/` (`chats.ndjson`, `messages.ndjson`, `status.json`);
- reconnects automatically on transient drops; it only needs re-pairing if you log the device out from the phone.

**Leave the sidecar running** — it is a long-running process, not a one-shot. (App Launcher keeps it supervised; see Step 7. You can also re-pair from the phone later via the QR in Settings → Sources → WhatsApp — see [`manual.md`](manual.md).)

## 3 — Point the core at the live connector

Copy `.env.example` to an ignored `.env` in the repo root and set the connector:

```
WR_CONNECTOR=linked_device
```

Confirm the link:

```powershell
.\scripts\wr.bat status
```

Expect a `Source:` line reading `whatsapp / linked_device (connected=True)`. *Not paired* or *stale* means the sidecar isn't running or isn't paired yet — revisit Step 2.

Then ingest and pick what to watch:

```powershell
.\scripts\wr.bat ingest                     # pull the buffer into SQLite (idempotent)
.\scripts\wr.bat chats --recent --limit 40  # most recently active first, with ids
.\scripts\wr.bat monitor 3                  # watch chat #3 (baselines its cursor to "now")
```

Marking a chat **monitored** baselines its cursor to the latest message, so the first review only classifies messages that arrive *after* you start — no backlog dump. You can also do all of this from the PWA's **Inbox** tab once the webapp is up (Step 5).

## 4 — Create a new Telegram bot

1. In Telegram, message **@BotFather**, send `/newbot`, follow the prompts. Copy the **bot token**.
2. Decide the destination chat (e.g. a chat shared with your partner). Add the bot to it if it's a group, or start a direct chat with the bot.
3. Get the **chat id**: send any message to the destination, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and read `chat.id` from the JSON.
4. Store the secrets. The canonical home is the gitignored `config/webapp_config.json` (`telegram_bot_token` / `telegram_chat_id`) — set them from the PWA's Settings → Alerts → Delivery (the header gear), or copy `config/webapp_config.sample.json` and edit. They can also be set as env in `.env` (which overrides the JSON):

   ```
   WR_NOTIFIER=telegram
   WR_TELEGRAM_BOT_TOKEN=123456:abcdef...
   WR_TELEGRAM_CHAT_ID=-1001234567890
   ```

Verify delivery end-to-end:

```powershell
.\scripts\wr.bat scan               # sync → classify the delta → deliver one digest if actionable
```

If nothing is actionable, no message is sent — that is correct. See [`manual.md`](manual.md) for the classifier choice (`stub` / `hub`) and tuning.

## 5 — Bring up the admin PWA + phone access (Tailscale)

The phone-first admin PWA (FastAPI + vanilla JS) runs on **:8455**. Set a password first (Settings → Security → Password, or `python -m src.password set`): until one is set the app listens on this PC only, and once it is the app opens to the phone over HTTPS on its own — see [Remote access and HTTPS](webapp.md#remote-access-and-https). A Tailscale-issued certificate, provisioned as described there, gives the phone a trusted padlock with no Proceed step.

```powershell
.\.venv\Scripts\python.exe scripts\gen_tailscale_cert.py  # provision HTTPS (one-time; auto-renews after)
.\.venv\Scripts\python.exe scripts\gen_token.py        # turn the bearer gate ON (loopback still bypasses)
.\.venv\Scripts\python.exe -m src.password set     # optional: add a memorable login password (prompts)
.\tray.bat                                             # adopt-or-spawn the webapp behind a tray icon (daily use)
```

- `gen_token.py` turns on the bearer gate; the tray bakes the token into the copied URL (`?token=…`). Open that URL once on the phone and it stashes the token in localStorage.
- Reach the PWA from the phone at `https://<machine>.<tailnet>.ts.net:8455` (on the tailnet).

### Enrol a WebAuthn passkey (Tailscale-only)

From the tray icon menu choose **🔐 Enroll device (5 min)** — it opens a one-time enrollment window. Complete the passkey ceremony **on a device reaching the webapp over Tailscale** (passkey ceremonies are Tailscale-only by design). Enrollment records the device as provisioning state only: the webapp has no passkey sign-in (assertion) ceremony and mints no token from a passkey, so an enrolled passkey does not unlock the PWA — use the bearer token or login password for that.

## 6 — (Optional) Public access via a Cloudflare named tunnel

This path is **dormant until you wire it** — the tray stays Tailscale-only until `webapp/cloudflared.yml` exists. One-time setup (needs `cloudflared` and a domain on Cloudflare):

```powershell
cloudflared tunnel login
cloudflared tunnel create <tunnel-name>          # prints a UUID, writes ~/.cloudflared/<UUID>.json
cloudflared tunnel route dns <tunnel-name> radar.<your-domain>
copy config\cloudflared.sample.yml webapp\cloudflared.yml
# then edit webapp\cloudflared.yml: fill in `tunnel:` (the UUID) and `hostname:`
```

Launch it with `scripts\webapp_tunnel_named.bat` (or just `tray.bat` — the tray adopts the same config). The public URL stays the same every launch. Cloudflare's edge provides the public TLS; the sample ingress points at the origin's HTTPS port with `noTLSVerify` (the origin cert is issued for the tailnet name, not the public hostname) — see `config/cloudflared.sample.yml`.

## 7 — Schedule the digest + add the launch surfaces (App Launcher)

WhatsApp Radar runs as part of the home stack through [App Launcher](../../app-launcher): three scheduled Jobs — the WhatsApp/Gmail digest, the family calendar-conflict summary, and the traffic-jam check — plus the admin PWA opened from the **Apps** tab. This wiring lives in App Launcher's gitignored runtime registries (`config/jobs.json`, `config/apps.json`) — machine-local state, not committed in this repo — so it must be recreated per box from App Launcher's UI (or its `POST`/`PUT`/`DELETE /api/jobs` API — the mechanism that actually re-syncs the Windows Task Scheduler entries; hand-editing `jobs.json` on disk does not). Adding the entries below is also what arms the Windows Task Scheduler entries.

### Jobs tab — scheduled digest, calendar sync, traffic check

All three jobs are named with a `family-radar-` prefix — two of the three are family checks, not WhatsApp, so a `whatsapp-radar-*` name would be misleading. App Launcher's executor points every job at this repo's `scripts\launcher.py`, so it resolves this repo's own `.venv`, runs with `cwd` + `PYTHONPATH` set to the repo root, and invokes `…\whatsapp-radar\.venv\Scripts\python.exe scripts\launcher.py <command>` — no PYTHONPATH juggling needed. <!-- term-app-exempt: this app's fixed identifier -->

From the Jobs tab's **+**, add:

| Job id | Command (`args`) | Schedule | Notes |
| --- | --- | --- | --- |
| `family-radar-scan` | `scan` | daily **18:00** (machine-local / Madrid time) | The WhatsApp/Gmail digest. |
| `family-radar-calendar-sync` | `calendar-scan` | daily **18:05** | The family calendar-conflict summary always sends one Telegram summary on a live scheduled run, and carries the travel-block sweep inside it. Deliberately its own job, not chained after the scan job — a dead WhatsApp sidecar must never suppress the family calendar summary. Arm it as generously as you like: `wr calendar-scan` self-skips in-process when the local hour is before `family.run_hour`, so the *effective* earliest run follows the config with no re-arm. Keep `family.run_hour` **below** this job's hour or the job will skip every day — with 18:05 here, the shipped default of 7 never gates. A skip logs one line and records no run row. |
| `family-radar-traffic-check` | `traffic-check` | every **5 minutes** | Armed well below the configured `traffic.cadence_min` (default 30, editable from the Family tab's Traffic checks → Check every); `wr traffic-check` self-skips in-process when the cadence hasn't elapsed, so a cadence edit takes effect immediately with no re-arm. A skip logs one line and records no run row. |

A live `scan` self-heals the sidecar when the device is still paired and **aborts loudly** (non-zero exit, run recorded failed, alert sent) if the source is dead, so a scheduled run can never report green while checking nothing. Change any cadence anytime in the Jobs tab; re-saving there re-syncs the schtasks entry (the traffic-check job's *effective* cadence is instead controlled from the Family tab, per above — its Task Scheduler entry itself should stay at the fixed 5-minute polling frequency). `wr resync` and `wr reprocess --confirm` can be registered the same way if you want them on a schedule.

### Apps tab — admin PWA

From an **Apps-tab scan** for the bats, add two rows, both named *WhatsApp Radar*:

- `whatsapp-radar-webapp` (`kind: webapp` → `scripts\webapp.bat`) — serves the PWA on `:8455`. <!-- term-app-exempt: this app's fixed identifier -->
- `whatsapp-radar-webapp-tunnel-named` (`kind: tunnel` → `scripts\webapp_tunnel_named.bat`) — the same PWA behind its persistent named Cloudflare URL (needs Step 6 wired first). <!-- term-app-exempt: this app's fixed identifier -->

Tapping either from the phone spawns the matching bat. For daily use prefer this repo's own `tray.bat` (adopt-or-spawn behind a tray icon); the Apps-tab rows are for launching from the phone when the tray isn't already up.

Phone access itself (Tailscale, optional Cloudflare named tunnel) is Steps 5–6 above; the rotation/expiry schedule for tokens is in **Recurring maintenance** below.

## 8 — Verify the system is live

```powershell
.\scripts\wr.bat status                                  # connector connected
.\scripts\wr.bat scan --dry-run                          # replay stored messages, no delivery, no cursor advance
# open the PWA on the phone → Home's glance card shows channels/messages/scans; Settings → Sources shows a green health dot
```

Build confirmation: `GET /api/version` returns `{git_sha, built_at, asset_hash}` — after a restart the `git_sha` should match `HEAD`.

## Recurring maintenance

| What | When | How |
| --- | --- | --- |
| Bearer token / login password | On suspected compromise only | `scripts\gen_token.py` / `python -m src.password set` |
| Telegram bot token | On leak only | Re-issue via BotFather, update `config\webapp_config.json` (or `WR_TELEGRAM_*`) |
| Sidecar re-pair | Only after a phone-side logout | Delete `auth/`, re-run the sidecar, scan the QR (or re-pair from Settings → Sources → WhatsApp) |
| Baileys (sidecar) updates | Occasionally — it tracks an unofficial protocol | `cd assets/sidecar && npm update`; the buffer contract isolates churn to `assets/sidecar/index.js` |

See [`manual.md`](manual.md) for routine operation and troubleshooting, and [`linked-device.md`](linked-device.md) for the connector design and unofficial-library risk.
