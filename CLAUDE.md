# Project Instructions

`AGENTS.md` points here, so every coding agent reads this same instruction set.
## This Repository

WhatsApp Radar classifies new WhatsApp chat messages and surfaces only actionable items through a separate notification channel. **Treat it as a sensitive-data project even though the repository is public.**

Fleet standard layout (as in `~/.fleet/root/app-launcher`): UI in `app/`, logic in `src/`, committed config in `config/`, docs in `docs/`, the read-only Node/Baileys connector in `assets/sidecar/`. Runs from a checkout, never installed.

Folder by folder, and where new code goes: [`docs/layout.md`](docs/layout.md); the internal structure as a diagram: [`docs/architecture.mmd`](docs/architecture.mmd). In short: the argparse CLI is `app/cli/main.py`, the FastAPI admin PWA `app/webapp/`, the pystray tray `app/tray/`; the connector, store, classifier and notifiers live in `src/`; the Node/Baileys connector is `assets/sidecar/` (own `package.json`, not Python). `src/family/travel_blocks_write.py` is the only path that deletes from calendars; `src/analysis/reminders.py` is the insert-only writer.

CLI entry points: `python scripts/launcher.py <command>`, `python -m app.cli.main <command>`, or `scripts\wr.bat <command>`.

Update `docs/architecture.mmd` in the same PR as any material structural change (connector added, pipeline stage moved, router split); it is hand-authored, so `scripts/verify-before-ship.ps1` does not check it.
### Admin webapp & tray

