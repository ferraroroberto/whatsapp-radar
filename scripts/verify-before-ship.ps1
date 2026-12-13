# Pre-ship verification gate.
#
# Runs the full validation pipeline locally before a change is declared "done":
# byte-compile, ruff, the static, docs, comment, structure, instruction, doc-refs, dead-code, conventions, runtime-write and personal-data ratchets, mypy (strict), the offline
# pytest suite, then the Playwright e2e suite (Chromium + WebKit/iPhone) against a
# disposable webapp the script boots itself on a free port. The e2e stage is routed by
# scripts/classify_e2e.py against the [e2e] table in .fleet.toml: nothing for a
# diff with no browser surface, the smoke target for inert assets, a surface
# slice or the full suite otherwise. An unclassified path, an empty diff or a
# router failure runs the full suite and prints why.
#
# Usage:
#   powershell -File scripts\verify-before-ship.ps1
#
# -Classifier  router script to ask (default scripts\classify_e2e.py); a seam so
#              the fail-safe paths can be exercised with a stub.
# -RouteOnly   print the e2e routing decision and exit, running no stage.
#
# Exits non-zero on the first failure with the offending output left visible.
#
# The last stdout line of a run is `GATE-RESULT: PASS` or `GATE-RESULT: FAIL`, on
# every path that can still run code (a pass, a failed stage, a missing .venv, an
# unhandled error). A pipeline reports its last command's status, so
# `... | tail -40` turns a red run green: do not pipe the gate when its exit code
# matters, and a caller that cannot avoid a pipe asserts on that line. A run with
# no such line is not a pass. -RouteOnly runs no stage and prints no verdict.

