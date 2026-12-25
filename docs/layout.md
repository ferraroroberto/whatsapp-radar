# Layout

Where code goes. The shape is `webapp-tray`, declared in `.fleet.toml`; the structure ratchet (`fleet_ratchets.structure_ratchet`, run by the gate through `fleet_ratchets.run_ratchets`) checks that the root folders match, that no new file passes 1,000 lines, no new function 100 lines and no directory 40 modules, and that nothing under `src/` imports `app/`. Offenders that predate the ratchet sit in `.structure-ratchet-baseline.json` at their size and may not grow; split them rather than raise the baseline.

## Top-level folders

| Folder | Holds |
|---|---|
| `app/` | UI surfaces: the argparse CLI, the FastAPI admin PWA, the tray. Imports `src/`, never the reverse. |
| `src/` | The logic: connector, store, classifier, notifiers, family checks. Imported as `from src.…`. |
| `tests/` | The offline pytest suite (fixture connector only), the Playwright e2e suite in `tests/e2e/` and the sanitized sample chats the fixture connector reads, `tests/fixtures/sample_chats.json`. `tests/` stays under the 40-module directory limit: a new test module goes in a domain subfolder (`tests/unit/delivery/`, `tests/family/`, `tests/webapp/`, `tests/connectors/`, `tests/unit/gates/` for the gate's own checks, `tests/fakes/` for the shared offline fakes, `tests/unit/e2e_harness/` for the e2e harness's own checks), and the tests of this app's Google grants sit in `tests/connectors/`. |
| `docs/` | Durable reference, this file included. |
| `scripts/` | Helper CLIs, the verification gate, `wr.bat` (the `scripts\launcher.py` wrapper) and the vendored ratchets with their runner. |
| `config/` | Committed defaults (`default.json`) and `*.sample` templates. Machine-local overrides next to them are gitignored. |
| `assets/` | Tray icon, Stream Deck icon and the Telegram bot avatars. |

## `app/`

| Path | Holds |
|---|---|
| `app/cli/` | `main.py`, the argparse dispatcher behind `scripts\launcher.py` and `scripts\wr.bat`. |
| `app/tray/` | The pystray surface that owns the webapp lifecycle. |
| `app/webapp/` | FastAPI server (`server.py`), adopt-or-spawn webapp lifecycle (`manager.py`), the foreground entry `scripts\webapp.bat` runs (`standalone.py`), the vendored HTTP/2 launch module (`serve.py`), auth middleware, the named worker pools routes hand blocking work to (`pools.py`), run tracking. |
| `app/webapp/routers/` | One API router per area (chats, config, family, audit, auth, …). |
| `app/webapp/static/` | The vanilla-JS PWA shell, its CSS, and vendored components under `_vendored/`. `index.html` stays under the size cap by keeping the icon sprite in `app-icons-sprite.html`, spliced in at the `<!-- @include app-icons-sprite.html -->` marker when `/` is served (the sprite must sit inside the document: iOS Safari does not resolve an external `<use>`). |

## `src/`

| Path | Holds |
|---|---|
| `src/config/` | `load_config` aggregates one module per subsystem. |
| `src/connector/` | The connector boundary: base contract, factory, fixture, linked-device, sidecar and Gmail sources, preflight. |
| `src/db/` | SQLite: `store.py` facade over per-table modules, sync, reprocess, retention, `schema.sql`. |
| `src/analysis/` | Classifier, pipeline, tripwire, transcription, summaries, prompts. |
| `src/notify/` | The vendored Telegram notifier from project-scaffolding (`send_text`, chunked past 4096 characters): copied verbatim, never edited here. |
| `src/delivery/` | Digest and alert delivery on the vendored notifier: `deliver_digest` records the notifications row, `send_alert` is the best-effort alert, `dispatch` builds the configured notifier. Retryable independently of analysis. |
| `src/report/` | The digest. |
| `src/family/` | Calendar scan, rules, traffic check and travel blocks (planner in `travel_blocks.py` over `travel_blocks_model.py`, `travel_blocks_reconcile.py` and `travel_blocks_pricing.py`). `travel_blocks_write.py` is the only path that deletes from calendars; `src/analysis/reminders.py` is the only other writer and is insert-only (routine-prep reminders created by `scan`). |
| `src/presence/`, `src/traffic/`, `src/task_os/` | Clients for the presence, traffic and Task OS integrations. |
| `src/google_oauth/` | The vendored Google package from project-scaffolding (one shared OAuth client, consent, token load and refresh, Gmail and Calendar clients, guarded delete, connection status): copied verbatim, never edited here. |
| `src/sidecar/` | The read-only Node/Baileys connector: `index.js`, its own `package.json`, and a gitignored `node_modules/` from `npm ci`. A separate process, not Python; `src/connector/sidecar.py` launches it, and it finds `auth/` and `data/linked_device/` two levels up at the repo root. |
| `src/*.py` | Shared leaf modules: models, paths, logging, atomic file writes (`atomic_write.py`, the one `os.replace` caller), pid liveness (`process_liveness.py`, shared by the sidecar launcher and the run store), the hub caller header and served-model check (`hub_client.py`), runtime data, vendored `runtime_data.py`, `usage_log.py`, `compression.py`, `schema_routes.py` and `security_routes.py` (the vendored Settings Password route), `remote_bind.py` (vendored: where the app listens, which certificate, who signs in) and `no_window.py` (vendored: the shared `CREATE_NO_WINDOW` subprocess flags). |

**Google API code goes in the vendored `src/google_oauth/`.** The rest of `src/` consumes it through its public functions and `src/google_access.py` (this app's grants, token paths and client builders). A new Google call is added to the package in project-scaffolding and re-vendored; the one exception is stated in [`google-access.md`](google-access.md).

Prefer a domain subpackage over a new module at `src/` itself; the module count of a directory is what the ratchet watches.

## Exceptions

Two typed-folder entries stay in `.structure-ratchet-baseline.json`, each with its reason:

- `src/analysis/prompts/` holds plain-text prompt and keyword assets (`.md`, `.txt`) that the classifier reads at run time and that the webapp's Config sheets name by path; they are edited in place by design, so they are not documents (`docs/`) and not test data. They resolve by path from `__file__`.
- `src/sidecar/` is a separate Node process with its own `package.json` and lockfile. `src/connector/sidecar.py` launches it, and it finds `auth/` and `data/linked_device/` two folders up. The `webapp-tray` shape has no folder for a non-Python package.

A new exception needs its reason here and in `.fleet.toml`.
