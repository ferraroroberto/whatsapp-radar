"""Unit tests for the diff-proportionate e2e classifier (#258).

Two jobs:

1. Prove the *mechanism* -- first-match-wins rule ordering, the STATIC/FULL/NONE
   tier maths across a mixed diff, and above all the **fail-safe**: an empty
   diff, an unmatched path, a missing/empty/invalid `[e2e]` table all route to
   the full suite. Uncertainty must never narrow coverage.
2. Act as the **anti-drift guard** for this repo's own declaration -- load the
   real `.fleet.toml` `[e2e]` block and assert representative paths land in the
   tier their rule intends, so a later edit that silently under-routes a real
   surface fails here.
"""

from __future__ import annotations

from pathlib import Path

from scripts.classify_e2e import (
    Category,
    E2EConfig,
    Rule,
    classify,
    load_config,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_FLEET_TOML = REPO_ROOT / ".fleet.toml"


# --------------------------------------------------------------- fail-safe core

def _cfg(*rules: Rule, **kw: object) -> E2EConfig:
    """A 'declared' config from explicit rules for mechanism tests."""
    return E2EConfig(rules=list(rules), source="declared", **kw)  # type: ignore[arg-type]


def test_missing_table_routes_full() -> None:
    cfg = E2EConfig(rules=[], source="missing")
    r = classify(["app/webapp/static/x.svg"], cfg)
    assert r.tier == "full"
    assert "fail-safe" in r.reasons[0]


def test_empty_table_routes_full() -> None:
    cfg = E2EConfig(rules=[], source="empty")
    assert classify(["src/foo.py"], cfg).tier == "full"


def test_invalid_toml_routes_full() -> None:
    cfg = E2EConfig(rules=[], source="invalid")
    assert classify(["docs/x.md"], cfg).tier == "full"


def test_empty_diff_routes_full() -> None:
    cfg = _cfg(Rule(tier=Category.NONE, prefix="src/"))
    r = classify([], cfg)
    assert r.tier == "full"
    assert "empty-diff" in r.reasons[0]


def test_unmatched_path_is_fail_safe_full() -> None:
    # A path matching no declared rule must escalate to full, not fall to skip.
    cfg = _cfg(Rule(tier=Category.NONE, prefix="src/"))
    r = classify(["totally/unknown/thing.xyz"], cfg)
    assert r.tier == "full"
    assert any("unclassified" in reason for reason in r.reasons)


# --------------------------------------------------------------- tier maths

def test_static_only_routes_static() -> None:
    cfg = _cfg(
        Rule(tier=Category.STATIC, prefix="static/", extensions=("svg",)),
        static_pytest_target="tests/e2e/webapp/test_smoke.py",
        static_browsers=("chromium",),
    )
    r = classify(["static/a.svg"], cfg)
    assert r.tier == "static"
    assert r.pytest_target == "tests/e2e/webapp/test_smoke.py"
    assert r.browsers == ["chromium"]


def test_none_only_routes_skip() -> None:
    cfg = _cfg(Rule(tier=Category.NONE, prefix="src/", extensions=("py",)))
    r = classify(["src/a.py"], cfg)
    assert r.tier == "skip"
    assert r.pytest_target == ""


def test_mixed_static_and_full_takes_full() -> None:
    cfg = _cfg(
        Rule(tier=Category.STATIC, prefix="static/", extensions=("svg",)),
        Rule(tier=Category.FULL, prefix="app/"),
    )
    assert classify(["static/a.svg", "app/x.py"], cfg).tier == "full"


def test_mixed_none_and_static_takes_static() -> None:
    cfg = _cfg(
        Rule(tier=Category.STATIC, prefix="static/", extensions=("svg",)),
        Rule(tier=Category.NONE, prefix="src/"),
    )
    assert classify(["static/a.svg", "src/x.py"], cfg).tier == "static"


def test_first_match_wins() -> None:
    # The more-specific STATIC rule is declared first, so an html under the
    # vendored dir is STATIC even though a later FULL rule also prefix-matches.
    cfg = _cfg(
        Rule(tier=Category.STATIC, prefix="app/webapp/static/_vendored/", extensions=("html",)),
        Rule(tier=Category.FULL, prefix="app/webapp/static/"),
    )
    assert classify(["app/webapp/static/_vendored/nav-tabs.html"], cfg).tier == "static"
    # ...but a .css under the same vendored dir misses the html-only STATIC
    # rule and falls through to the FULL prefix rule.
    assert classify(["app/webapp/static/_vendored/nav-tabs.css"], cfg).tier == "full"


def test_bare_rule_matches_nothing() -> None:
    # A rule with neither prefix/path/extensions must not match everything.
    cfg = _cfg(Rule(tier=Category.NONE))
    # 'src/a.py' matches no real rule -> fail-safe full, not skip.
    assert classify(["src/a.py"], cfg).tier == "full"


def test_backslash_paths_normalized() -> None:
    cfg = _cfg(Rule(tier=Category.NONE, prefix="src/", extensions=("py",)))
    assert classify(["src\\a.py"], cfg).tier == "skip"


# ------------------------------------------------ anti-drift guard (real .fleet.toml)

def test_real_fleet_toml_declares_usable_e2e_table() -> None:
    cfg = load_config(REAL_FLEET_TOML)
    assert cfg.source == "declared", (
        "this repo's .fleet.toml must declare a usable [e2e] table"
    )
    assert cfg.rules, "at least one [[e2e.rule]] must be declared"


def test_real_rules_route_representative_paths() -> None:
    """Representative paths land in the tier their rule intends.

    Fails loudly if a future edit to the .fleet.toml [e2e] block silently
    under-routes a real e2e surface (the anti-staleness requirement).
    """
    cfg = load_config(REAL_FLEET_TOML)

    def tier(*paths: str) -> str:
        return classify(list(paths), cfg).tier

    # Real browser surface -> full.
    assert tier("app/webapp/static/main.js") == "full"
    assert tier("app/webapp/static/styles/styles.css") == "full"
    assert tier("app/webapp/static/index.html") == "full"
    assert tier("app/webapp/static/_vendored/shell/nav/nav-tabs.css") == "full"
    assert tier("app/webapp/static/_vendored/shell/nav/nav-tabs.js") == "full"
    assert tier("app/webapp/routers/dashboard.py") == "full"
    assert tier("app/webapp/server.py") == "full"
    assert tier("app/tray/tray.py") == "full"
    assert tier("tests/e2e/conftest.py") == "full"
    assert tier("tests/e2e/webapp/test_smoke.py") == "surface"
    # Support code outside tests/e2e/ that the suite imports or runs under.
    assert tier("tests/helpers.py") == "full"
    assert tier("tests/conftest.py") == "full"

    # Inert static assets -> static.
    assert tier("app/webapp/static/icons/favicon.ico") == "static"
    assert tier("app/webapp/static/icons/icon-192.png") == "static"
    assert tier("app/webapp/static/_vendored/shell/icons/icons-sprite.html") == "static"

    # Backend / tooling / docs / meta -> skip (no browser impact of their own).
    assert tier("app/cli/main.py") == "skip"
    assert tier("src/analysis/classify/classifier.py") == "skip"
    assert tier("src/db/store.py") == "skip"
    assert tier("src/google_oauth/calendar_client.py") == "skip"
    assert tier("src/google_access.py") == "skip"
    assert tier("assets/sidecar/index.js") == "skip"
    assert tier("scripts/verify-before-ship.ps1") == "skip"
    assert tier("config/default.json") == "skip"
    assert tier("docs/google-access.md") == "skip"
    assert tier("assets/tray/icon.png") == "skip"
    assert tier(".github/workflows/e2e.yml") == "skip"
    assert tier("tests/connectors/test_gmail_connector.py") == "skip"
    assert tier("README.md") == "skip"
    assert tier("app/webapp/static/_vendored/controls/button/README.md") == "skip"
    assert tier(".ignore") == "skip"
    assert tier("CLAUDE.md") == "skip"
    assert tier(".fleet.toml") == "skip"
    assert tier(".ratchets/static.json") == "skip"
    assert tier(".ratchets/docs.json") == "skip"
    assert tier(".ratchets/comment.json") == "skip"
    assert tier(".ratchets/structure.json") == "skip"
    assert tier(".ratchets/instruction.json") == "skip"
    assert tier(".ratchets/doc-refs.json") == "skip"
    assert tier(".ratchets/dead-code.json") == "skip"
    assert tier(".ratchets/conventions.json") == "skip"
    assert tier(".ratchets/glossary.json") == "skip"
    assert tier("tray.bat") == "skip"

    # Mixed real diff (backend + fixture only) -> skip; add a webapp file -> full.
    assert tier(
        "tests/connectors/test_gmail_connector.py", "tests/connectors/test_multi_source_sync.py",
        ".github/workflows/main-gate-watch.yml",
    ) == "skip"
    assert tier(
        "tests/connectors/test_gmail_connector.py", "app/webapp/routers/dashboard.py",
    ) == "full"
