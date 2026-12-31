"""Every field inside a row is the borderless row control, measured in the browser.

The design lint's ``row-box`` contract reads markup, so it cannot see the rows the
sheets build with ``createElement``.
"""

from __future__ import annotations

from playwright.sync_api import ElementHandle, Page

_MEASURE = """(field) => {
    const clear = 'rgba(0, 0, 0, 0)';
    const out = [];
    const name = field.tagName.toLowerCase() + '.' + field.className;
    const row = field.closest('.settings-row');
    if (!row) return [name + ' outside a settings row'];
    const height = row.getBoundingClientRect().height;
    if (height < 43.5) out.push(name + ' row ' + height + 'px tall');
    const cs = getComputedStyle(field);
    if (parseFloat(cs.borderTopWidth) || parseFloat(cs.borderBottomWidth)) {
        out.push(name + ' border');
    }
    if (cs.backgroundColor !== clear) out.push(name + ' fill ' + cs.backgroundColor);
    if (cs.boxShadow !== 'none') out.push(name + ' shadow');
    const ringed = cs.outlineStyle !== 'none' && parseFloat(cs.outlineWidth);
    if (ringed) out.push(name + ' focus ring');
    const filled = getComputedStyle(row).backgroundColor !== clear;
    const a = document.activeElement;
    if (!filled) out.push(name + ' focus does not fill the row; type=' + field.type + ' on=' + a.tagName
        + '.' + a.className + ' fv=' + field.matches(':focus-visible'));
    return out;
}"""


def _focus_from_the_keyboard(page: Page, field: ElementHandle) -> None:
    field.focus()
    # macOS WebKit does not count a scripted focus on a time input as keyboard
    # focus, so step out and back in with real keys.
    if not field.evaluate("(el) => el.matches(':focus-visible')"):
        page.keyboard.press("Shift+Tab")
        page.keyboard.press("Tab")


def assert_borderless_rows(page: Page, root: str) -> None:
    offenders: list[str] = []
    for field in page.query_selector_all(f"{root} input, {root} select"):
        if field.get_attribute("type") == "search" or not field.is_visible():
            continue
        _focus_from_the_keyboard(page, field)
        offenders += field.evaluate(_MEASURE)
        field.evaluate("(el) => el.blur()")
    assert offenders == [], f"{root}: {offenders}"
