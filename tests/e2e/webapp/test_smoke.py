"""Browser smoke: the PWA shell loads, tabs switch, build identity renders."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import Locator, Page, Response, expect

from tests.e2e._audit_runs import reset_page
from tests.e2e._surface import surface


@pytest.mark.smoke
@pytest.mark.live_safe
def test_shell_boots_switches_tabs_and_links_home_into_activity(
    page: Page, base_url: str
) -> None:
    """The PWA shell: boot, the four tabs, a restored tab, then Home's glance card."""
    # The index must revalidate (iOS Safari serves a stale index.html and then
    # asks for a `?v=` asset that no longer exists otherwise); this reads the
    # header through the engine's own network stack.
    index: dict[str, object] = {}

    def on_response(res: Response) -> None:
        if not index and res.url.rstrip("/") == base_url.rstrip("/"):
            index["status"] = res.status
            index["cache-control"] = res.headers.get("cache-control", "")

    page.on("response", on_response)
    page.goto(base_url)
    page.remove_listener("response", on_response)
    expect(page).to_have_title("Family Radar")
    expect(page.locator("#tabDashboard")).to_be_visible()
    # Dashboard is the default pane.
    expect(page.locator("#paneDashboard")).to_be_visible()
    expect(page.locator("#paneActivity")).to_be_hidden()
    assert index.get("status") == 200, f"GET / returned {index.get('status')!r}"
    cache_control = str(index.get("cache-control", ""))
    assert "no-cache" in cache_control and "must-revalidate" in cache_control, (
        f"Cache-Control={cache_control!r} on /; the stale-index fix regressed"
    )
    # main.js fetches /api/version on boot and writes it into the page footer,
    # which is visible on every tab (no settings panel to open).
    expect(page.locator("#buildReadout")).to_contain_text("Build:")

    # Four tabs, Activity second (Run and Audit merged); the fleet nav allows at
    # most five.
    tabs = page.locator("nav.tabs [role=tab]")
    expect(tabs).to_have_count(4)
    expect(tabs.nth(1)).to_have_attribute("data-tab", "activity")
    expect(page.locator("#tabExecution, #tabAudit, #tabAck")).to_have_count(0)
    # Follow-ups are Telegram-only: no in-app card either.
    expect(page.locator("#ackItems")).to_have_count(0)
    # Every tab's header line names a fact once its data lands.
    has_words = re.compile(r"\w")
    expect(page.locator("#dashStatus")).to_have_text(has_words)
    surface(page, "home.pane")
    page.locator("#tabActivity").click()
    expect(page.locator("#paneActivity")).to_be_visible()
    expect(page.locator("#paneDashboard")).to_be_hidden()
    expect(page.locator("#activityStatus")).to_have_text(has_words)
    # Activity opens on Messages.
    expect(page.locator('#activityScope [data-scope="messages"]')).to_have_attribute(
        "aria-pressed", "true"
    )
    surface(page, "activity.pane")
    page.locator("#tabChats").click()
    expect(page.locator("#paneChats")).to_be_visible()
    expect(page.locator("#paneActivity")).to_be_hidden()
    expect(page.locator("#chatsStatus")).to_contain_text("monitored")
    surface(page, "inbox.pane")
    page.locator("#tabFamily").click()
    expect(page.locator("#familyStatus")).to_have_text(has_words)
    surface(page, "family.pane")

    # An installed PWA that last had Run or Audit open reopens on Activity.
    for old in ("execution", "audit"):
        page.evaluate("k => localStorage.setItem('wa-radar.tab', k)", old)
        page.reload()
        expect(page.locator("#paneActivity")).to_be_visible()
    page.evaluate("localStorage.clear()")

    _home_glance_links_into_activity(page, base_url)
    reset_page(page)
    _prompts_for_a_new_build_an_update_and_a_sign_in(page, base_url)


