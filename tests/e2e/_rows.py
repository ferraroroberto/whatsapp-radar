"""Every field inside a row is the borderless row control, measured in the browser.

The design lint's ``row-box`` contract reads markup, so it cannot see the rows the
sheets build with ``createElement``.
"""

from __future__ import annotations

from playwright.sync_api import Page

_OFFENDERS = """(rootSel) => {
    const clear = 'rgba(0, 0, 0, 0)';
    const out = [];
    for (const field of document.querySelectorAll(rootSel + ' input, ' + rootSel + ' select')) {
        if (field.type === 'search' || !field.getClientRects().length) continue;
        const row = field.closest('.settings-row');
        const name = field.tagName.toLowerCase() + '.' + field.className;
        if (!row) { out.push(name + ' outside a settings row'); continue; }
        const height = row.getBoundingClientRect().height;
        if (height < 43.5) out.push(name + ' row ' + height + 'px tall');
        field.focus();
        const cs = getComputedStyle(field);
        if (parseFloat(cs.borderTopWidth) || parseFloat(cs.borderBottomWidth)) {
            out.push(name + ' border');
        }
        if (cs.backgroundColor !== clear) out.push(name + ' fill ' + cs.backgroundColor);
        if (cs.boxShadow !== 'none') out.push(name + ' shadow');
        const ringed = cs.outlineStyle !== 'none' && parseFloat(cs.outlineWidth);
        if (ringed) out.push(name + ' focus ring');
        const filled = getComputedStyle(row).backgroundColor !== clear;
        if (!filled) out.push([name, 'focus does not fill the row', 'type=' + field.type,
            'active=' + (document.activeElement === field), 'fv=' + field.matches(':focus-visible'),
            'f=' + field.matches(':focus'), 'fw=' + row.matches(':focus-within'),
            'has=' + row.matches(':has(:focus-visible)')].join(' '));
        field.blur();
    }
    return out;
}"""


def assert_borderless_rows(page: Page, root: str) -> None:
    offenders = page.evaluate(_OFFENDERS, root)
    assert offenders == [], f"{root}: {offenders}"
