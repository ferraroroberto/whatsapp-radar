# Start here: install and run WhatsApp Radar

This page takes WhatsApp Radar from a fresh clone to a running app, one step at a time. Each step has a command, a check that it worked, and what to do if it did not. Commands are PowerShell, run from the repository root. How the app works once it runs: [quick-reference.md](quick-reference.md). The deeper first-run reference, with the reasons behind each step: [bootstrapping.md](bootstrapping.md).

Steps 1 to 3 need no account and no credentials. Steps marked **(human)** need the owner's phone, accounts or secrets.

## 1. Check the prerequisites

You need Windows, `git`, Python 3.11 or newer and Node.js 18 or newer, all on `PATH`.

```powershell
git --version; & (Get-Command python).Source --version; node --version
```

- **Check:** each prints a version; Python is 3.11 or newer and Node is 18 or newer.
- **If it fails:** install the missing tool, open a new terminal and run the check again.

## 2. Clone and set up

Take the repository URL from the repository page's **Code** button.

```powershell
git clone <repository-url> whatsapp-radar; cd whatsapp-radar; .\setup.bat
```

- **Check:** the run ends with `Setup complete.` It creates `.venv`, installs the Python packages and generates the PWA icons. A line saying the icons are skipped is fine: they are committed.
- **If it fails:** the output stops at the failing stage (`[1/3]` to `[3/3]`). Fix what it names and run `.\setup.bat` again.

## 3. Try it offline

The sample connector and the keyword-only classifier run with no network. `WR_DB_PATH` keeps the sample chats in a throwaway database, out of the real one.

```powershell
$env:WR_DB_PATH = "data\trial.sqlite3"; .\scripts\wr.bat ingest; .\scripts\wr.bat monitor 1; .\scripts\wr.bat review --dry-run; Remove-Item Env:WR_DB_PATH
```

- **Check:** the output shows `Ingested 3 chats`, `Chat 1 set to monitored` and a line starting `✓ done`.
- **If it fails:** `.venv missing` or a Python import error means step 2 did not finish; run it again.

## 4. Point it at your WhatsApp

Create `.env` from the sample, then set `WR_CONNECTOR=linked_device` in it. A value set in `.env` wins over what the app's Settings page saves; delete the line for a key you want to manage from Settings.

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }; notepad .env
```

- **Check:** `.\scripts\wr.bat status` shows `whatsapp / linked_device`. Before step 6 it also shows `sidecar not started`, which is expected.
- **If it fails:** `whatsapp / fixture` means the line was not saved as `WR_CONNECTOR=linked_device`, or the shell already has a `WR_CONNECTOR` variable.

## 5. Install the WhatsApp sidecar

```powershell
npm install --prefix src\sidecar
```

- **Check:** the command exits without an error and `Test-Path src\sidecar\node_modules\@whiskeysockets\baileys` prints `True`.
- **If it fails:** check `node --version` (18 or newer) and the network, then run it again.

## 6. Link the account (human)

This pairs a read-only linked device by QR code. The unofficial-library risk is described in [linked-device.md](linked-device.md); read it first. Use only an account whose owner agrees.

```powershell
npm start --prefix src\sidecar
```

On the phone: **WhatsApp → Settings → Linked devices → Link a device**, then scan the QR from the terminal. Leave this terminal running until step 8.

- **Check:** in a second terminal, `.\scripts\wr.bat status` shows `connected=True` and `connected — receiving live updates`.
- **If it fails:** `not paired` means the QR was not scanned in time; scan the current one. `heartbeat stale` means the sidecar stopped; start it again. More cases: [manual.md](manual.md#troubleshooting).

## 7. Choose the chats to watch

List the chats, then mark each one to watch by its id (`.\scripts\wr.bat monitor <id>`). Only messages that arrive after that are reviewed.

```powershell
.\scripts\wr.bat ingest; .\scripts\wr.bat chats --recent --limit 40
```

- **Check:** your chats are listed with ids, and after `monitor`, `.\scripts\wr.bat status` counts them as monitored.
- **If it fails:** no chats means history has not arrived yet; wait a minute and run `ingest` again.

## 8. Start the app

Press Ctrl+C in the sidecar's terminal first: the tray starts the sidecar itself and keeps it running.

```powershell
.\tray.bat
```

- **Check:** a tray icon named Family Radar appears and `curl.exe -s http://127.0.0.1:8455/healthz` answers `"ok":true`. Open `http://127.0.0.1:8455` in a browser on this PC. After a few minutes `.\scripts\wr.bat status` shows `connected=True` again.
- **If it fails:** read `webapp\tray.log` and `webapp\webapp.log`. If something already listens on port 8455, the tray adopts it instead of starting its own.

