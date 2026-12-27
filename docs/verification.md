# Verification

The gate commands are in the [README](../README.md#verification); this page is the detail behind them.

The last stdout line of a gate run is `GATE-RESULT: PASS` or `GATE-RESULT: FAIL` on every path that can still run code (a pass, a failed stage, a missing `.venv`, an unhandled error); exit codes stay 0 and 1. Never pipe the gate when its exit code matters (`... | tail -40` reports `tail`'s status), and a caller that cannot avoid a pipe asserts on that line: a run without it is not a pass (`tests/test_gate_result.py`). `-RouteOnly` runs no stage and prints no verdict.

## E2e routing

The gate's e2e stage is routed by `scripts/classify_e2e.py` against the `[e2e]` table in `.fleet.toml`: a docs-only or backend-only diff skips the browser suite (the gate prints the router's reason), inert assets run the smoke target, a single UI surface runs its slice, and anything else runs the full suite. Uncertainty never narrows it: an unclassified path, an empty diff, a router that exits non-zero, prints no verdict or names an unknown tier all run the full suite and say why (`tests/test_gate_e2e_routing.py`).

A `full`-tier run writes its JUnit XML to `data/logs/e2e-junit.xml` (`[e2e] junit_xml`, ignored by git), the timing source `fleet-config`'s `/e2e-audit` reads for waits, durations and parallelism. A surface or smoke slice never writes it, so it always describes the whole suite. The report is written under the tree the gate runs from and nowhere else, so a linked worktree never writes into the primary checkout (`tests/unit/gates/test_e2e_timing_local.py`); a full run from the primary is the one the audit reads. It holds the last full run only, not a history.

The offline suite needs no browsers; the e2e smoke tests self-boot the webapp on a free port and require `playwright install chromium webkit` once.

The e2e suite stays within its budget (`[e2e] test_budget` in `.fleet.toml`, lowered as the suite trims). The budget is 16 collected tests, above the fleet's under-15 target by owner decision: the suite holds no redundant test, so a lower limit would give up real coverage. The shape that keeps it there is one test per user-visible flow, route-mocked wherever the flow needs a payload the seeded database cannot produce. A test that needs several payloads runs one phase per visit, calling `reset_page` (`tests/e2e/_audit_runs.py`) between phases so routes and stored UI state never leak forward; a new check on an existing flow joins that flow's test rather than adding a node.

### Keeping the e2e run off the loopback port pool

Every closed loopback connection leaves an (ephemeral port, server port) pair in TIME_WAIT for minutes, and on Windows a `connect()` that lands on a drained pool fails as `net::ERR_ADDRESS_IN_USE` (Playwright's own Node-side client words it `connect ENOBUFS`) on a page that is fine. A second gate on the same host adds its own pairs. The harness keeps its share small in three ways (`tests/e2e/conftest.py`, `tests/e2e/_port_pool.py`, `tests/e2e/_serve_keepalive.py`):

- **The server holds idle connections for a minute.** The disposable webapp is launched through `tests.e2e._serve_keepalive`, which raises hypercorn's idle keep-alive timeout from 5 s to 60 s. The app polls every 15 s, so with the default a browser sitting on a page for a few seconds reopened a connection per poll; WebKit did it for most of its pairs. The vendored `serve.py` and the real app keep their defaults.
- **One browser context per engine.** The `page` fixture opens each test's page in a shared per-engine context and resets storage, routes, cookies and permissions after the test, so consecutive tests reuse its keep-alive sockets and HTTP cache. A context whose test failed is closed and replaced. A case that needs its own viewport or device builds one with `browser.new_context` and closes it. The readiness poll reuses one pooled session (`src/pooled_http.py`).
- **A drained pool is named.** A failure whose text carries `ERR_ADDRESS_IN_USE` or `connect ENOBUFS` leads with `PORT POOL EXHAUSTED` and the run ends with a section of that name listing the tests, so the gate output reads as a host-capacity problem: wait a few minutes and re-run instead of debugging the page (`tests/unit/e2e_harness/test_port_pool.py`).

Never change the machine's dynamic port range or `TcpTimedWaitDelay` to make a suite pass; both are host-level settings.

To measure, sample `netstat -ano -p tcp` every 200 ms on a thread while the suite runs and count the distinct new loopback pairs in TIME_WAIT whose server end is the port the run's webapp listens on, leaving out the host's own background traffic (other local apps, a few hundred pairs per minute on this machine). Measured on the full run (Chromium and WebKit, 15 tests each), the same probe on the same host:

| New loopback TIME_WAIT pairs to the run's webapp | Before | After |
| --- | --- | --- |
| Full run | 218 | 10, 10 |
| Chromium alone | 58 | 9 |
| WebKit alone | 131 | 7 |

## Ratchet runner

`fleet_ratchets.run_ratchets` (vendored) runs every ratchet whose `.fleet.toml` `[<name>_ratchet]` table says `enabled = true`, in stage order, and ends with one line per stage. A stage that exits 3 is NOT CONFIRMED and fails the run, never a pass or a skip. A table that is switched off drops its stage, so `tests/unit/gates/test_ratchet_stages.py` pins the list.

## Static ratchet

The static ratchet compares the tree with the committed `.static-ratchet-baseline.json` and fails only on a *new* finding (jscpd duplicates via `npx`, so Node is required and the first run needs network; ruff `F401,F841`, plus ruff's curated bug (`B`) and security (`S`) families, `S113` included). Existing debt is baselined, not fixed; shrink the baseline with `fleet_ratchets.static_ratchet --update-baseline` in the PR that removes debt. A detector that cannot run fails the gate as NOT CONFIRMED. Procedure and limits: project-scaffolding's `docs/ratchets/code/static-ratchet.md`.

## Comment ratchet

The comment ratchet counts `#NNN` issue references inside product-code comments (Python `#`, JS `//` and `/* */`, CSS `/* */`; strings, docstrings and URLs are not counted), per file, and fails when a file's count rises above its entry in the committed `.comment-ratchet-baseline.json` or a file outside the baseline gains any. A comment states the present-tense why; history belongs to git, PRs and issues. Existing references are baselined, not fixed; lower the baseline with `fleet_ratchets.comment_ratchet --update-baseline` in the PR that rewrites them. Vendored destinations are excluded automatically. It reads the whole tree, so it is never path-routed, and the runner fails its exit 3 (a file could not be scanned) as NOT CONFIRMED. Procedure and limits: project-scaffolding's `docs/ratchets/code/comment-ratchet.md`.

## Structure ratchet

The structure ratchet enforces [`layout.md`](layout.md): a file over 1,000 lines, a function over 100 lines, a directory over 40 modules, a `src/` file importing `app/`, and a root folder that neither the declared `shape` (`webapp-tray`) nor `extra_roots` lists all fail when new. Offenders that predate it sit in the committed `.structure-ratchet-baseline.json` at their size and fail when they grow; the root layout is never baselined, a declared exception is data in `extra_roots`. Lower the baseline with `fleet_ratchets.structure_ratchet --update-baseline` in the PR that splits an offender; only `--allow-additions` raises it, and it shows in the diff. It reads the whole tree, so it is never path-routed, and the runner fails its exit 3 (git unusable, an unparseable file, an unknown shape) as NOT CONFIRMED. Procedure and limits: project-scaffolding's `docs/ratchets/code/structure-ratchet.md`.

## Instruction ratchet

The instruction ratchet runs the weekly prompt audit's deterministic rules over `CLAUDE.md` and `AGENTS.md` (this repo ships no skills or rules files) and fails when a file gains a rule hit beyond the committed `.instruction-ratchet-baseline.json` or passes its size cap (200 lines for `CLAUDE.md`). Existing hits are baselined, not excluded; the baseline is empty today. A hit is a candidate: rewording the line is usually the fix, and only `--allow-additions` raises the baseline, which shows in the diff. It reads the whole tree, so it is never path-routed, and the runner fails its exit 3 (git unusable, an unreadable file) as NOT CONFIRMED. Procedure and limits: project-scaffolding's `docs/ratchets/writing/instruction-ratchet.md`.

## Doc-refs ratchet

The doc-refs ratchet resolves every repo path, `python -m` module and relative link that `README.md`, `CLAUDE.md` and `docs/**/*.md` name against the tracked tree, and fails on a dangling one the committed `.doc-refs-ratchet-baseline.json` does not record (empty today). No `port` is declared in `.fleet.toml`, so loopback ports are not checked. The fix is to point the reference at what exists; a deliberate pointer to another repo's file (App Launcher's runtime registries) is listed once in `allow_refs`. It reads the whole tree, so it is never path-routed, and the runner fails its exit 3 (git unusable, a non-UTF-8 doc, an unclosed fence) as NOT CONFIRMED. Procedure and limits: project-scaffolding's `docs/ratchets/writing/doc-refs-ratchet.md`.

## Dead-code ratchet

The dead-code ratchet parses every tracked Python file and fails when a function, class or method that nothing in the repo refers to is not in the committed `.dead-code-ratchet-baseline.json` (empty today). Route handlers, `__all__` exports, tests, fixtures and decorated hooks are never reported, and a name that may be reached dynamically stays below the default confidence floor. Matching is by name, so it misses dead code rather than inventing it. Vendored copies declared in `.fleet.toml` `[vendored]` are read for references but never reported, so a vendored file must be declared there before it is scanned. The fix is to delete the definition or call it; a real entry point the rules miss goes in `allow` or `entry_decorators`. It reads the whole tree, so it is never path-routed, and the runner fails its exit 3 (git unusable, a Python file that cannot be read or parsed) as NOT CONFIRMED. Procedure and limits: project-scaffolding's `docs/ratchets/code/dead-code-ratchet.md`.

## Conventions ratchet

The conventions ratchet holds the fleet conventions enabled in `.fleet.toml` `[conventions_ratchet] rules` as `ast` rules and fails when a file has more hits of an enabled rule than the committed `.conventions-ratchet-baseline.json` records for it. `no-window` flags a subprocess spawn with no `creationflags=` (this app runs on Windows, where a bare spawn flashes a console; the helper is `src/no_window.py`); `logging-not-print` flags a `print` in `app/` or `src/` outside a command-line module (library code logs, a CLI prints by design); `no-drive-path` flags a string literal that starts with a drive letter (paths come from config or `src/files/paths.py`); `subprocess-timeout` flags a blocking `subprocess.run`/`call`/`check_call`/`check_output` with no `timeout=`; `password-input-vendored` and `nav-standalone-head` keep the sign-in and the bottom nav on their vendored components; `login-lockout` requires a password route to answer `429` with `Retry-After` after repeated wrong passwords; `browser-per-iteration` flags a Playwright browser or context opened inside a loop; `path-sep` flags text a regex parsed out of another format joined onto a path without normalising its backslashes; `state-literal`, `state-set-repeat` and `state-write` flag implicit state machines; `launcher-tmp-ignored` requires `.gitignore` to ignore `.launcher-tmp/`. `hub-client-id` flags a local LLM hub call or client that sends no `X-Client-Id` header (the helper is `src/hub/hub_client.py`). Three `[[conventions_ratchet.must_use]]` tables add the `must-use` rule: `sqlite3.connect` belongs to `src/db/connection.py`, `os.replace` to `src/files/atomic_write.py`, and the `requests` verbs to `src/pooled_http.py`. `secret-compare` and `git-wrapper` are off: they enforce a repo-declared helper, and this repo has neither. Test modules are held to `no-window` and `browser-per-iteration` only. Existing hits are baselined, not fixed; a deliberate exception takes a `# <rule>-exempt: <reason>` marker, and only `--allow-additions` raises the baseline. Vendored destinations are never scanned. It reads the whole tree, so it is never path-routed, and the runner fails its exit 3 (git unusable, a Python file that does not parse) as NOT CONFIRMED. Procedure and limits: project-scaffolding's `docs/ratchets/code/conventions-ratchet.md`.

## Runtime write ratchet

The runtime write ratchet keeps runtime output (logs, run records, caches, databases) out of the code folders `src/`, `app/` and `scripts/`. A static pass finds every write target in the tracked Python source (`open` with a writing mode, `write_text`, `mkdir`, `shutil` destinations, file log handlers, `sqlite3.connect`) and resolves where it points; one under a code folder fails when it is not in the committed `.runtime-write-ratchet-baseline.json`. A target it cannot resolve (a parameter, an attribute, an environment value) counts as unresolved: unknown, never clean. A new one is exit 3, NOT CONFIRMED, and the baseline records today's. Resolve one by building the path from the module's own constants, or mark the call `# runtime-write-exempt: <reason>` (only for a path fixed from outside); runtime output itself goes under `data/` or the runtime root (`src/runtime_data.py`). A path a caller names (a database, a linked-device buffer, a log folder, an operator output file) goes through `src/files/runtime_files.py`, which raises at runtime when the path resolves under a code folder, so those writes need no marker. Test modules and vendored destinations are not scanned.

The same script backs a runtime probe: the runner takes `--snapshot` before the unit suite and runs `--probe` after it, and the gate brackets the browser runs the same way. The probe fails on any file (ignored ones included) the test runs left under a code folder. Existing hits are baselined, not fixed, and only `--update-baseline --allow-additions` raises the baseline. It reads the whole tree, so it is never path-routed, and the runner fails its exit 3 as NOT CONFIRMED. Procedure and limits: project-scaffolding's `docs/ratchets/safety/runtime-write-ratchet.md`.

## UX surface ratchet

The UX surface ratchet holds [`ux-surfaces.yaml`](ux-surfaces.yaml) to the code. Every surface root in `app/webapp/static/` (a `<dialog>`, an element with a `dialog`, `alertdialog`, `menu` or `tabpanel` role, a `popover`) carries a constant `data-surface` id, every id has an entry in `docs/ux-surfaces.yaml`, every entry that names a root is carried by an element, one id sits on one surface, every link names an entry, and the map renders. Each of those rules fails when a file's count rises above the committed `.ratchets/ux-surface.json`, which is empty. The readable page `fleet_ratchets.ux_surface_map` generates from the YAML is git-ignored, and a change that commits it fails. The Settings and Family sheets are each one dialog shell filled per row, so their per-row entries are marked `root: none` and held by the map and the e2e walk. A surface drawn two ways (the run sheet and the chat sheet are a phone dialog and a wide-screen pane) keeps one id and one entry, with a `<!-- duplicate-surface-exempt: <reason> -->` on each root. The ids in a test's `surface(page, "<id>")` call are the map's ids. It reads the whole tree, so it is never path-routed, and the runner fails its exit 3 as NOT CONFIRMED. Procedure and limits: project-scaffolding's `docs/ratchets/web/ux-surface-ratchet.md`.

## Design lint ratchet

`fleet_ratchets.design_lint_ratchet` runs after the UX surface ratchet: where the design spec applies, a new design-system contract finding or a vendored UI file edited in the app fails beyond `.ratchets/design-lint.json`; exit 3 is not confirmed and fails ([design-lint-ratchet.md](ratchets/web/design-lint-ratchet.md)).

## Request budget ratchet

The request budget ratchet keeps polling and background-loop waste from growing. It reads the browser code under `app/webapp/static/` and the server code under `src/` and `app/`, counts each rule's hits per file, and fails when a file's count rises above the committed `.request-budget-ratchet-baseline.json`. The rules: `fixed-rate-poll` (a `setInterval` whose callback reaches the server), `poll-floor` (a poll under 2 s), `unwatched-loop` (a server loop that sleeps under 5 s or starts an outside program on each pass, unless `[[request_budget.loops]]` in `.fleet.toml` declares it), `scan-per-request` (a directory scan in `app/webapp/routers`), `default-pool` (`asyncio.to_thread` or `run_in_executor(None, ...)`), `timing-middleware` (the web app does not install `RequestTimingMiddleware`) and `bare-exempt` (an exemption marker with no reason).

The vendored `app/webapp/static/_vendored/data/poll/` helper and `src/request_timing.py` are what the rules point to. Existing hits are baselined, not fixed, and only `--update-baseline --allow-additions` raises the baseline. It reads the whole tree, so it is never path-routed, and the runner fails its exit 3 as NOT CONFIRMED. Mechanism and rules: the request budget ratchet and polling budget pages in project-scaffolding's `docs/`.

The source scan cannot see what the running page sends, so `tests/e2e/webapp/test_request_budget.py` also loads the main page in a real browser on a frozen clock (the vendored `tests/e2e/budget/_request_budget.py`) and counts API requests by path: a visible minute against `[request_budget] visible_requests_per_minute` in `.fleet.toml`, a hidden minute that must send nothing, and at most one catch-up read per path on return. The one exception while hidden is the usage log's single flush of its queued events, named in the test. A missing or malformed budget key raises `RequestBudgetUnknown` (reported as an error, never a pass).

## Windows only ratchet

The windows-only ratchet keeps the Mac nightly green. It reads the test modules, finds a test that touches a Windows-only API without the `windows_only` marker, and fails when a file's count for a rule rises above the committed `.windows-only-ratchet-baseline.json`, which is empty. The rules: `win-module` (an import of `winreg`, `msvcrt`, `win32*` and the like), `win-api` (`ctypes.windll`, `os.startfile`, a `subprocess` console flag, `signal.CTRL_C_EVENT`), `win-env-read` (`os.environ["ProgramFiles"]` and its kin with nothing in the file setting it), `win-exe-lookup` (one test that points a Windows-only variable at a folder and builds an on-disk `.exe` path) and `bare-exempt` (an exemption marker with no reason).

A test is covered by `@pytest.mark.windows_only` on it, its class or the module's `pytestmark`, by a `skipif` that reads the platform, or by being under a platform check. Mark a true positive `windows_only`; a finding the ratchet gets wrong carries `# windows-only-exempt: <reason>`. Path semantics, real Windows programs run through `subprocess` and fixtures are not checked, so those stay the marker convention. It reads the whole tree, so it is never path-routed, and the runner fails its exit 3 as NOT CONFIRMED. Mechanism and rules: project-scaffolding's `docs/ratchets/testing/windows-only-ratchet.md`.

## Probe fake ratchet

The gate runs on Windows only, so a probe that reads macOS differently would first fail on the Mac nightly. The probe-fake ratchet holds the process and port probes listed in `.fleet.toml` `[probe_fake_ratchet] probes` (`app/webapp/manager.py`, the TCP listener check, and `src/runs/process_liveness.py`, pid liveness): each needs a test that imports it and fakes the Windows and macOS result, and a diff against `origin/main` that changes one must change such a test too. The tests also fake Linux. Existing gaps would sit in `.ratchets/probe-fake.json`, which is empty. A diff that touches a probe prints `MAC_NIGHTLY: unverified`: the fakes stand in for the Mac until the next green night, so that state is reported on its own and never as part of the pass. Vendored probes are the scaffold's to pin and stay out of `probes`. the runner fails its exit 3 (git unusable, no merge base, an unreadable file) as NOT CONFIRMED. Mechanism and limits: project-scaffolding's `docs/ratchets/testing/probe-fake-ratchet.md`.

## Port and host ratchet

The port-host ratchet fails when a tracked script or code file gains a port or host literal outside the config resolvers (`src/config/`, `src/web/webapp_config.py`), so a machine never edits a tracked file to run the app. The hits that predate it sit in `.ratchets/port-host.json`. Procedure and limits: project-scaffolding's `docs/ratchets/machine/port-host-ratchet.md`.

## Clean tree ratchet

The clean-tree ratchet boots a disposable webapp (`scripts/tools/clean_tree_smoke.py`: a free port, a scratch data folder, the start-up update check and the ES-module bundle off) and fails when the start changes `git status` beyond `.ratchets/clean-tree.json`, which is empty. Procedure and limits: project-scaffolding's `docs/ratchets/machine/clean-tree-ratchet.md`.

## Personal data ratchet

The personal-data ratchet reads every tracked text file except `LICENSE` (it names the copyright holder on purpose) and fails when a file's count for a rule rises above `.ratchets/personal-data.json`: an absolute local path, a personal email address, the owner's GitHub handle used as a value, or a word from the machine-local term list. Existing hits are baselined, not fixed, and the counts only shrink; lower them with `fleet_ratchets.personal_data_ratchet --update-baseline` on a machine that holds the term list. A finding is reported as file, line and rule, never the matched text. The term list (`~/.config/personal-data/terms.toml`, or the file `PERSONAL_DATA_TERMS` names) is never committed or printed; without it the term rules are unknown and the stage is NOT CONFIRMED. It reads the whole tree, so it is never path-routed. Mechanism and limits: project-scaffolding's `docs/ratchets/safety/personal-data-ratchet.md`.

## Docs ratchet

The docs ratchet compares `README.md` and `docs/**/*.md` with the committed `.docs-ratchet-baseline.json` and fails when the README grows past 40 KiB (or past its baselined size) or a file gains a history marker: an issue reference, a dated heading or a changelog heading. Docs state the present-tense why; history belongs to git, PRs and issues. Existing markers are baselined, not fixed; lower the baseline with `fleet_ratchets.docs_ratchet --update-baseline` in the PR that removes them. It reads the whole tree, so it is never path-routed, and the runner fails its exit 3 (the docs could not be scanned) as NOT CONFIRMED. Procedure and limits: project-scaffolding's `docs/ratchets/writing/docs-ratchet.md`.

## Design capture

Each e2e test that opens a distinct screen calls the vendored `surface(page, "<tab>.<surface>")` (`tests/e2e/_surface.py`). It is inert in the gate; `/design-review whatsapp-radar measure --e2e` arms it (via `DESIGN_SURFACE_CAPTURE`) to screenshot and measure those states in light and dark on a disposable instance (`scripts/design_review_synthetic.py`, the e2e autoboot's seeded throwaway DB), never the live app. A new test that opens a new surface should call `surface()` directly in its body, after its assertions.

## CI

The Mac Mini nightly is the one CI; there is no hosted workflow, so a PR or a push starts no run and the local gate is the per-change contract. It checks `main` when it has moved since the last green night, and every Sunday, configured by the `[ci.nightly]` table in `.fleet.toml`: the unit suite with `-m "not windows_only"`, then the e2e suite on WebKit with the iPhone projection, then an iOS Simulator smoke of `/`. A red night is reported as a `main's nightly gate is red` issue, which the next green night closes. A test that needs Windows (the PowerShell gate scripts, the named mutex, the console creation flags) carries `@pytest.mark.windows_only`; the local gate keeps running those. The runner's contract is the mac-runner page in project-scaffolding's `docs/`.

A slow host gets more headroom on every browser wait budget from `WR_E2E_TIMEOUT_SCALE` (unset, Playwright's native budgets apply). The WebKit/iPhone projection gets a bounded rerun in `tests/e2e/conftest.py`; Chromium does not.
