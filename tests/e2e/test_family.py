"""Family tab: the travel-block sheet's write capability and run controls, and the
rule sheets' Done / discard contract.

The travel blocks live in a sheet opened from the Travel blocks row, and every
other rule in a sheet opened from its row. The whole point of the travel sheet
is that a household member's calendar state is readable at a glance instead of
out of a log, so `unknown` must render as its own thing: not a green tick, not a
red cross, not an omitted row. The two run controls and the reasons a live sweep
is unavailable are driven the same way: in a real browser against a route-mocked
/api/family payload, with the state colours checked in both light and dark and
the rest in light only (their assertions are theme-free). No DB seeding, no
sweep, nothing mutating, hence `live_safe`. One test per flow, each phase a fresh
visit.

Every `/api/execution/**` request is aborted by a catch-all route registered
first, with only the two endpoints under test fulfilled on top of it. No test
here may reach a real backend: firing a real `calendar-scan` would spend Routes
quota and, out of dry run, write to real calendars.

Privacy: the mocked payload uses `example.com` placeholder calendars and
generic labels, never real household data, and the assertions are structural
(classes, glyph ids, computed colours) rather than content.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable
from typing import Any

import pytest
from playwright.sync_api import Browser, Page, Playwright, Route, expect

from tests.e2e._audit_runs import reset_page
from tests.e2e._rows import assert_borderless_rows
from tests.e2e._surface import surface

pytestmark = [pytest.mark.smoke, pytest.mark.live_safe]

_PAYLOAD = {
    "traffic": {
        "enabled": False, "api_key_set": True, "significant_delay_min": 15,
        "cadence_min": 30, "quiet_start_hour": 22, "quiet_end_hour": 7,
        "dedup_window_min": 180, "effective_dedup_window_min": 180,
        "origin_lookback_min": 120, "lookahead_hours": 3,
        "skip_leave_now_for_train": True, "train_keywords": ["train"],
        "last_check": None, "last_alert": None,
    },
    "family": {
        "enabled": True, "run_hour": 7, "home_address": "", "kids_home_time": "17:30",
        "responsible_by_weekday": {}, "childcare_windows": [],
        "unknown_scan_days": 7, "assessment_days": 2, "ask_missing_locations": True,
    },
    "calendars": [
        {"person": "parent-a", "calendar_id": "parent-a@example.com", "label": "Parent A"},
        {"person": "parent-b", "calendar_id": "parent-b@example.com", "label": "Parent B"},
        {"person": "parent-c", "calendar_id": "parent-c@example.com", "label": "Parent C"},
    ],
    "token_present": True,
    "travel_blocks": {
        "enabled": True,
        "dry_run": True,
        "horizon_days": 2,
        "min_home_dwell_min": 45,
        "title_template": "Commute",
        "max_title_template": 60,
        "write_token_present": True,
        "write_capability": [
            {"person": "parent-a", "label": "Parent A",
             "calendar_id": "parent-a@example.com", "state": "writable"},
            {"person": "parent-b", "label": "Parent B",
             "calendar_id": "parent-b@example.com", "state": "not_writable"},
            {"person": "parent-c", "label": "Parent C",
             "calendar_id": "parent-c@example.com", "state": "unknown"},
        ],
        "last_sweep": {
            "run_id": "db-1", "started_at": "2026-08-20T06:00:00+00:00", "status": "ok",
            "dry_run": True, "routes_calls": 3,
            "counts": {"desired": 4, "adds": 2, "deletes": 1,
                       "keeps": 1, "protected": 0, "failures": 1},
            "apply": {
                "status": "dry_run",
                "counts": {"inserted": 0, "deleted": 0, "kept": 1,
                           "skipped": 3, "backups": 0},
                "failures": 0,
            },
        },
        # Dry run is on in this payload, so the live control is unavailable and
        # says so (#276). The server refuses for the same reason regardless.
        "live_sweep_blockers": [
            {"code": "dry_run",
             "message": "Dry run is on, so a sweep plans only. "
                        "Turn it off and save before running a live sweep."},
        ],
    },
    "runs": [],
}


def _payload(**travel_blocks: Any) -> dict[str, Any]:
    """A copy of the sanitized payload with travel-block keys overridden."""
    out = copy.deepcopy(_PAYLOAD)
    out["travel_blocks"].update(copy.deepcopy(travel_blocks))
    return out


def _open_family(page: Page, base_url: str, payload: dict[str, Any] | None = None) -> None:
    # Nothing under /api/execution may reach the server from this file. The
    # catch-all goes on first so a later, more specific route wins (Playwright
    # matches most-recently-registered first) and anything unforeseen aborts
    # rather than firing a real calendar-scan.
    page.route("**/api/execution/**", lambda route: route.abort())
    page.route("**/api/family", lambda route: route.fulfill(json=payload or _PAYLOAD))
    _show_family(page, base_url)


def _show_family(page: Page, base_url: str, *, travel: bool = True) -> None:
    page.goto(base_url)
    page.wait_for_selector("#tabFamily", state="attached")
    page.locator("#tabFamily").click()
    page.wait_for_selector("#paneFamily", state="visible")
    # The rows fill once /api/family answers; the travel sheet opens from its row.
    expect(page.locator('#paneFamily [data-value="travel"]')).not_to_be_empty()
    if travel:
        page.locator("#familyTravelRow").click()
        expect(page.locator("#familyTravelCard")).to_be_visible()


def _no_overflow(page: Page) -> list[str]:
    return page.evaluate(
        """
        () => {
          const vw = window.innerWidth;
          const bad = [];
          document.querySelectorAll('#familyTravelCard *').forEach((el) => {
            const r = el.getBoundingClientRect();
            if (r.width > 0 && r.right > vw + 0.5) bad.push(String(el.className));
          });
          return bad;
        }
        """
    )


# TOUCH-01 / TOUCH-02 / COMP-02 (#376), structural only: every visible input
# and select is at least 44px tall, no two switches' 44px vertical target bands
# overlap in the same column, and no glyph is drawn under the 16px inline icon
# token.
_TOUCH_OFFENDERS = """(roots) => {
    const bad = [];
    const shown = (el) => el.getClientRects().length > 0
        && getComputedStyle(el).visibility !== 'hidden';
    for (const root of roots) {
        const scope = document.querySelector(root);
        if (!scope || !shown(scope)) continue;
        for (const el of scope.querySelectorAll('input:not([type=hidden]), select')) {
            if (!shown(el)) continue;
            const h = el.getBoundingClientRect().height;
            const tag = el.tagName.toLowerCase();
            if (h < 43.5) bad.push(root + ' short ' + tag + ' ' + Math.round(h));
        }
        for (const el of scope.querySelectorAll('svg.icon')) {
            if (!shown(el)) continue;
            const w = el.getBoundingClientRect().width;
            if (w < 15.5) bad.push(root + ' small glyph ' + Math.round(w));
        }
        const bands = [...scope.querySelectorAll('[role=switch]')].filter(shown).map((el) => {
            const r = el.getBoundingClientRect();
            const cy = r.top + r.height / 2;
            return [Math.min(r.top, cy - 22), Math.max(r.bottom, cy + 22), Math.round(r.left)];
        }).sort((a, b) => a[0] - b[0]);
        for (let i = 1; i < bands.length; i++) {
            const [top, , left] = bands[i];
            const [, prevBottom, prevLeft] = bands[i - 1];
            if (Math.abs(left - prevLeft) < 60 && top < prevBottom - 0.5) {
                bad.push(root + ' overlapping switch targets at ' + Math.round(top));
            }
        }
    }
    return bad;
}"""


def _touch_offenders(page: Page, *roots: str) -> list[str]:
    return page.evaluate(_TOUCH_OFFENDERS, list(roots))


def _glyph(page: Page, selector: str) -> str:
    return page.evaluate(
        "(sel) => document.querySelector(sel).querySelector('use').getAttribute('href')",
        selector,
    )


def _color(page: Page, selector: str) -> str:
    return page.evaluate(
        "(sel) => getComputedStyle(document.querySelector(sel)).color", selector
    )


def _unknown_write_capability_is_its_own_visible_state(page: Page, color_scheme: str) -> None:
    page.emulate_media(color_scheme=color_scheme)
    card = page.locator("#familyTravelCard")
    expect(card).to_be_visible()

    # All three calendars are listed — an unresolved probe is never dropped.
    rows = page.locator("#familyTravelBlocks .tb-cap-row")
    expect(rows).to_have_count(3)
    expect(rows.nth(2)).to_contain_text("Parent C")
    expect(rows.nth(2)).to_contain_text("Unknown")

    writable = "#familyTravelBlocks .tb-cap--writable"
    refused = "#familyTravelBlocks .tb-cap--not-writable"
    unknown = "#familyTravelBlocks .tb-cap--unknown"
    for selector in (writable, refused, unknown):
        expect(page.locator(selector)).to_have_count(1)

    # Distinct glyph: never the tick, never the cross.
    assert _glyph(page, unknown) not in {_glyph(page, writable), _glyph(page, refused)}
    assert _glyph(page, unknown) not in {"#i-check", "#i-x"}

    # Distinct colour in both themes...
    colors = {_color(page, writable), _color(page, refused), _color(page, unknown)}
    assert len(colors) == 3, f"the three states share a colour in {color_scheme}: {colors}"

    # ...and distinct with colour stripped out: only `unknown` is dashed.
    styles = page.evaluate(
        """
        (sels) => sels.map((s) => getComputedStyle(document.querySelector(s)).borderTopStyle)
        """,
        [writable, refused, unknown],
    )
    assert styles == ["solid", "solid", "dashed"], styles

    overflowing = _no_overflow(page)
    assert overflowing == [], f"travel-block card overflows 390px: {overflowing}"

    # TOUCH-01 / TOUCH-02 / COMP-02 at phone width: the page and the open sheet.
    offenders = _touch_offenders(page, "#paneFamily", "#familyTravelCard")
    assert offenders == [], f"Family touch targets: {offenders}"


def _dry_run_mode_is_unmistakable(page: Page) -> None:
    """A sweep that plans but does not write must not read like one that writes."""
    banner = page.locator("#familyTravelBlocks .tb-mode")
    expect(banner).to_have_class("tb-mode tb-mode--dry")
    expect(banner).to_contain_text("Dry run")
    expect(banner).to_contain_text("Nothing is written to any calendar.")
    # The last sweep says so too, independently of the current setting.
    expect(page.locator("#familyTravelBlocks")).to_contain_text("planned only, nothing written")
    # The traffic group (enable, cadence, Check now) lives in this pane since #373.
    expect(page.locator("#paneFamily #execTrafficCard")).to_have_count(1)
    expect(page.locator("#paneFamily #execTrafficRunLive")).to_have_count(1)
    expect(page.locator('#paneFamily [data-sheet="cadence"]')).to_have_count(1)
    # The page row reads the server's mode, not a draft.
    expect(page.locator('#paneFamily [data-value="travel"]')).to_have_text("Dry run")


# --------------------------------------------------- run controls (#276)

# Distinct from the payload's own sweep (4 legs / 2 adds) so "the card
# re-read /api/family" is provable from the rendered numbers alone — no
# timestamp comparison, which would depend on the browser's time zone.
_AFTER_SWEEP = {
    "run_id": "db-9", "started_at": "2026-08-21T12:00:00+00:00", "status": "ok",
    "dry_run": True, "routes_calls": 2,
    "counts": {"desired": 7, "adds": 5, "deletes": 1,
               "keeps": 1, "protected": 1, "failures": 1},
    "apply": None,
}

_FINISHED_RUN = {
    "kind": "calendar-scan",
    "run_id": "fs-1",
    "status": "completed",
    "mode": "dry_run",
    "started_at": "2026-08-21T12:00:00+00:00",
    "finished_at": "2026-08-21T12:00:20+00:00",
    "error": None,
    "result": {
        "kind": "calendar-scan",
        "status": "ok",
        "travel_blocks": {
            "status": "ok",
            "dry_run": True,
            "routes_calls": 2,
            "counts": {"desired": 7, "adds": 5, "deletes": 1,
                       "keeps": 1, "protected": 1, "failures": 1},
        },
    },
}


def _drive_sweep(
    page: Page,
    base_url: str,
    *,
    posted: list[dict[str, Any]],
    run_status: int = 200,
    after: dict[str, Any] | None = None,
) -> None:
    """Open the Family tab with the two execution endpoints the card uses mocked.

    ``after`` is the ``last_sweep`` the *next* /api/family read returns once the
    run has been posted — keyed on the POST actually happening, not on a call
    count, so a boot-time re-read can't hand the test its own answer early.
    """
    fired = {"run": False}

    def on_family(route: Route) -> None:
        if fired["run"] and after is not None:
            route.fulfill(json=_payload(last_sweep=after))
            return
        route.fulfill(json=_PAYLOAD)

    def on_run(route: Route) -> None:
        fired["run"] = True
        posted.append(json.loads(route.request.post_data or "{}"))
        if run_status != 200:
            route.fulfill(status=run_status, json={"detail": "a run is already in progress"})
            return
        route.fulfill(json={"kind": "calendar-scan", "run_id": "fs-1"})

    page.route("**/api/execution/**", lambda route: route.abort())
    page.route("**/api/execution/runs**", lambda route: route.fulfill(
        json={"active": None, "runs": [_FINISHED_RUN], "skipped_count": 0}
    ))
    page.route("**/api/execution/run", on_run)
    page.route("**/api/family", on_family)
    _show_family(page, base_url)


def _live_sweep_control_is_unavailable_with_a_stated_reason(page: Page) -> None:
    """Not a silent grey-out: the button is off *and* the card says why.

    The stated reason also says what the button is not — a courtesy, never the
    thing standing between a click and a calendar write.
    """
    buttons = page.locator("#familyTravelCard .tb-actions > button")
    expect(buttons).to_have_count(2)
    expect(buttons.nth(0)).to_contain_text("Rehearse")
    expect(buttons.nth(1)).to_contain_text("Run sweep")
    expect(buttons.nth(0)).to_be_enabled()
    expect(buttons.nth(1)).to_be_disabled()

    card = page.locator("#familyTravelCard")
    expect(card).to_contain_text("A live sweep is unavailable")
    expect(card).to_contain_text("this button is not what is stopping it")
    expect(card).to_contain_text("Dry run is on")

    overflowing = _no_overflow(page)
    assert overflowing == [], f"run controls overflow 390px: {overflowing}"
    surface(page, "family.travel-live-blocked")


def _live_sweep_control_is_available_once_every_gate_clears(page: Page, base_url: str) -> None:
    _open_family(page, base_url, _payload(dry_run=False, live_sweep_blockers=[]))
    buttons = page.locator("#familyTravelCard .tb-actions > button")
    expect(buttons.nth(1)).to_be_enabled()
    expect(page.locator("#familyTravelCard")).not_to_contain_text("A live sweep is unavailable")
    surface(page, "family.travel-live-ready")


def _rehearse_fires_a_dry_run_calendar_scan_and_refreshes_the_card(
    page: Page, base_url: str
) -> None:
    """One POST of the existing verb, with no travel-blocks-only endpoint.

    And "Last sweep" moves without a page reload, which is the only way the
    operator can tell the run they just asked for is the one they are reading.
    """
    posted: list[dict[str, Any]] = []
    _drive_sweep(page, base_url, posted=posted, after=_AFTER_SWEEP)

    blocks = page.locator("#familyTravelBlocks")
    expect(blocks).to_contain_text("4 leg(s) · 2 add")
    sheet = page.locator("#familyTravelCard")
    sheet.locator(".tb-actions > button").nth(0).click()

    status = sheet.locator(".tb-run-status")
    expect(status).to_contain_text("Sweep finished", timeout=15_000)
    expect(status).to_contain_text("planned only, nothing written")
    expect(status).to_contain_text("1 left alone")

    assert posted == [{"action": "calendar-scan", "mode": "dry_run"}]
    expect(blocks).to_contain_text("7 leg(s) · 5 add")
    surface(page, "family.travel-rehearsed")


def _a_concurrent_run_renders_as_already_running(page: Page, base_url: str) -> None:
    """409 is the single-flight guard working, not a failure."""
    posted: list[dict[str, Any]] = []
    _drive_sweep(page, base_url, posted=posted, run_status=409)

    page.locator("#familyTravelCard .tb-actions > button").nth(0).click()
    status = page.locator("#familyTravelCard .tb-run-status")
    expect(status).to_contain_text("already in progress", timeout=15_000)
    expect(status).not_to_contain_text("Could not start")
    expect(status).not_to_have_class(re.compile("tb-run-status--error"))
    # The control comes back — a busy queue is temporary, not terminal.
    expect(page.locator("#familyTravelCard .tb-actions > button").nth(0)).to_be_enabled()
    surface(page, "family.travel-already-running")


def _a_gated_sweep_reads_as_gated_never_as_zeros(page: Page, base_url: str) -> None:
    """`dry_run: null` / `counts: null` must not be painted as a clean sweep."""
    page.set_viewport_size({"width": 390, "height": 844})
    _open_family(page, base_url, _payload(last_sweep={
        "run_id": "db-4", "started_at": "2026-08-20T12:00:00+00:00",
        "status": "disabled", "dry_run": None, "routes_calls": 0,
        "counts": None, "apply": None,
    }))

    card = page.locator("#familyTravelBlocks")
    expect(card).to_contain_text("gated — travel blocks are off")
    expect(card).to_contain_text("No plan was computed")
    expect(card).not_to_contain_text("0 add")
    expect(card).not_to_contain_text("planned only, nothing written")

    overflowing = _no_overflow(page)
    assert overflowing == [], f"gated sweep overflows 390px: {overflowing}"
    surface(page, "family.travel-gated")


def test_travel_block_sheet_states_controls_and_run_outcomes(page: Page, base_url: str) -> None:
    # Phone-first surface: the badge + its explanatory line have to fit the
    # narrowest supported width, where a pill next to long text is most likely
    # to push the pane sideways.
    page.set_viewport_size({"width": 390, "height": 844})
    _open_family(page, base_url)
    for color_scheme in ("dark", "light"):
        _unknown_write_capability_is_its_own_visible_state(page, color_scheme)
    surface(page, "family.travel")
    _dry_run_mode_is_unmistakable(page)
    _live_sweep_control_is_unavailable_with_a_stated_reason(page)

    for phase in (
        _live_sweep_control_is_available_once_every_gate_clears,
        _rehearse_fires_a_dry_run_calendar_scan_and_refreshes_the_card,
        _a_concurrent_run_renders_as_already_running,
        _a_gated_sweep_reads_as_gated_never_as_zeros,
    ):
        reset_page(page)
        phase(page, base_url)


# ------------------------------------------------ rule sheets


def _family_with_posts(page: Page, base_url: str, posted: list[dict[str, Any]],
                       *, reject: str | None = None) -> None:
    """Family on the sanitized payload; POSTs are captured, never sent.

    ``reject`` answers every POST with a 400 naming a field, as the server does
    for an invalid value.
    """

    def on_family(route: Route) -> None:
        if route.request.method == "POST":
            posted.append(json.loads(route.request.post_data or "{}"))
            if reject:
                route.fulfill(status=400, json={"detail": reject})
                return
        route.fulfill(json=_PAYLOAD)

    page.route("**/api/execution/**", lambda route: route.abort())
    page.route("**/api/family", on_family)
    _show_family(page, base_url, travel=False)


def _week_sheet_commits_on_done_and_close_discards(page: Page, base_url: str) -> None:
    """One row, one sheet, one partial POST on Done; Close sends nothing."""
    page.set_viewport_size({"width": 390, "height": 844})
    posted: list[dict[str, Any]] = []
    _family_with_posts(page, base_url, posted)

    sheet = page.locator("#familySheet")
    page.locator('#paneFamily [data-sheet="duty"]').click()
    expect(sheet).to_be_visible()
    # Four options (nobody + three calendars) fit a segmented control per day.
    pickers = sheet.locator(".family-day .segmented")
    expect(pickers).to_have_count(7)
    expect(pickers.nth(0).locator(".segmented-item")).to_have_count(4)
    offenders = _touch_offenders(page, "#familySheet")
    assert offenders == [], f"week sheet touch targets: {offenders}"
    surface(page, "family.duty")

    # Close discards: an edit then the close button posts nothing.
    pickers.nth(0).locator(".segmented-item").nth(1).click()
    page.locator("#familySheetClose").click()
    expect(sheet).to_be_hidden()
    assert posted == []

    # Reopened, the sheet starts from the server's values again.
    page.locator('#paneFamily [data-sheet="duty"]').click()
    first = page.locator("#familySheet .family-day .segmented").nth(0).locator(".segmented-item")
    expect(first.nth(0)).to_have_attribute("aria-pressed", "true")
    first.nth(1).click()
    page.locator("#familySheetDone").click()
    expect(sheet).to_be_hidden()
    expect(page.locator("#toast")).to_contain_text("saved")
    assert len(posted) == 1
    assert list(posted[0]) == ["responsible_by_weekday"]
    week = posted[0]["responsible_by_weekday"]
    assert list(week) == ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    assert week["Mon"] == _PAYLOAD["calendars"][0]["person"]
    assert [week[d] for d in ("Tue", "Wed", "Thu", "Fri", "Sat", "Sun")] == [""] * 6


def _a_rejected_value_keeps_the_sheet_open_naming_the_field(page: Page, base_url: str) -> None:
    posted: list[dict[str, Any]] = []
    _family_with_posts(page, base_url, posted, reject="kids_home_time must be HH:MM")

    page.locator('#paneFamily [data-sheet="kids"]').click()
    sheet = page.locator("#familySheet")
    assert_borderless_rows(page, "#familySheet")
    sheet.locator("input[type=time]").fill("06:15")
    page.locator("#familySheetDone").click()

    error = page.locator("#familySheetError")
    expect(error).to_be_visible()
    expect(error).to_contain_text("kids_home_time")
    expect(sheet).to_be_visible()
    assert posted == [{"kids_home_time": "06:15"}]
    # The dismissal rule is stated in the sheet itself.
    expect(sheet).to_contain_text("Close discards your changes")
    surface(page, "family.sheet-error")


def _a_refused_number_stays_under_its_row_and_saves_nothing(page: Page, base_url: str) -> None:
    posted: list[dict[str, Any]] = []
    _family_with_posts(page, base_url, posted)

    page.locator('#paneFamily [data-sheet="quiet"]').click()
    sheet = page.locator("#familySheet")
    assert_borderless_rows(page, "#familySheet")
    sheet.locator(".settings-row-input").first.fill("99")
    page.locator("#familySheetDone").click()

    expect(sheet.locator(".row-control-error").first).to_have_text("Enter a whole number from 0 to 23")
    expect(sheet).to_be_visible()
    assert posted == []


def _open_family_with_two_new_windows(page, base_url: str, scaled: Callable[[float], int]) -> None:
    page.goto(base_url)
    page.wait_for_selector("#tabFamily", state="attached")
    page.locator("#tabFamily").click()
    page.wait_for_selector("#paneFamily", state="visible")

    page.locator('#paneFamily [data-sheet="windows"]').click()
    page.wait_for_selector("#familySheet", state="visible")
    page.wait_for_timeout(scaled(200))

    add_btn = page.locator("#familySheet .row-control-add", has_text="Add childcare window")
    add_btn.click()
    add_btn.click()
    page.wait_for_timeout(scaled(200))


def _childcare_windows_flat_and_fit_390px(
    playwright: Playwright,
    browser: Browser,
    base_url: str,
    scaled: Callable[[float], int],
) -> None:
    """Childcare windows render as borderless rows that fit an iPhone, WebKit only.

    A window once rendered as a bordered sub-card nested inside the Rules card, and
    its Start/End time row overflowed past the right edge at 390px on a real iPhone.
    WebKit is the native-control regression surface: Chromium's desktop-style
    `<input type=time>` does not reproduce it. Assertions are structural only
    (classes, computed styles, bounding boxes), never rule content.
    """
    device = dict(playwright.devices["iPhone 13"])
    device["viewport"] = {"width": 390, "height": 844}
    context = browser.new_context(**device)
    page = context.new_page()
    page.set_default_timeout(scaled(30_000))
    try:
        _open_family_with_two_new_windows(page, base_url, scaled)

        windows = page.locator(".family-window")
        count = windows.count()
        assert count >= 2, "expected at least the two freshly-added windows"

        # 1. Every field is a borderless row.
        assert_borderless_rows(page, "#familySheet")

        # 2. Zero horizontal overflow anywhere in the Family pane or its sheet at 390px.
        overflowing = page.evaluate(
            """
            () => {
              const vw = window.innerWidth;
              const bad = [];
              document.querySelectorAll('#paneFamily *, #familySheet *').forEach((el) => {
                const r = el.getBoundingClientRect();
                if (r.width > 0 && r.right > vw + 0.5) {
                  bad.push({tag: el.tagName, cls: String(el.className), right: r.right});
                }
              });
              return bad;
            }
            """
        )
        assert overflowing == [], f"horizontal overflow at 390px: {overflowing}"
        assert page.evaluate("document.documentElement.scrollWidth") == 390

        # 3. Start and End are a row each, both inside the viewport.
        time_inputs = windows.nth(0).locator("input[type=time]")
        assert time_inputs.count() == 2
        start_box = time_inputs.nth(0).bounding_box()
        end_box = time_inputs.nth(1).bounding_box()
        assert start_box is not None and end_box is not None
        assert end_box["y"] >= start_box["y"] + start_box["height"] - 1, "Start and End are separate rows"
        assert end_box["x"] + end_box["width"] <= 390 + 0.5, (
            f"End input overflows the 390px viewport: {end_box}"
        )

        # 4. Bottom clearance: scrolled to the sheet's true end, "+ Add
        # childcare window" sits fully above the sticky Done footer, and the
        # footer itself is on screen.
        page.evaluate(
            "() => { const d = document.getElementById('familySheet');"
            " d.scrollTop = d.scrollHeight; }"
        )
        page.wait_for_timeout(scaled(200))
        add_box = page.locator(
            "#familySheet .row-control-add", has_text="Add childcare window"
        ).bounding_box()
        foot_box = page.locator("#familySheetFoot").bounding_box()
        assert add_box is not None and foot_box is not None
        assert add_box["y"] + add_box["height"] <= foot_box["y"] + 0.5, (
            f"add-window button ({add_box}) sits under the Done footer ({foot_box})"
        )
        assert foot_box["y"] + foot_box["height"] <= 844 + 0.5, (
            f"the Done footer ({foot_box}) runs past the 844px viewport"
        )
    finally:
        context.close()


def test_rule_sheets_commit_on_done_name_a_rejected_field_and_fit_an_iphone(
    playwright: Playwright,
    browser: Browser,
    page: Page,
    base_url: str,
    browser_name: str,
    scaled: Callable[[float], int],
) -> None:
    _week_sheet_commits_on_done_and_close_discards(page, base_url)
    reset_page(page)
    _a_rejected_value_keeps_the_sheet_open_naming_the_field(page, base_url)
    reset_page(page)
    _a_refused_number_stays_under_its_row_and_saves_nothing(page, base_url)
    if browser_name == "webkit":
        _childcare_windows_flat_and_fit_390px(playwright, browser, base_url, scaled)
