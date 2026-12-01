# Project Instructions

`AGENTS.md` points here, so every coding agent reads this same instruction set.

## This Repository

WhatsApp Radar classifies new WhatsApp chat messages and surfaces only actionable items through a separate notification channel. **Treat it as a sensitive-data project even though the repository is public.**

Fleet standard layout (as in `E:\automation\app-launcher`): UI in `app/`, logic in `src/`, committed config in `config/`, docs in `docs/`, the read-only Node/Baileys connector in `src/sidecar/`. Runs from a checkout, never installed.

Folder by folder, and where new code goes: [`docs/layout.md`](docs/layout.md); the internal structure as a diagram: [`docs/architecture.mmd`](docs/architecture.mmd). In short: the argparse CLI is `app/cli/main.py`, the FastAPI admin PWA `app/webapp/`, the pystray tray `app/tray/`; the connector, store, classifier and notifiers live in `src/`; the Node/Baileys connector is `src/sidecar/` (own `package.json`, not Python). `src/family/travel_blocks_write.py` is the only path that deletes from calendars; `src/analysis/reminders.py` is the insert-only writer.

CLI entry points: `python scripts/launcher.py <command>`, `python -m app.cli.main <command>`, or `scripts\wr.bat <command>`.

Update `docs/architecture.mmd` in the same PR as any material structural change (connector added, pipeline stage moved, router split); it is hand-authored, so `scripts/verify-before-ship.ps1` does not check it.

### Admin webapp & tray