param(
    [string]$Classifier = "scripts\classify_e2e.py",
    [switch]$RouteOnly
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repoRoot ".venv\Scripts\python.exe"
$sw = [System.Diagnostics.Stopwatch]::StartNew()

# gate-verdict:begin
# The verdict is the last stdout line of every path that can still run code. A
# terminating error under the "Stop" preference above would otherwise print to
# stderr only and exit 1, leaving a piped caller an empty, apparently clean run,
# so the trap reports it on stdout first. Exit codes stay 0 (pass) and 1 (fail).
function Write-GateResult($verdict) {
    Write-Host "GATE-RESULT: $verdict"
}

function Complete-Gate([int]$Code) {
    Write-GateResult $(if ($Code -eq 0) { "PASS" } else { "FAIL" })
    exit $Code
}

trap {
    Write-Host ""
    Write-Host "[FAIL] the gate aborted on an unhandled error:" -ForegroundColor Red
    Write-Host ("       {0}" -f $_.Exception.Message) -ForegroundColor Red
    Complete-Gate 1
}
# gate-verdict:end

# e2e-timing:begin
# Timing source for the e2e audit (.fleet.toml [e2e] junit_xml): the JUnit XML
# of the last full-tier browser run. A linked worktree is removed after its PR,
# so a green run is also copied to the primary checkout, written aside and moved
# into place so a reader never sees half a file. E2E_JUNIT_PUBLISH=0 keeps it
# local. A copy that fails warns and never fails the gate: it checks nothing.
$e2eJunit = "data/logs/e2e-junit.xml"

function Publish-E2eJunit([string]$Report) {
    if ($env:E2E_JUNIT_PUBLISH -eq "0") { return }
    try {
        $common = git rev-parse --path-format=absolute --git-common-dir
        if ($LASTEXITCODE -ne 0 -or -not $common) { throw "git could not name the primary checkout" }
        $source = [IO.Path]::GetFullPath((Join-Path (Get-Location).Path $Report))
        $target = [IO.Path]::GetFullPath((Join-Path (Split-Path $common -Parent) $Report))
        if ($source -eq $target) { return }
        New-Item -ItemType Directory -Force (Split-Path $target -Parent) | Out-Null
        Copy-Item -LiteralPath $source -Destination "$target.$PID.tmp" -Force
        Move-Item -LiteralPath "$target.$PID.tmp" -Destination $target -Force
        Write-Host "e2e timing copied to $target" -ForegroundColor DarkGray
    } catch {
        Write-Host "[WARN] e2e timing not copied to the primary checkout: $($_.Exception.Message)" -ForegroundColor Yellow
    }
}
# e2e-timing:end

function Fail($message) {
    Write-Host ""
    Write-Host "[X] $message" -ForegroundColor Red
    Write-Host ("Failed after {0:n1}s." -f $sw.Elapsed.TotalSeconds) -ForegroundColor Red
    Complete-Gate 1
}

if (-not (Test-Path $python)) {
    Fail ".venv missing -- run setup.bat first."
}

# Ask the router what the diff needs. Every way of not getting a usable answer
# (non-zero exit, no E2E_TIER line, an unknown tier, no target) resolves to the
# full suite with the reason printed -- uncertainty never narrows what runs.
# An empty browser list means "the suite default", which here is both projections.
function Get-E2ERoute {
    $route = @{ Tier = "full"; Target = "tests/e2e"; Browsers = "chromium,webkit"; Reason = "" }
    try {
        $out = & $python $Classifier
        $code = $LASTEXITCODE
    }
    catch {
        $route.Reason = "router could not run ($($_.Exception.Message)) -- running the full suite (fail-safe)"
        return $route
    }
    if ($code -ne 0) {
        $route.Reason = "router failed (exit $code) -- running the full suite (fail-safe)"
        return $route
    }
    $kv = @{}
    foreach ($line in $out) {
        if ($line -match '^(E2E_[A-Z_]+)=(.*)$') { $kv[$matches[1]] = $matches[2] }
    }
    $tier = $kv["E2E_TIER"]
    if (-not $tier) {
        $route.Reason = "router gave no E2E_TIER verdict -- running the full suite (fail-safe)"
    } elseif ($tier -notin @("skip", "static", "surface", "full")) {
        $route.Reason = "router gave unknown tier '$tier' -- running the full suite (fail-safe)"
    } elseif ($tier -ne "skip" -and -not $kv["E2E_PYTEST_TARGET"]) {
        $route.Reason = "router gave tier '$tier' without a pytest target -- running the full suite (fail-safe)"
    } else {
        $route.Tier = $tier
        $route.Target = $kv["E2E_PYTEST_TARGET"]
        if ($kv["E2E_BROWSERS"]) { $route.Browsers = $kv["E2E_BROWSERS"] }
        $route.Reason = $kv["E2E_REASON"]
    }
    return $route
}

$env:PYTHONUTF8 = "1"
Push-Location $repoRoot

. (Join-Path $PSScriptRoot "box_lock_gate.ps1"); Enter-BoxLockGate
try {
    $e2e = Get-E2ERoute
    if ($RouteOnly) {
        Write-Host "E2E_ROUTE tier=$($e2e.Tier) target=$($e2e.Target) browsers=$($e2e.Browsers)"
        Write-Host "E2E_ROUTE reason=$($e2e.Reason)"
        exit 0
    }

    Write-Host "==> py_compile (app, src, tests, scripts)..." -ForegroundColor Cyan
    & $python -m compileall -q app src tests scripts
    if ($LASTEXITCODE -ne 0) { Fail "byte-compile failed." }

    Write-Host "==> ruff..." -ForegroundColor Cyan
    & $python -m ruff check .
    if ($LASTEXITCODE -ne 0) { Fail "ruff failed." }

    # Whole tree, never path-routed. Calls the wrapper, not the script: the wrapper
    # fails the script's exit 3 (a detector could not run) as NOT CONFIRMED, never
    # a pass or a skip (tests/test_static_ratchet_gate.py pins it).
    Write-Host "==> static ratchet (new duplicate block / unused import or variable)..." -ForegroundColor Cyan
    & $python -m scripts.static_ratchet_gate
    if ($LASTEXITCODE -ne 0) { Fail "static ratchet failed or was NOT CONFIRMED." }

    # Whole tree too. Same wrapper contract: the docs ratchet's exit 3 (could not
    # scan) fails as NOT CONFIRMED (tests/test_docs_ratchet_gate.py pins it).
    Write-Host "==> docs ratchet (README size / new history marker in README or docs)..." -ForegroundColor Cyan
    & $python -m scripts.docs_ratchet_gate
    if ($LASTEXITCODE -ne 0) { Fail "docs ratchet failed or was NOT CONFIRMED." }

    # Whole tree too. The comment ratchet's exit 3 (a file it cannot scan) fails as
    # NOT CONFIRMED (tests/test_comment_ratchet_gate.py pins it).
    Write-Host "==> comment ratchet (no new issue reference in a code comment)..." -ForegroundColor Cyan
    & $python -m scripts.comment_ratchet_gate
    if ($LASTEXITCODE -ne 0) { Fail "comment ratchet failed or was NOT CONFIRMED." }

    # Whole tree too: a directory count needs every file. The structure ratchet's exit 3
    # (git unusable, an unparseable file, an unknown shape) fails as NOT CONFIRMED
    # (tests/test_structure_ratchet_gate.py pins it).
    Write-Host "==> structure ratchet (file / function / directory size, src -> app imports, root layout)..." -ForegroundColor Cyan
    & $python -m scripts.structure_ratchet_gate
    if ($LASTEXITCODE -ne 0) { Fail "structure ratchet failed or was NOT CONFIRMED." }

    # Whole tree too: CLAUDE.md's reader depends on AGENTS.md. The instruction ratchet's
    # exit 3 (git unusable, an unreadable file) fails as NOT CONFIRMED
    # (tests/gates/test_instruction_ratchet_gate.py pins it).
    Write-Host "==> instruction ratchet (no new lint hit or size-cap breach in CLAUDE.md / AGENTS.md)..." -ForegroundColor Cyan
    & $python -m scripts.instruction_ratchet_gate
    if ($LASTEXITCODE -ne 0) { Fail "instruction ratchet failed or was NOT CONFIRMED." }

    # Whole tree too: a code change can strand a doc reference without touching the doc. The
    # doc-refs ratchet's exit 3 (git unusable, a non-UTF-8 doc, an unclosed fence) fails as
    # NOT CONFIRMED (tests/gates/test_doc_refs_ratchet_gate.py pins it).
    Write-Host "==> doc refs ratchet (no doc names a path, module or link that does not exist)..." -ForegroundColor Cyan
    & $python -m scripts.doc_refs_ratchet_gate
    if ($LASTEXITCODE -ne 0) { Fail "doc refs ratchet failed or was NOT CONFIRMED." }

    # Whole tree too: deleting the last caller in one file strands a definition in another.
    # The dead-code ratchet's exit 3 (git unusable, a Python file that cannot be read or
    # parsed) fails as NOT CONFIRMED (tests/gates/test_dead_code_ratchet_gate.py pins it).
    Write-Host "==> dead code ratchet (no function, class or method nothing refers to)..." -ForegroundColor Cyan
    & $python -m scripts.dead_code_ratchet_gate
    if ($LASTEXITCODE -ne 0) { Fail "dead code ratchet failed or was NOT CONFIRMED." }

    # Whole tree too: a rule added to `rules` must see every file. The conventions ratchet's
    # exit 3 (git unusable, a Python file that cannot be read or parsed) fails as NOT
    # CONFIRMED (tests/gates/test_conventions_ratchet_gate.py pins it).
    Write-Host "==> conventions ratchet (no new console-window spawn, print or drive-path hit)..." -ForegroundColor Cyan
    & $python -m scripts.conventions_ratchet_gate
    if ($LASTEXITCODE -ne 0) { Fail "conventions ratchet failed or was NOT CONFIRMED." }

    # Whole tree too: runtime output (logs, run records, databases) belongs under data/ or the
    # runtime root, never beside the code. Exit 3 (a write target it could not resolve, git
    # unusable, a Python file that does not parse) fails as NOT CONFIRMED
    # (tests/gates/test_runtime_write_ratchet_gate.py pins it).
    Write-Host "==> runtime write ratchet (no new write target under a code folder)..." -ForegroundColor Cyan
    & $python -m scripts.runtime_write_ratchet_gate
    if ($LASTEXITCODE -ne 0) { Fail "runtime write ratchet failed or was NOT CONFIRMED." }

    # Whole tree too: a web control with no constant tracking id, a <dialog> with no
    # data-track-view, a built id, or an app that does not reach its usage log. Exit 3 (a file
    # that cannot be read, or JS that never closes) fails as NOT CONFIRMED
    # (tests/gates/test_usage_track_ratchet_gate.py pins it).
    Write-Host "==> usage track ratchet (tracked controls, sheets and ids, usage log wired)..." -ForegroundColor Cyan
    & $python -m scripts.usage_track_ratchet_gate
    if ($LASTEXITCODE -ne 0) { Fail "usage track ratchet failed or was NOT CONFIRMED." }

    # Whole tree too: a surface root with no constant data-surface id, an id with no entry in
    # docs/ux-surfaces.yaml, an entry no element carries, one id on two surfaces, a link to no
    # entry, or a docs/ux-surface-map.md page not regenerated from the map. Exit 3 fails as
    # NOT CONFIRMED (tests/gates/test_ux_surface_ratchet_gate.py pins it).
    Write-Host "==> ux surface ratchet (data-surface ids held to the surface map)..." -ForegroundColor Cyan
    & $python -m scripts.ux_surface_ratchet_gate
    if ($LASTEXITCODE -ne 0) { Fail "ux surface ratchet failed or was NOT CONFIRMED." }

    # Design lint: a new design-system contract finding, or a vendored UI file edited here, fails the ship; exit 3 (not confirmed) fails too.
    Write-Host "==> design lint ratchet (design contracts, vendored bytes)..." -ForegroundColor Cyan
    & $python "scripts/design_lint_ratchet.py"
    if ($LASTEXITCODE -ne 0) { Fail "design lint ratchet failed or was NOT CONFIRMED." }

    # Whole tree too: a fixed-rate browser poll that reaches the server, a poll under 2 s, a fast
    # unwatched server loop, a directory walk in a handler, a default-pool submit, or a web app
    # without the timing middleware. Exit 3 (git unusable, a file that cannot be read or parsed)
    # fails as NOT CONFIRMED (tests/gates/test_request_budget_ratchet_gate.py pins it).
    Write-Host "==> request budget ratchet (polls, fast loops, default pool, timing middleware)..." -ForegroundColor Cyan
    & $python -m scripts.request_budget_ratchet_gate
    if ($LASTEXITCODE -ne 0) { Fail "request budget ratchet failed or was NOT CONFIRMED." }

    # Whole tree too: a test that needs Windows (a win32 module, ctypes.windll, os.startfile, a
    # console flag, a planted .exe under a fake ProgramFiles) without the windows_only marker the
    # Mac nightly deselects. Exit 3 fails as NOT CONFIRMED
    # (tests/gates/test_windows_only_ratchet_gate.py pins it).
    Write-Host "==> windows only ratchet (tests that need Windows carry the marker)..." -ForegroundColor Cyan
    & $python -m scripts.windows_only_ratchet_gate
    if ($LASTEXITCODE -ne 0) { Fail "windows only ratchet failed or was NOT CONFIRMED." }

    # A declared probe with no per-platform fake, or changed against origin/main with no change to
    # a test that imports it. A probe-touching diff prints MAC_NIGHTLY: unverified. Exit 3 (git
    # unusable, no merge base, a file that cannot be read or parsed) fails as NOT CONFIRMED
    # (tests/gates/test_probe_fake_ratchet_gate.py pins it).
    Write-Host "==> probe fake ratchet (process and port probes are faked per platform)..." -ForegroundColor Cyan
    & $python -m scripts.probe_fake_ratchet_gate
    if ($LASTEXITCODE -ne 0) { Fail "probe fake ratchet failed or was NOT CONFIRMED." }

    Write-Host "==> glossary ratchet (no new use of an avoided word)..." -ForegroundColor Cyan
    & $python "scripts/glossary_ratchet.py"
    if ($LASTEXITCODE -ne 0) { Fail "glossary ratchet failed or was NOT CONFIRMED." }

    # Whole tree too: any tracked file can carry a local path, a personal email, the owner's
    # handle or a listed term. A finding is file, line and rule, never the text. Exit 3 (no
    # term list, git unusable, a file that cannot be read) fails as NOT CONFIRMED
    # (tests/gates/test_personal_data_ratchet_gate.py pins it).
    Write-Host "==> personal data ratchet (no new personal data in tracked files)..." -ForegroundColor Cyan
    & $python -m scripts.personal_data_ratchet_gate
    if ($LASTEXITCODE -ne 0) { Fail "personal data ratchet failed or was NOT CONFIRMED." }

    # Opt-in via .fleet.toml [security_ratchet]. Maintained scanners (ruff bandit codes, Semgrep,
    # pip-audit) keyed into one baseline: exit 1 is a new High finding, or a new finding in a touched
    # file; exit 3 is "not confirmed" (a listed scanner missing or silent). Both fail.
    Write-Host "==> security ratchet..." -ForegroundColor Cyan
    & $python scripts/security_ratchet.py
    if ($LASTEXITCODE -eq 3) { Fail "security ratchet NOT CONFIRMED (exit 3) -- a listed scanner is not installed or did not answer." }
    if ($LASTEXITCODE -ne 0) { Fail "security ratchet failed (see findings above)." }

    Write-Host "==> mypy (strict, src + app)..." -ForegroundColor Cyan
    & $python -m mypy src app
    if ($LASTEXITCODE -ne 0) { Fail "mypy failed." }

    # Runtime write probe, first half: what already sits untracked or ignored under the code
    # folders, so the probe after the test runs names only what they wrote.
    $runtimeSnapshot = Join-Path ([IO.Path]::GetTempPath()) "runtime-write-snapshot-$PID.json"
    Write-Host "==> runtime write probe (snapshot)..." -ForegroundColor Cyan
    & $python scripts/runtime_write_ratchet.py --snapshot $runtimeSnapshot
    if ($LASTEXITCODE -ne 0) { Fail "runtime write probe could not take its snapshot (exit $LASTEXITCODE)." }

    Write-Host "==> pytest (offline unit suite)..." -ForegroundColor Cyan
    & $python -m pytest
    if ($LASTEXITCODE -ne 0) { Fail "unit pytest suite failed." }

    if ($e2e.Tier -eq "skip") {
        Write-Host "==> e2e routing: SKIP browser suite (no e2e surface touched)" -ForegroundColor Cyan
        Write-Host "    reason: $($e2e.Reason)"
        $e2eExit = 0
    }
    else {
        Write-Host "==> e2e routing: $($e2e.Tier)" -ForegroundColor Cyan
        Write-Host "    reason: $($e2e.Reason)"
        # A surface slice names several targets space-separated; pytest needs
        # each as its own argument.
        $e2eArgs = @($e2e.Target -split '\s+' | Where-Object { $_ }) + @("-q")
        foreach ($b in ($e2e.Browsers -split ',' | Where-Object { $_ })) {
            $e2eArgs += @("--browser", $b)
        }
        # A slice would overwrite the whole suite's timing with a few modules'.
        if ($e2e.Tier -eq "full") { $e2eArgs += "--junitxml=$e2eJunit" }
        Write-Host "==> pytest e2e ($($e2e.Tier): $($e2e.Target), $($e2e.Browsers); auto-booted)..." -ForegroundColor Cyan
        $env:WR_E2E_AUTOBOOT = "1"
        try {
            & $python -m pytest @e2eArgs
            $e2eExit = $LASTEXITCODE
        }
        finally {
            Remove-Item Env:\WR_E2E_AUTOBOOT -ErrorAction SilentlyContinue
        }
    }
    if ($e2eExit -ne 0) { Fail "Playwright e2e suite failed." }
    # Reached only when the suite passed: a red run's durations stay local.
    if ($e2e.Tier -eq "full") { Publish-E2eJunit $e2eJunit }

    if ($e2e.Tier -eq "skip") {
        Write-Host "[SKIP] request budget on webkit - no e2e surface touched" -ForegroundColor DarkGray
    }
    elseif ($e2e.Tier -eq "static") {
        Write-Host "[SKIP] request budget on webkit - an inert-asset diff runs only the smoke target" -ForegroundColor DarkGray
    }
    else {
        # The Mac nightly runs the request-budget tests on WebKit, which the Chromium
        # slice above never does. 0 passed; 4 (WebKit not installed) and 5 (the repo
        # has no budget test) are "not run", printed as such and never as a pass;
        # anything else, 3 (not confirmed) included, fails the gate.
        Write-Host "==> request budget on webkit..." -ForegroundColor Cyan
        $env:WR_E2E_AUTOBOOT = "1"
        try {
            & $python "scripts/tools/webkit_budget_check.py"
            $webkitBudget = $LASTEXITCODE
        }
        finally {
            Remove-Item Env:\WR_E2E_AUTOBOOT -ErrorAction SilentlyContinue
        }
        if ($webkitBudget -eq 4) {
            Write-Host "[NOT RUN] request budget on webkit - WebKit is not installed here, so the nightly's engine was not checked" -ForegroundColor Yellow
        }
        elseif ($webkitBudget -eq 5) {
            Write-Host "[NOT RUN] request budget on webkit - no request-budget test in this repo" -ForegroundColor Yellow
        }
        elseif ($webkitBudget -ne 0) {
            Fail "request budget on webkit failed (exit $webkitBudget): a budget test failed on WebKit, or the run could not be confirmed."
        }
    }

    # Runtime write probe, second half: any file the unit and e2e runs left under a code folder.
    Write-Host "==> runtime write probe..." -ForegroundColor Cyan
    & $python scripts/runtime_write_ratchet.py --probe $runtimeSnapshot
    $probeExit = $LASTEXITCODE
    if ($probeExit -eq 3) { Fail "runtime write probe NOT CONFIRMED (the snapshot could not be read)." }
    if ($probeExit -ne 0) { Fail "runtime write probe failed: the test runs left a file under a code folder." }
}
finally {
    Pop-Location
}

$sw.Stop()
Write-Host ""
Write-Host ("[OK] Ready to ship -- all checks passed in {0:n1}s." -f $sw.Elapsed.TotalSeconds) -ForegroundColor Green
Complete-Gate 0