## 9. Add the Telegram alerts (human)

Create a bot with **@BotFather** and find the destination chat id ([bootstrapping.md, step 4](bootstrapping.md#4--create-a-new-telegram-bot)). In `.env` set `WR_NOTIFIER=telegram`, `WR_TELEGRAM_BOT_TOKEN` and `WR_TELEGRAM_CHAT_ID`, then restart so the running app reads them.

```powershell
notepad .env; .\tray.bat --restart
```

- **Check:** `.\scripts\wr.bat scan` exits 0 and its last line reports `notification_status` as `sent`, or as `none` when no new message needs attention.
- **If it fails:** `failed` means a wrong token or chat id, or no network; fix it and run `.\scripts\wr.bat notify`. `--restart` needs the shared tray helper from `fleet-config`; without it, choose **Quit** in the tray menu and run `.\tray.bat`.

## 10. Optional: judge messages with a language model

Needs `local-llm-hub` running on this PC. Set `WR_CLASSIFIER=hub` in `.env`, then restart as in step 9.

```powershell
curl.exe -s http://127.0.0.1:8000/v1/models
```

- **Check:** the command lists models, and `.\scripts\wr.bat status` shows `Classifier: hub`.
- **If it fails:** start the hub. Without it, keep `WR_CLASSIFIER=stub`; a `hub` run that cannot reach the model fails and holds its place rather than skipping messages.

## 11. Optional: phone access over HTTPS (human)

Needs Tailscale on the PC and the phone, with **DNS → HTTPS Certificates** enabled in the Tailscale admin console. These three commands issue the certificate, turn the bearer token on and set a login password.

```powershell
.\.venv\Scripts\python.exe scripts\gen_tailscale_cert.py; .\.venv\Scripts\python.exe scripts\gen_token.py; .\.venv\Scripts\python.exe -m src.password set
```

Restart as in step 9. Then use **Copy Tailscale URL** in the tray menu and open that URL on the phone.

- **Check:** `curl.exe -sk https://127.0.0.1:8455/healthz` answers `"ok":true`, and the phone opens the app with a trusted padlock.
- **If it fails:** the certificate script prints what is missing. Details: [webapp.md](webapp.md#https-certificate-tailscale).

## 12. Optional: Gmail and Google Calendar (human)

First create the shared OAuth client and settings as in [gmail-bootstrap.md](gmail-bootstrap.md) and [calendar-bootstrap.md](calendar-bootstrap.md). The command opens a Google sign-in page for each grant.

```powershell
.\.venv\Scripts\python.exe -m scripts.google_consent
```

- **Check:** in the app, Settings → Google reads `Connected` for each grant you use.
- **If it fails:** the run stops at the first refused grant; see [google-access.md](google-access.md#consent-once).

## 13. Optional: schedule the scan

The scheduled jobs live in App Launcher; add them as in [bootstrapping.md, step 7](bootstrapping.md#7--schedule-the-digest--add-the-launch-surfaces-app-launcher). First run the job's own command without delivering anything.

```powershell
.\.venv\Scripts\python.exe scripts\launcher.py scan --dry-run
```

- **Check:** it exits 0 and ends with a line starting `__WR_RESULT__` that contains `"ok": true`.
- **If it fails:** read the error above that line, or `webapp\cli.log`.

## Next

- How the app works behind the screens: [quick-reference.md](quick-reference.md).
- Day-to-day operation and troubleshooting: [manual.md](manual.md).

## For an agent

Work the steps in order and run each success check before the next one. Steps 10 to 13 are optional: ask which the owner wants.

Stop and ask the owner at every **human** step:

- **Step 6:** linking the messaging account (QR pairing on their phone).
- **Step 9:** creating the Telegram bot and typing `WR_TELEGRAM_BOT_TOKEN` and `WR_TELEGRAM_CHAT_ID`.
- **Step 11:** the Tailscale sign-in and admin console setting, the bearer token (`gen_token.py` prints it), the login password and the phone.
- **Step 12:** the Google Cloud project and the Google sign-in.
- **Every secret in `.env`**, including `WR_TRAFFIC_API_KEY` (or `GOOGLE_MAPS_API_KEY`) and `WR_TASK_OS_TOKEN` when those features are on.

An agent may set the non-secret `.env` lines (`WR_CONNECTOR`, `WR_NOTIFIER`, `WR_CLASSIFIER`). Never invent a secret, never write a value into `.env` that the owner has not given, never print the contents of `.env`, `auth\` or `config\webapp_config.json`, and never delete a file to get past a failed step.