- FastAPI + vanilla JS on port **8455** (mirrors App Launcher — deliberately not Streamlit, #8); no second service port. `tray.bat` adopt-or-spawns it; `scripts\webapp.bat` runs it standalone. Four tabs (named under **UX surface** below; follow-ups are Telegram-only), plus the full Settings page (vendored settings-group) from every pane's gear. Family and Settings rows open sheets built on `static/edit-sheet.js` that save on Done; endpoint lists in `docs/webapp.md`.
- Auth: bearer token (loopback bypasses), optional login password, WebAuthn passkey enrollment (Tailscale-only; provisioning state, no passkey sign-in, #353), Tailscale TLS, dormant Cloudflare scaffolding.
- Secrets + passkey state (bearer token, login password, Telegram token/chat id, passkeys) live in gitignored `config/webapp_config.json`; the Telegram pair resolves `WR_TELEGRAM_*` env, then `webapp_config.json`, then `config/local.json`/`default.json`. Non-secret `enabled`/`host`/`port` also live in `webapp_config.json` (defaults in `src/webapp_config.py`).
- **Safe restart (never blanket-kill python):** restart with `.\.venv\Scripts\python.exe -m src.restart_check restart --port 8455` (`./.venv/Scripts/python.exe` in Git Bash; same in every shell; run it in the foreground). It runs this checkout's `tray.bat --restart` by absolute path and exits non-zero unless a different process serves `HEAD`. Never type the bare `tray.bat --restart`: it is not found from any shell here (by hand only `.\tray.bat` in PowerShell, `./tray.bat` in Git Bash), and Git Bash `cmd.exe /c "tray.bat --restart"` exits 0 having restarted nothing. The tray and the bat reclaim **only** the `:8455` PID scoped to this repo's `.venv` — never a blanket `pythonw`/`python` kill (would take down sister apps). By hand: find the owner with `Get-NetTCPConnection -LocalPort 8455`, stop that PID, relaunch via `tray.bat`.
- **Build confirmation:** `GET /api/version` returns `{git_sha, built_at, asset_hash}` — after a restart `git_sha` should match `HEAD` and `asset_hash` should change when static assets did.

## Layout & Imports

- `src/` is the logic package; `app/` holds UI surfaces. Import with absolute paths — `from src.config import load_config`, `from src.db import store`. Do **not** reintroduce an installable package or a `whatsapp_radar.` namespace.
- `src/google_oauth/` is vendored from project-scaffolding and never edited here; this app's grants, token paths and client builders are in `src/google_access.py` (`docs/google-access.md`).
- Subpackage `__init__.py` files may re-export their own submodules with relative `from .x` imports; everything else (cross-subpackage and `app/` → `src/`) uses `from src.…`.
- Bundled assets (`db/schema.sql`, `analysis/prompts/*`, `tests/fixtures/*.json`) resolve by path relative to `__file__`, never via `importlib.resources` package-data.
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

- LLM calls go through `E:\automation\local-llm-hub`.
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

**Surface map.** A PR that changes what a person can see or do (a tab, sheet, dialog, menu, Settings or Family row, state or key) updates its entry in `docs/ux-surfaces.yaml` (the single source; `python scripts/ux_surface_map.py` regenerates `docs/ux-surface-map.md` and its per-area diagrams, which is never edited by hand) in the same PR and keeps the surface root's `data-surface` id in step with its entry. `scripts/ux_surface_ratchet.py` holds the two together and fails a page that is not what the YAML generates; what an entry records is stated on the generated page.

## Verification

Gate, from the repo root, with the project venv:

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m mypy src app
.\.venv\Scripts\python.exe -m scripts.static_ratchet_gate
.\.venv\Scripts\python.exe -m scripts.docs_ratchet_gate
.\.venv\Scripts\python.exe -m scripts.comment_ratchet_gate
.\.venv\Scripts\python.exe -m scripts.structure_ratchet_gate
.\.venv\Scripts\python.exe -m scripts.instruction_ratchet_gate
.\.venv\Scripts\python.exe -m scripts.doc_refs_ratchet_gate
.\.venv\Scripts\python.exe -m scripts.dead_code_ratchet_gate
.\.venv\Scripts\python.exe -m scripts.conventions_ratchet_gate
.\.venv\Scripts\python.exe -m scripts.runtime_write_ratchet_gate
.\.venv\Scripts\python.exe -m scripts.usage_track_ratchet_gate
.\.venv\Scripts\python.exe -m scripts.ux_surface_ratchet_gate
.\.venv\Scripts\python.exe -m scripts.request_budget_ratchet_gate
.\.venv\Scripts\python.exe -m scripts.windows_only_ratchet_gate
.\.venv\Scripts\python.exe -m scripts.probe_fake_ratchet_gate
.\.venv\Scripts\python.exe -m scripts.personal_data_ratchet_gate
```

The gate runs offline on sanitized fixtures. The static ratchet is the one exception: it needs Node, because the duplicate-block detector runs through `npx`. Every ratchet is a vendored `scripts/<name>_ratchet.py` with a `.fleet.toml [<name>_ratchet]` table and a `.<name>-ratchet-baseline.json`, called by `verify-before-ship.ps1` only through its `scripts.<name>_ratchet_gate`. A gate that exits 3 means a detector could not run: NOT CONFIRMED, never a pass. Baselines stay at zero: reword or fix the flagged line, never raise a baseline to get past it. Re-vendor a script only from project-scaffolding. Detail per ratchet: [`docs/verification.md`](docs/verification.md). The ones that bite while editing:

- **runtime write** (`code_folders = ["src", "app", "scripts"]`) — runtime output goes under `data/` or the runtime root (`src/runtime_data.py`). A caller-named path goes through `src/runtime_files.py`, which raises when the path lands in a code folder. A `# runtime-write-exempt: <reason>` marker is for a path fixed from outside, with that reason stated.
- **usage track** — a new web control takes a constant `data-track` id and a `<dialog>` a `data-track-view` in the same change; a deliberate exception carries `<!-- untracked-control-exempt: <reason> -->` (`//` in JS).
- **ux surface** — a new surface root (`<dialog>`, a dialog, menu or tabpanel role, a `popover`) takes a constant `data-surface` id and an entry in `docs/ux-surfaces.yaml`, and the page is regenerated; a surface drawn two ways keeps one id and one entry, with `<!-- duplicate-surface-exempt: <reason> -->` on each root.
- **windows only** — a test that needs Windows (a `win32` module, `ctypes.windll`, `os.startfile`, a `subprocess` console flag, a Windows-only `os.environ[...]` read, a planted `.exe` under a fake `ProgramFiles`) carries `@pytest.mark.windows_only` so the Mac nightly's unit leg leaves it out; a finding the ratchet gets wrong carries `# windows-only-exempt: <reason>`.
- **probe fake** — a change to a module in `.fleet.toml` `[probe_fake_ratchet] probes` ships with a change to a test that imports it and fakes each platform's probe result; report a `MAC_NIGHTLY: unverified` line as unverified, never as part of the pass. A new process, port or listener probe joins `probes`.
- **request budget** — a browser poll goes through the vendored `app/webapp/static/_vendored/poll/` helper, never a `setInterval` that reaches the server, and runs no faster than every 2 s; a server loop under 5 s is declared in `.fleet.toml` `[[request_budget.loops]]`; a new `asyncio.to_thread` goes to a named `TimedExecutor`; a deliberate exception carries `request-budget-exempt: <reason>`.
- **comment, docs** — comments, docstrings and docs state the present-tense why: no `#N` issue references, no history phrases.
- **structure** — new code goes where `docs/layout.md` says (Google API code in the vendored `src/google_oauth/`); split rather than grow.
- **conventions** — `no-window`, `logging-not-print`, `no-drive-path`, `subprocess-timeout`, and `must-use` for `requests`, `sqlite3.connect` and `os.replace` (their helpers are named in `.fleet.toml`). Mark a deliberate exception `# <rule>-exempt: <reason>`.
- **personal data** — add no absolute local path, personal email, owner handle or listed term; its `.ratchets/personal-data.json` is the one baseline not at zero and only shrinks. It needs the machine-local term list (NOT CONFIRMED without it); never print or commit that list's words.

## CI expectations

- No hosted workflow: the Mac nightly is the one CI. project-scaffolding's `nightly-mac` run reads `.fleet.toml` `[ci.nightly]` and checks `main` from a fresh `.venv` when it has moved since the last green night, and every Sunday. A PR or a push starts no run, so `/issue-finish` has none to wait on.
- **Advisory, not a merge gate**: the local gate under `## Verification` is the per-change contract. A red night is reported as a `main's nightly gate is red` issue (label `ci-red-main`), which the next green night closes.
- It runs the unit suite without `windows_only` tests, the e2e suite on WebKit with the iPhone projection and an iOS Simulator Safari smoke of `/`, on Python 3.12. A test that passes only on its retry counts as flaky, not red.
- `windows_only` tests, Chromium, lint, type check and the ratchets run only in the local gate.

## Naming

Before naming anything, read the fleet glossary (`docs/fleet-glossary.md`) and this repo's `GLOSSARY.md`. The glossary ratchet (`scripts/glossary_ratchet.py`) in the gate fails a new use of a word either lists under _Avoid_.
