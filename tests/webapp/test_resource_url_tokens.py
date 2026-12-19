"""Structural guard: no webapp script puts the bearer token in a URL.

An `<img>`/`Audio()` element cannot set an `Authorization` header, so the voice-note
player and the pairing QR fetch their bytes through `api()` (which attaches the header)
and show them from a blob URL. A token in a query string would sit in logs, browser
history and Referer headers, and stay reusable.
"""

from __future__ import annotations

import re
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parents[2] / "app" / "webapp" / "static"

# `?token=` / `&token=` building a URL. state/api read the one-time `?token=` the tray
# bakes into the opened page, through URLSearchParams, so they never build one.
_TOKEN_IN_URL = re.compile(r"[?&]token=")
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT = re.compile(r"^\s*//.*$", re.MULTILINE)


def _code(path: Path) -> str:
    """The script's text without its comments, which may name `?token=` to explain it."""
    text = _BLOCK_COMMENT.sub("", path.read_text(encoding="utf-8"))
    return _LINE_COMMENT.sub("", text)


def test_no_script_builds_a_url_carrying_the_token() -> None:
    scripts = [p for p in STATIC_DIR.rglob("*.js") if "_vendored" not in p.parts]
    # Guards the guard: an empty scan is a silent pass, not a clean bill of health.
    assert scripts, "expected webapp scripts under app/webapp/static"
    offenders = [p.name for p in scripts if _TOKEN_IN_URL.search(_code(p))]
    assert not offenders, f"these scripts build a URL with the token in it: {offenders}"
