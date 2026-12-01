"""Settings > Data structure, walked inside the Settings groups journey.

The rows, the vendored sheet inside the app's own styles, its diagram, and Copy
Mermaid where the clipboard API is refused (a page served over plain http). The
viewer's behaviour is proven in project-scaffolding; this proves the app's wiring
leaves it whole. ``/api/schema`` is the app's own: it holds structure only.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from playwright.sync_api import Page, expect

from tests.e2e._surface import surface

# The API refuses, so the copy goes through a selected textarea. The copy event
# says what was taken.
_NO_CLIPBOARD_API = """() => {
  navigator.clipboard.writeText = () => Promise.reject(new Error('not a secure context'));
  document.addEventListener('copy', () => {
    window.__copied = document.activeElement.value || '';
  });
}"""


def walk_data_structure(page: Page, scaled: Callable[[float], int]) -> None:
    """With the Settings dialog open."""
    rows = page.locator("#dataStructure .data-structure-row")
    expect(rows.locator(".settings-row-label")).to_have_text(
        ["Messages", "Usage log"], timeout=scaled(10_000)
    )
    expect(rows.first).to_contain_text(re.compile(r"\d+ tables"))
    surface(page, "settings.data-structure")

    rows.first.click()
    sheet = page.locator(".data-structure-sheet")
    expect(sheet).to_contain_text("messages")
    page.evaluate(_NO_CLIPBOARD_API)
    sheet.locator(".schema-copy").click()
    page.wait_for_function(
        "() => (window.__copied || '').startsWith('erDiagram')", timeout=scaled(10_000)
    )
    sheet.locator('[data-view="diagram"]').click()
    expect(sheet.locator('.schema-box[data-table="messages"]')).to_be_visible()
    surface(page, "settings.data-structure-sheet")
    sheet.locator(".schema-done").click()
    expect(sheet).to_be_hidden()