def _card(source: str, kind: str | None, run_id: int | None, status: str | None,
          alerts: int = 0, summary: str = "") -> dict[str, object]:
    return {"source": source, "kind": kind, "db_run_id": run_id,
            "started_at": "2026-06-20T18:00:00+00:00" if kind else None,
            "status": status, "alerts": alerts, "summary": summary}


def _home_glance_links_into_activity(page: Page, base_url: str) -> None:
    """Home is one glance card plus Latest runs: a row per source with
    exception chips only, a header line naming the worst exception, and every
    row and that line opening the run's sheet in Activity at its scope."""
    dashboard = {
        "last_activity": [
            _card("whatsapp", "scan", 4, "completed", 0, "12 new · 0 actionable"),
            _card("gmail", "scan", 7, "failed", 0, "0 new · 0 actionable"),
            _card("traffic", "traffic-check", 9, "completed", 1, "1 delay alert"),
            _card("calendar", None, None, None),
        ],
        "scans": {"last": None},
        "sources": [],
    }
    health = {"sources": [
        {"source": "whatsapp", "enabled": True, "connected": True},
        {"source": "gmail", "enabled": True, "connected": True},
        {"source": "calendar", "enabled": False, "connected": False},
    ]}
    run7 = {"id": 7, "kind": "scan", "summary": None, "mode": "live", "status": "failed",
            "params": None, "started_at": "2026-06-20T18:00:00+00:00",
            "completed_at": "2026-06-20T18:01:00+00:00", "notification_status": "none",
            "error": "connector offline", "sources": {}, "funnel": {}}
    page.route("**/api/dashboard", lambda route: route.fulfill(json=dashboard))
    page.route("**/api/execution/health", lambda route: route.fulfill(json=health))
    page.route("**/api/sidecar/status", lambda route: route.fulfill(
        json={"is_live": True, "state": "connected", "has_qr": False}))
    page.route("**/api/audit/runs/7", lambda route: route.fulfill(json={"run": run7, "traces": []}))
    page.goto(base_url)

    pane = page.locator("#paneDashboard")
    expect(pane.locator(".home-head .home-title")).to_have_text("Home")
    rows = page.locator("#dashGlance .glance-row")
    expect(rows).to_have_count(4)
    # The declared perf-review ready_selector: visible once the data landed.
    expect(page.locator('#dashGlance[data-state="ready"] .glance-row')).to_have_count(4)
    for i, name in enumerate(("WhatsApp", "Gmail", "Calendar", "Traffic")):
        expect(rows.nth(i).locator(".action-row-title")).to_have_text(name)
    # Exceptions only: no OK anywhere, a Failed chip, the traffic alert chip,
    # and the healthy WhatsApp row carries no chip and a live badge.
    expect(pane).not_to_contain_text("OK")
    expect(rows.nth(1).locator(".status-chip")).to_have_text("Failed")
    expect(rows.nth(1).locator(".status-chip")).to_have_attribute("data-tone", "danger")
    expect(rows.nth(3).locator(".status-chip")).to_have_attribute("data-tone", "attention")
    expect(rows.nth(0).locator(".status-chip")).to_have_count(0)
    expect(rows.nth(0).locator(".action-row-avatar")).to_have_attribute("data-badge", "up")
    # The Monitored table left Home; the source counts moved into Settings.
    expect(page.locator("#dashChannelsCard")).to_have_count(0)
    expect(page.locator("#sourceSheet #dashSources")).to_have_count(1)
    expect(page.locator("#dashAllActivity")).to_be_visible()

    # The header names the worst exception and opens that run in Activity.
    status = page.locator("#dashStatus")
    expect(status).to_have_text("Gmail scan failed")
    expect(status).to_have_attribute("data-tone", "danger")
    surface(page, "home.failed-run")
    status.click()
    expect(page.locator("#paneActivity")).to_be_visible()
    expect(page.locator('#activityScope [data-scope="messages"]')).to_have_attribute(
        "aria-pressed", "true")
    expect(page.locator("#runSheetCard")).to_be_visible()
    expect(page.locator("#runSheetTitle")).to_contain_text("#7")
    surface(page, "activity.run-sheet-failed")

    # A glance row lands on its own scope.
    page.locator("#runSheetClose").click()
    page.locator("#tabDashboard").click()
    rows.nth(3).locator(".action-row-main").click()
    expect(page.locator('#activityScope [data-scope="traffic"]')).to_have_attribute(
        "aria-pressed", "true")
    expect(page.locator("#runSheetCard")).to_be_visible()


