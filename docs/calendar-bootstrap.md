# Calendar + traffic bootstrap

This runbook provisions the Google access the family checks and school-radar calendar reminders need. The shared OAuth client, the tokens and the consent are described in [`google-access.md`](google-access.md):

1. A read-only **Google Calendar** installed-app OAuth refresh token (`calendar.readonly` only), mirroring [`gmail-bootstrap.md`](gmail-bootstrap.md).
2. A separate **write-scope** Calendar token (`calendar.events` only) for reminder-event creation — its own grant, since scopes can't be upgraded in place on an existing token. Commute travel blocks reuse this same token; they additionally need each shared calendar re-shared at **"Make changes to events"** (see [step 6](#sharing-level-what-make-changes-to-events-buys-you)).
3. A **Google Routes API** key for the traffic-jam check (API-key auth, a separate credential path from OAuth).

All stay under ignored local paths. Never commit `auth/calendar/`, the Maps API key, real addresses, calendar ids, or token output.

## 1. Install dependencies

From the repository root (already present if Gmail was set up):

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## 2. Enable the APIs

In the [Google Cloud Console](https://console.cloud.google.com/) project, open **APIs & Services → Library** and enable:

- **Google Calendar API** (for the calendar read).
- **Routes API** (for the traffic check). This is the newer API; do not use the legacy Directions API.

## 3. Add the Calendar scopes to the consent screen

In the fleet's Google Cloud project, **Google Auth Platform → Data Access** lists exactly:

```text
https://www.googleapis.com/auth/calendar.readonly
https://www.googleapis.com/auth/calendar.events
```

Do not add the broader `calendar` scope — `calendar.events` is the narrowest scope that permits event insert/delete without also granting calendar-list or ACL changes. If the app is **External** and in **Testing**, add the Google account that owns the calendars under **Audience → Test users**.

> **7-day token note (same as Gmail):** an External/Testing app issues refresh tokens that expire after **7 days** — move the OAuth app to **In production** before relying on the scheduled jobs, or the tokens will silently stop refreshing.

## 4. Reading two calendars with one token

The token is authorized as **one** Google account and can read that account's own calendars plus any calendar **shared with it**. To cover both household calendars with a single token, the second person shares their calendar with the bootstrapping account at **"See all event details"** (Google Calendar → the calendar's *Settings and sharing → Share with specific people*). The shared calendar is then addressable by its id (the owner's email address).

If sharing is not possible, run the bootstrap a second time signed in as the other account, writing a second token path — but the default design is one token over two shared calendars.

"See all event details" is a read grant and is all the conflict scan and the traffic check ever need. Commute travel blocks write to the shared calendar, so they need the next level up — see [step 8's sharing note](#sharing-level-what-make-changes-to-events-buys-you).

## 5. Mint the refresh tokens (interactive)

Calendar uses two grants: a read-only one for the checks, and a separate `calendar.events` one for reminders and travel blocks. Run once, interactively, from the repository root:

```powershell
.\.venv\Scripts\python.exe -m scripts.google_consent calendar calendar-write
```

It opens one browser consent per grant. Sign in as the calendar owner, confirm the first request is **read-only Calendar** and the second **Calendar events** (not full Calendar access), and approve. The script writes:

```text
auth/calendar/token.json
auth/calendar/write_token.json
```

Confirm the tokens are ignored without displaying their contents:

```powershell
git check-ignore auth\calendar\token.json auth\calendar\write_token.json
```

Never paste a token into config, docs, logs, or chat. The scheduled checks refresh access tokens from these files and never launch a browser. Then open **Settings**: the Google group should read `Connected` for both Calendar rows.

## 6. Sharing level for writing

### Sharing level: what "Make changes to events" buys you

The write-scope token is authorized as **one** Google account, exactly like the read token in step 4 — so it can create and delete events on that account's own calendars, and on any calendar shared with it **at a level that permits writing**. Step 4's *"See all event details"* is a **read** grant: it is enough for the conflict scan and the traffic check, and not enough for commute travel blocks.

For a second household member's calendar to be maintained, they re-share it with the bootstrapping account at **"Make changes to events"** (Google Calendar → the calendar's *Settings and sharing → Share with specific people → permission dropdown*). Nothing else changes: same token, same client, same consent.

The app never probes this by writing. It reads the calendar's published `accessRole` and reports one of three states per person, visible in the **Family** tab's *Travel blocks* sheet, under *Write access per calendar*:

| State | What it means | What the sweep does |
| --- | --- | --- |
| **Writable** | `accessRole` is `owner` or `writer` — the sharing level above. | Creates and removes blocks. |
| **Not writable** | `accessRole` is `reader` or `freeBusyReader` — shared read-only. | Writes nothing, and says so. |
| **Unknown** | The role could not be established at all: no sweep has reported on this calendar yet, or the listing failed. | Writes nothing — an unresolved probe is **not** permission. |

`Unknown` is deliberately its own state rather than a shade of the other two, in the payload, in the log and in the UI. It is what you see before the first sweep has run, and it is what you see if the calendar listing itself broke. Fix it by running a calendar sync (`wr calendar-scan --force`, or the Calendar-sync step in Activity's Run now) and re-reading the card — not by assuming the calendar is fine. `--force` is there because an unforced scan self-skips before `family.run_hour`, and a fix-it-now command has to work at whatever hour you are reading this.

The role is the *read* token's view, so it is a strong proxy rather than a proof: the write token is a second grant on the same account. That is why a failed insert still degrades per block instead of trusting this answer.

This step is step 2 of the travel-blocks rollout sequence; the rest of it — enabling, rehearsing, going live, and both undo paths — is the runbook in [`family-checks.md`](family-checks.md#rollout-runbook).

## 7. Routes API key (traffic check)

Open **APIs & Services → Credentials → Create credentials → API key**. Restrict the key to the **Routes API** (Application restrictions may stay "None" for a server-side local job). Provide it to the checks via the ignored `config/local.json` (a `traffic` section) or the `GOOGLE_MAPS_API_KEY` environment variable. Validate live:

```powershell
$env:GOOGLE_MAPS_API_KEY = "<key>"
.\.venv\Scripts\python.exe -m scripts.traffic_smoke --origin "<home address>" --dest "<work address>"
```

Expected output is one line: normal vs. traffic minutes, the delay, and a `NORMAL`/`DELAY`/`SIGNIFICANT_DELAY` status.

## Rotation / recovery

1. Remove the app grant from [Google Account third-party access](https://myaccount.google.com/connections). Every fleet app shares one OAuth client, so this can revoke the other apps' grants for it too.
2. Delete `auth/calendar/token.json` and/or `auth/calendar/write_token.json` (never `data/`) — whichever grant is being rotated.
3. Re-run `python -m scripts.google_consent` for the grants removed.

Rotate the Routes API key from the Cloud Console Credentials page; update `config/local.json` / the env var.
