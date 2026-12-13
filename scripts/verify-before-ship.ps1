# Pre-ship verification gate.
#
# Runs the full validation pipeline locally before a change is declared "done":
# byte-compile, ruff, mypy (strict), every enabled gate ratchet and the offline
# pytest suite (both through scripts/run_ratchets.py), then the Playwright e2e
# suite (Chromium + WebKit/iPhone) against a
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

    Write-Host "==> mypy (strict, src + app)..." -ForegroundColor Cyan
    & $python -m mypy src app
    if ($LASTEXITCODE -ne 0) { Fail "mypy failed." }

    # Every enabled [<name>_ratchet] table in .fleet.toml, in stage order, then the unit
    # suite bracketed by the runtime write probe. Every stage reads the whole tree, so
    # none is path-routed. A stage's exit 3 fails as NOT CONFIRMED, never a pass or a skip.
    Write-Host "==> ratchets and pytest (offline unit suite)..." -ForegroundColor Cyan
    & $python scripts/run_ratchets.py --tests $python -m pytest
    if ($LASTEXITCODE -ne 0) { Fail "a ratchet or the unit suite failed or was NOT CONFIRMED (see the summary above)." }

    # The runner's probe covers the unit suite only; this pair covers the browser runs.
    $runtimeSnapshot = Join-Path ([IO.Path]::GetTempPath()) "runtime-write-snapshot-$PID.json"
    Write-Host "==> runtime write probe (snapshot, browser runs)..." -ForegroundColor Cyan
    & $python scripts/runtime_write_ratchet.py --snapshot $runtimeSnapshot
    if ($LASTEXITCODE -ne 0) { Fail "runtime write probe could not take its snapshot (exit $LASTEXITCODE)." }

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

    # Runtime write probe, second half: any file the browser runs left under a code folder.
    Write-Host "==> runtime write probe..." -ForegroundColor Cyan
    & $python scripts/runtime_write_ratchet.py --probe $runtimeSnapshot
    $probeExit = $LASTEXITCODE
    if ($probeExit -eq 3) { Fail "runtime write probe NOT CONFIRMED (the snapshot could not be read)." }
    if ($probeExit -ne 0) { Fail "runtime write probe failed: the browser runs left a file under a code folder." }
}
finally {
    Pop-Location
}

$sw.Stop()
Write-Host ""
Write-Host ("[OK] Ready to ship -- all checks passed in {0:n1}s." -f $sw.Elapsed.TotalSeconds) -ForegroundColor Green
Complete-Gate 0