def _prompts_for_a_new_build_an_update_and_a_sign_in(page: Page, base_url: str) -> None:
    """The three prompts only a moved build, a stale checkout or a refused request open."""
    page.clock.install()
    page.route(
        "**/api/restart/startup-check",
        lambda route: route.fulfill(json={"state": "behind", "checked_at": "e2e"}),
    )
    page.goto(base_url)
    expect(page.locator("#startupUpdatePrompt")).to_contain_text("Update available")
    surface(page, "app.startup-update")
    page.locator("#startupUpdatePrompt .build-prompt-dismiss").click()

    page.route("**/api/version", lambda route: route.fulfill(json={"asset_hash": "e2e-newer"}))
    page.clock.fast_forward("05:01")
    expect(page.locator("#buildPrompt")).to_contain_text("New version available")
    surface(page, "app.update-banner")

    page.route("**/api/version", lambda route: route.fulfill(status=401, json={}))
    page.reload()
    expect(page.locator("[data-surface='shared.login']")).to_be_visible()
    surface(page, "shared.login")


# Not @pytest.mark.live_safe (issue #225): clicks the unmocked .chat-watch
# toggle, which would flip a real chat's monitored status via a real,
# un-mocked API call if pointed at the live tray.
@pytest.mark.smoke
def test_inbox_watch_toggle_history_gmail_senders_and_judging_sheets(
    page: Page, base_url: str
) -> None:
    _whatsapp_chats_toggle_and_open_their_history(page, base_url)
    _gmail_email_history_and_sender_promotion(page)
    _judging_texts_open_in_read_only_sheets(page)


def _open_filters_sheet(page: Page) -> None:
    page.locator("#chatsFiltersOpen").click()
    expect(page.locator("#chatsFiltersSheet")).to_be_visible()


