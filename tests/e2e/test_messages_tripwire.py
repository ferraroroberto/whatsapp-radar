"""Browser e2e for the Stage-1 tripwire card: one-tap promotion, persisted fold, dismissal."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import Page, expect

from tests.e2e._audit_runs import reset_page
from tests.e2e._surface import surface


@pytest.mark.smoke
@pytest.mark.live_safe
def test_tripwire_card_promotes_in_one_tap_then_fold_persists_and_dismiss_keeps_status(
    page: Page, base_url: str
) -> None:
    _promote_in_one_tap(page, base_url)
    # A second visit: the first phase's routes and stored UI state must not leak into it.
    reset_page(page)
    _fold_persists_and_dismiss_keeps_status(page, base_url)


def _promote_in_one_tap(page: Page, base_url: str) -> None:
    chats_payload = {
        "chats": [
            {
                "id": 2,
                "source": "whatsapp",
                "source_chat_id": "e2e-g2",
                "name": "School Parents Group",
                "alias": None,
                "type": "group",
                "status": "discovered",
                "count": 1,
                "last_message_at": "2026-07-19T09:00:00+00:00",
                "last_message_text": "Sanitized reminder",
                "parent_chat_id": None,
            }
        ]
    }
    payload = {
        "window_days": 7,
        "scanned_messages": 1,
        "truncated": False,
        "hits": [
            {
                "id": 2,
                "source": "whatsapp",
                "name": "School Parents Group",
                "last_message_at": "2026-07-19T09:00:00+00:00",
                "matched_messages": 1,
                "roots": ["urgent", "deadline"],
                "buckets": ["actionable"],
            }
        ],
    }
    page.route("**/api/chats", lambda route: route.fulfill(json=chats_payload))
    page.route("**/api/chats/tripwire", lambda route: route.fulfill(json=payload))
    page.route(
        "**/api/chats/2/status",
        lambda route: route.fulfill(json={"id": 2, "status": "monitored", "baselined": True}),
    )

    page.goto(base_url)
    page.locator("#tabChats").click()

    card = page.locator("#tripwireCard")
    expect(card).to_be_visible()
    # Folded by default so the hits never bury the chat list; the count shows.
    expect(card).not_to_have_attribute("open", "")
    expect(page.locator("#tripwireCount")).to_have_text("1")
    card.locator("summary").click()
    # "Worth a look" sits above the list (#375), its scope note in the tooltip.
    expect(page.locator("#tripwireTitle")).to_have_text("Worth a look")
    expect(page.locator("#tripwireTitle")).to_have_attribute("title", re.compile("Stage 1 only"))
    assert card.evaluate(
        "el => el.compareDocumentPosition(document.getElementById('chatsList'))"
        " & Node.DOCUMENT_POSITION_FOLLOWING"
    ), "Worth a look must sit above the chat list"

    suggestion = card.locator(".tripwire-row")
    # The promote is the vendored icon-button: nothing painted at rest (COMP-05).
    promote_bg = suggestion.locator(".tripwire-promote").evaluate(
        "el => getComputedStyle(el).backgroundColor"
    )
    assert promote_bg == "rgba(0, 0, 0, 0)", promote_bg
    expect(suggestion).to_contain_text("School Parents Group")
    expect(suggestion).to_contain_text("urgent")
    surface(page, "chats.worth-a-look")
    suggestion.get_by_role("button", name="Not monitored — tap to monitor").click()
    expect(card).to_be_hidden()


def _fold_persists_and_dismiss_keeps_status(page: Page, base_url: str) -> None:
    chat = {
        "id": 3,
        "source": "gmail",
        "source_chat_id": "sender:news@example.com",
        "name": "Example Newsletter",
        "alias": None,
        "type": "email",
        "status": "discovered",
        "count": 1,
        "last_message_at": "2026-07-19T09:00:00+00:00",
        "last_message_text": "Sanitized offer",
        "parent_chat_id": None,
    }
    hit = {
        "id": 3,
        "source": "gmail",
        "name": "Example Newsletter",
        "last_message_at": "2026-07-19T09:00:00+00:00",
        "matched_messages": 1,
        "roots": ["payment"],
        "buckets": ["payment"],
    }
    dismissed: list[str] = []
    page.route("**/api/chats", lambda route: route.fulfill(json={"chats": [chat]}))
    page.route(
        "**/api/chats/tripwire",
        lambda route: route.fulfill(
            json={"window_days": 7, "scanned_messages": 1, "truncated": False,
                  "hits": [] if dismissed else [hit]}
        ),
    )

    def _dismiss(route):  # type: ignore[no-untyped-def]
        dismissed.append(route.request.method)
        route.fulfill(json={"id": 3, "dismissed_at": "2026-07-19T10:00:00+00:00"})

    page.route("**/api/chats/3/tripwire-dismiss", _dismiss)

    page.goto(base_url)
    page.locator("#tabChats").click()
    card = page.locator("#tripwireCard")
    card.locator("summary").click()
    expect(card).to_have_attribute("open", "")
    # The toggle event that saves the choice is queued, so wait for the write.
    page.wait_for_function("localStorage.getItem('wa-radar.tripwire-open') === 'true'")

    page.reload()
    page.locator("#tabChats").click()
    expect(card).to_have_attribute("open", "")

    card.get_by_role("button", name="Dismiss Example Newsletter until a new match").click()
    expect(card).to_be_hidden()
    assert dismissed == ["POST"]
