# Google access

WhatsApp Radar reads Gmail, reads Calendar, and creates and deletes its own calendar events. All of it goes through the vendored `src/google_oauth/` package (project-scaffolding, manifest key `google_oauth`; never edited here). What is this app's own lives in `src/google_access.py`: the three grants, their token paths, the backup folder and the legacy-marker step below.

## One shared client, one token per grant

The OAuth client is the fleet's single **Desktop app** client, at `~/.config/fleet/google/oauth_client.json` (`FLEET_GOOGLE_OAUTH_CLIENT` names another absolute path). It sits outside every repo and this app holds no client file. Only the consent reads it.

| Grant | Scope | Token (default, git-ignored) | Used by |
| --- | --- | --- | --- |
| `gmail` | `gmail.readonly` | `auth/gmail/token.json` | the Gmail source |
| `calendar` | `calendar.readonly` | `auth/calendar/token.json` | the family checks and the travel-block listing |
| `calendar-write` | `calendar.events` | `auth/calendar/write_token.json` | routine-prep reminders and travel blocks |

The grants stay separate so that a read never holds a token that can create or delete. The paths follow `gmail.token_path`, `calendar.token_path` and `calendar.write_token_path` (or the `WR_*_TOKEN_PATH` variables). Never copy a token to or from another app.

## Consent, once

The owner runs it from the repository root, because it is a browser sign-in:

```powershell
.\.venv\Scripts\python.exe -m scripts.google_consent
```

It opens one Google consent page per grant and saves each token. Name grants to renew only those, for example `... -m scripts.google_consent calendar-write`. A token is saved only when Google granted its scope; the first refusal stops the run. Run it again when Settings shows a grant as `Expired` or `Missing`. An OAuth consent screen left in Google's **Testing** state issues refresh tokens that stop after seven days; set it to **In production**.

A token that holds the right scope keeps working whichever client minted it: it carries what a refresh needs. So a grant consented against another client stays in use until the consent above replaces it, and **Settings cannot tell the two apart**: `Connected` means Google answers, not that the shared client is behind it.

## Status in Settings

Settings has a **Google** group with one row per grant: `Connected`, `Missing`, `Expired` or `Unknown`, with the masked account, the permission, the last use and the consent command in its sheet. It is the vendored `google-connection` component over `GET /api/google/connection`; each opening of Settings makes one live call per grant, and nothing polls. An answer that could not be established is `Unknown`, never `Connected`.

Without the `calendar-write` token the travel-block sweep records `no_write_token` and reminders are skipped; reading and alerting carry on.

## Events the app creates, and deletes

Every event the app creates carries the fleet marker (`fleet_event=1`, `fleet_app=whatsapp-radar`). A travel block also carries this app's own `wr_travel_block=1`, which is what the sweep lists and checks. <!-- term-app-exempt: this app's fixed identifier -->

Delete reaches only travel blocks, through `src/family/travel_blocks_write.py`: this app's marker is checked on the listed resource, then the shared client refuses an event without the fleet marker, reads Google's copy, saves it whole under `data/calendar_backups/<day>/`, and only then deletes. A block that carries `wr_travel_block=1` and no fleet marker (written before the shared client) is given the fleet marker immediately before its delete, after Google's current copy passes this app's marker check. That patch is the one calendar write made outside the shared client; it happens only on a live sweep, never in a dry run.

## Tests

Pass fakes for the credential loader, the request factory and the service builder, and point token paths at a temporary folder. No test reads a real token, runs a consent or calls Google.