def _whatsapp_chats_toggle_and_open_their_history(page: Page, base_url: str) -> None:
    page.goto(base_url)
    page.locator("#tabChats").click()
    expect(page.locator("#paneChats")).to_be_visible()

    # The session DB is shared + persistent across the two browser runs, so this
    # test must be order-independent: use the "All" filter (every chat shows
    # regardless of status) and assert the toggle label simply *flips*, whatever
    # the starting state left by a prior run.
    _open_filters_sheet(page)
    page.locator("#chatsFilterAll").click()
    # The status switch is a segmented control: the raised segment is the state.
    expect(page.locator("#chatsFilterAll")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#chatsFilterMonitored")).to_have_attribute("aria-pressed", "false")
    # One non-default filter: the trigger's badge counts it and its name spells it out.
    expect(page.locator("#chatsFiltersBadge")).to_have_text("1")
    expect(page.locator("#chatsFiltersOpen")).to_have_attribute(
        "aria-label", "Filters & sort, 1 active: status All"
    )
    page.locator("#chatsFiltersDone").click()
    expect(page.locator("#chatsFiltersSheet")).to_be_hidden()
    row = page.locator(".chat-row", has_text="School Parents Group")
    expect(row).to_be_visible()
    toggle = row.locator(".chat-watch")
    before = toggle.get_attribute("aria-pressed")
    toggle.click()
    expected = "false" if before == "true" else "true"
    expect(toggle).to_have_attribute("aria-pressed", expected)

    # The row is one fleet row (#375): avatar, name, one line of time + preview,
    # a plain watch icon button; no outlined source pill and no message count.
    expect(row.locator(".chat-avatar")).to_be_visible()
    expect(row.locator(".source-badge")).to_have_count(0)
    expect(row).not_to_contain_text("msgs")
    # Inbox opens on one filter field and one Filters & sort button; the status
    # switch and the source filter sit in the sheet, not above the list.
    expect(page.locator("#paneChats .card-title")).to_have_count(0)
    expect(page.locator("#chatsSearch")).to_be_visible()
    expect(page.locator("#chatsFiltersOpen")).to_be_visible()
    expect(page.locator("#chatsFilter")).to_be_hidden()
    expect(page.locator("#chatsSource")).to_be_hidden()

    # The chat sheet (read-only) for the seeded chat that has messages.
    page.locator(".chat-main", has_text="Class 4A Group").first.click()
    expect(page.locator("#historyCard")).to_be_visible()
    expect(page.locator("#historySubtitle")).to_contain_text("messages")
    expect(page.locator("#historyBody")).to_contain_text("sample message")
    # TOUCH-02 (#375): the sheet header's actions never overlap at phone width —
    # each icon button's 44px target, centred on its box, clears its neighbour.
    page.set_viewport_size({"width": 390, "height": 844})
    targets = page.locator(".history-card .detail-header button").evaluate_all(
        """els => els.filter((e) => e.offsetParent !== null).map((e) => {
            const r = e.getBoundingClientRect();
            const cx = r.left + r.width / 2;
            return [Math.min(r.left, cx - 22), Math.max(r.right, cx + 22)];
        })"""
    )
    assert len(targets) >= 2, targets
    for (_, right), (left, _) in zip(targets, targets[1:], strict=False):
        assert right <= left + 0.5, f"overlapping header targets: {targets}"
    surface(page, "inbox.history")
    # One labelled menu: Rename…, Link chats… and the monitor toggle.
    page.locator("#historyMenu").click()
    menu = page.get_by_role("menu")
    expect(menu.get_by_role("menuitem", name="Rename…")).to_be_visible()
    expect(menu.get_by_role("menuitem", name="Link chats…")).to_be_visible()
    expect(menu.get_by_role("menuitem", name="Monitor")).to_be_visible()
    surface(page, "inbox.chat-menu")
    _rename_in_the_app_sheet(page, menu)
    menu.get_by_role("menuitem", name="Link chats…").click()
    expect(menu).to_have_count(0)
    expect(page.locator("#historyLinkPanel")).to_be_visible()
    surface(page, "inbox.link-panel")
    page.locator("#historyClose").click()
    expect(page.locator("#historyCard")).to_be_hidden()


def _rename_in_the_app_sheet(page: Page, menu: Locator) -> None:
    """Starts and ends with the chat menu open; Enter saves, a blank alias clears."""
    native: list[str] = []
    page.on("dialog", lambda d: (native.append(d.type), d.dismiss()))
    title = page.locator("#historyTitle")
    derived = title.inner_text()
    menu.get_by_role("menuitem", name="Rename…").click()
    sheet = page.locator("#renameSheet")
    expect(sheet.locator("#renameSheetAlias")).to_be_focused()
    sheet.locator("#renameSheetAlias").fill("Sample Alias")
    surface(page, "inbox.rename")
    sheet.locator("#renameSheetAlias").press("Enter")
    expect(sheet).to_be_hidden()
    expect(title).to_contain_text("Sample Alias")
    page.locator("#historyMenu").click()
    menu.get_by_role("menuitem", name="Rename…").click()
    expect(sheet.locator("#renameSheetAlias")).to_have_value("Sample Alias")
    sheet.locator("#renameSheetAlias").fill("")
    sheet.locator("#renameSheetDone").click()
    expect(title).to_have_text(derived)
    assert native == []
    page.locator("#historyMenu").click()


def _gmail_email_history_and_sender_promotion(page: Page) -> None:
    # Source selector isolates Gmail and the email overlay exposes subject/body/
    # thread evidence with an unmistakable source badge.
    _open_filters_sheet(page)
    page.locator("#chatsSourceGmail").click()
    expect(page.locator("#chatsSourceGmail")).to_have_attribute("aria-pressed", "true")
    page.locator("#chatsFiltersDone").click()
    # The count line shows only while the filter narrows the list.
    expect(page.locator("#chatsCount")).to_contain_text("match")
    gmail_row = page.locator(".chat-row", has_text="School Updates")
    expect(gmail_row).to_be_visible()
    gmail_row.locator(".chat-main").click()
    expect(page.locator("#historySubtitle")).to_contain_text("Gmail")
    expect(page.locator("#historyBody")).to_contain_text("Activity schedule")
    expect(page.locator("#historyBody")).to_contain_text("e2e-thread-1")
    surface(page, "inbox.history-gmail")
    page.locator("#historyClose").click()

    # Gmail speaks of senders, not WhatsApp "channels", while the not-monitored
    # bucket keeps the same "Ignored" label as WhatsApp.
    _open_filters_sheet(page)
    page.locator("#chatsFilterAll").click()
    expect(page.locator("#chatsFilterIgnored")).to_have_text("Ignored")
    page.locator("#chatsFiltersDone").click()
    expect(page.locator("#chatsCount")).to_contain_text("sender")

    # The discovered sender is promotable via the same watch toggle as WhatsApp.
    sender_row = page.locator(".chat-row", has_text="Class Newsletter")
    expect(sender_row).to_be_visible()
    sender_toggle = sender_row.locator(".chat-watch")
    sender_before = sender_toggle.get_attribute("aria-pressed")
    sender_toggle.click()
    sender_expected = "false" if sender_before == "true" else "true"
    expect(sender_toggle).to_have_attribute("aria-pressed", sender_expected)
    surface(page, "inbox.gmail-senders")

    # Opening the sender shows its messages; the address sits in the subtitle.
    sender_row.locator(".chat-main").click()
    expect(page.locator("#historyCard")).to_be_visible()
    expect(page.locator("#historySubtitle")).to_contain_text("Gmail")
    expect(page.locator("#historySubtitle")).to_contain_text("newsletter@example.com")
    surface(page, "inbox.history-gmail-sender")
    page.locator("#historyClose").click()
    expect(page.locator("#historyCard")).to_be_hidden()

    # Switching back to WhatsApp: the label stays "Ignored" either way.
    _open_filters_sheet(page)
    page.locator("#chatsSourceWhatsapp").click()
    expect(page.locator("#chatsFilterIgnored")).to_have_text("Ignored")
    page.locator("#chatsFiltersDone").click()


def _judging_texts_open_in_read_only_sheets(page: Page) -> None:
    # How messages are judged: each read-only text opens in its own sheet.
    page.locator("#paneChats .home-settings").click()
    expect(page.locator("#settingsDialog")).to_be_visible()
    judged = page.locator("#settingsDialog")
    judged.locator('[data-settings-sheet="instructions"]').click()
    expect(page.locator("#cfgPrompt")).to_contain_text(
        "triage new messages from a named communication channel"
    )
    surface(page, "settings.instructions")
    page.keyboard.press("Escape")
    judged.locator('[data-settings-sheet="rules-gmail"]').click()
    expect(page.locator("#cfgGmailRoots")).not_to_be_empty()
    surface(page, "settings.rules-gmail")
    page.keyboard.press("Escape")
    judged.locator('[data-settings-sheet="taxonomy"]').click()
    expect(page.locator("#cfgGmailTaxonomy")).not_to_be_empty()
    surface(page, "settings.taxonomy")
    page.keyboard.press("Escape")