- FastAPI + vanilla JS on port **8455** (mirrors App Launcher — deliberately not Streamlit, #8); no second service port. `tray.bat` adopt-or-spawns it; `scripts\webapp.bat` runs it standalone. Four tabs (named under **UX surface** below; follow-ups are Telegram-only), plus the full Settings page (vendored settings-group) from every pane's gear. Family and Settings rows open sheets built on `static/shared/edit-sheet.js` that save on Done; endpoint lists in `docs/webapp.md`.
- Auth: bearer token (loopback bypasses), optional login password, WebAuthn passkey enrollment (Tailscale-only; provisioning state, no passkey sign-in, #353), dormant Cloudflare scaffolding. **Where it listens is the vendored `src/remote_bind.py`'s call, never this app's** (`app/webapp/manager.py::resolve_app_bind` feeds it; the tray and `scripts\webapp.bat` both spawn through there): `remote_access` is on unless `webapp_config.json` turns it off, and with a password **and** token set the app serves every interface over HTTPS (the tailnet certificate when `webapp/certificates/` holds one, else a self-signed leaf the rule makes there; the browser's Proceed is expected), otherwise loopback over HTTP with Settings → Security → Phone access saying so. The child learns its state from `WR_BIND_STATE`; `GET /api/remote-access` reads it.
- Secrets + passkey state (bearer token, login password, Telegram token/chat id, passkeys) live in gitignored `config/webapp_config.json`; the Telegram pair resolves `WR_TELEGRAM_*` env, then `webapp_config.json`, then `config/local.json`/`default.json`. Non-secret `enabled`/`port`/`remote_access` also live in `webapp_config.json` (defaults in `src/web/webapp_config.py`).
- **Safe restart (never blanket-kill python):** restart with `.\.venv\Scripts\python.exe -m src.restart_check restart --port 8455` (`./.venv/Scripts/python.exe` in Git Bash; same in every shell; run it in the foreground). It runs this checkout's `tray.bat --restart` by absolute path and exits non-zero unless a different process serves `HEAD`. Never type the bare `tray.bat --restart`: it is not found from any shell here (by hand only `.\tray.bat` in PowerShell, `./tray.bat` in Git Bash), and Git Bash `cmd.exe /c "tray.bat --restart"` exits 0 having restarted nothing. The tray and the bat reclaim **only** the `:8455` PID scoped to this repo's `.venv` — never a blanket `pythonw`/`python` kill (would take down sister apps). By hand: find the owner with `Get-NetTCPConnection -LocalPort 8455`, stop that PID, relaunch via `tray.bat`.
- **Build confirmation:** `GET /api/version` returns `{git_sha, built_at, asset_hash}` — after a restart `git_sha` should match `HEAD` and `asset_hash` should change when static assets did.
## Layout & Imports

- `src/` is the logic package; `app/` holds UI surfaces. Import with absolute paths — `from src.config import load_config`, `from src.db import store`. Do **not** reintroduce an installable package or a `whatsapp_radar.` namespace.
- `src/google_oauth/` is vendored from project-scaffolding and never edited here; this app's grants, token paths and client builders are in `src/google_access.py` (`docs/google-access.md`).
- Subpackage `__init__.py` files may re-export their own submodules with relative `from .x` imports; everything else (cross-subpackage and `app/` → `src/`) uses `from src.…`.
- Bundled assets (`db/schema.sql`, `assets/prompts/*`, `tests/fixtures/*.json`) resolve by path relative to `__file__`, never via `importlib.resources` package-data.
- Out-of-tree script importing `src.*`/`app.*` → the global PYTHONPATH gotcha; prefer `-m <module>` from the repo root.
## Hard Privacy Rules

- Never commit real WhatsApp auth state, session credentials, QR codes, message databases, message exports, chat names, phone numbers, school names, screenshots, or notification tokens.
- Use sanitized fixtures only; example chat names stay generic, such as `School Parents Group` or `Class 4A Group`.
- Keep all runtime data under ignored paths such as `auth/`, `sessions/`, `data/`, or local config files.
- Do not add telemetry or external logging for message content.
- Do not use WhatsApp data to train, fine-tune, or improve shared AI models.
## WhatsApp Integration Guardrails

- Application behavior must be read-only: ingest, classify, and notify outside WhatsApp.
- Do not implement WhatsApp sending, auto-replies, reactions, read-receipt manipulation, contact scraping, broadcast, or group administration unless a future issue explicitly changes scope.
- Keep the connector boundary isolated — the rest of the system stays testable with sanitized fixtures and connector implementations stay swappable.
- Document any unofficial library risk clearly in README or durable docs before implementation.

## Fleet Integration

- LLM calls go through `~/.fleet/root/local-llm-hub`.
- App Launcher owns scheduling and launch surfaces: Jobs for periodic digest runs, Apps for the small admin UI.

## Implementation Conventions

- Prefer a small, explicit architecture over framework ceremony; keep connector, storage, analysis, notification, and UI boundaries separate.
- Store durable state in SQLite unless a later issue justifies something heavier.
- Use structured JSON outputs for LLM classification and validate them before advancing cursors.
- Advance a per-chat cursor only after analysis state is persisted.
- Notification delivery should be retryable independently of message analysis.

## UX surface
*Live, parseable design-conformance-gate block read by `/issue-{start,finish,yolo}` (convention: `project-scaffolding#83`). The product is the FastAPI + static PWA under `app/webapp/`.*

- design spec applies: yes        # `no` would make the gate a permanent no-op; this repo serves a real PWA
- paths:
  - app/webapp/static/**/*.css
  - app/webapp/static/**/*.{js,html}
- key views:                      # single tabbed SPA served at `/`
  - /          (Home · Activity · Inbox · Family tabs)

**Surface map.** A visible change updates `docs/ux-surfaces.yaml` in the same PR.

## Verification

Gate, from the repo root, with the project venv:

```powershell
.\.venv\Scripts\python.exe -m fleet_ratchets.run_ratchets --tests .\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m mypy src app
```

The gate runs offline on sanitized fixtures. `fleet_ratchets.run_ratchets` runs every ratchet a `.fleet.toml [<name>_ratchet]` table enables (baseline in `.ratchets/`), fails exit 3 as NOT CONFIRMED, and with `--tests` brackets the suite with the runtime write probe; the rule, its exit codes and how to fix a hit are in `docs/<name>-ratchet.md`, and the catalogue is [`docs/verification.md`](docs/verification.md). Baselines stay at zero: fix the flagged line.

- `[static_ratchet]`: `docs/ratchets/code/static-ratchet.md`. It needs Node, because the duplicate-block detector runs through `npx`.
- `[comment_ratchet]`: `docs/ratchets/code/comment-ratchet.md`.
- `[docs_ratchet]`: `docs/ratchets/writing/docs-ratchet.md`.
- `[structure_ratchet]`: `docs/ratchets/code/structure-ratchet.md`. New code goes where `docs/layout.md` says.
- `[instruction_ratchet]`: `docs/ratchets/writing/instruction-ratchet.md`.
- `[doc_refs_ratchet]`: `docs/ratchets/writing/doc-refs-ratchet.md`.
- `[dead_code_ratchet]`: `docs/ratchets/code/dead-code-ratchet.md`.
- `[conventions_ratchet]`: `docs/ratchets/code/conventions-ratchet.md`.
- `[runtime_write_ratchet]`: `docs/ratchets/safety/runtime-write-ratchet.md`. `code_folders = ["src", "app", "scripts"]`.
- `[usage_track_ratchet]`: `docs/ratchets/web/usage-track-ratchet.md`.
- `[ux_surface_ratchet]`: `docs/ratchets/web/ux-surface-ratchet.md`. `[design_lint_ratchet]`: `docs/ratchets/web/design-lint-ratchet.md`.
- `[request_budget_ratchet]`: `docs/ratchets/web/request-budget-ratchet.md`.
- `[windows_only_ratchet]`: `docs/ratchets/testing/windows-only-ratchet.md`.
- `[port_host_ratchet]` and `[clean_tree_ratchet]`: project-scaffolding's `docs/ratchets/machine/port-host-ratchet.md` and `clean-tree-ratchet.md`.
- `[probe_fake_ratchet]`: `docs/ratchets/testing/probe-fake-ratchet.md`. Report a `MAC_NIGHTLY: unverified` line as unverified, never as part of the pass.
- `[personal_data_ratchet]`: `docs/ratchets/safety/personal-data-ratchet.md`. The one baseline not at zero; it only shrinks.
- `[glossary_ratchet]`: `docs/ratchets/writing/glossary-ratchet.md`.
- `[security_ratchet]`: `docs/ratchets/safety/security-ratchet.md`. semgrep, pip-audit and gitleaks are isolated tools on `PATH`.
## CI expectations

- No hosted workflow: the Mac nightly (project-scaffolding's `nightly-mac`, configured by `.fleet.toml` `[ci.nightly]`) is the one CI. A PR or a push starts no run, so `/issue-finish` has none to wait on. When it runs and what it covers: [`docs/verification.md`](docs/verification.md).
- **Advisory, not a merge gate**: the local gate under `## Verification` is the per-change contract. A red night shows up here as an open issue labelled `ci-red-main`.
- A test that passes only on its retry counts as flaky, not red.
- `windows_only` tests, Chromium, lint, type check and the ratchets run only in the local gate.

## Naming

Before naming anything, read the fleet glossary (`docs/fleet-glossary.md`) and this repo's `GLOSSARY.md`. The glossary ratchet (`fleet_ratchets.glossary_ratchet`) in the gate fails a new use of a word either lists under _Avoid_.
