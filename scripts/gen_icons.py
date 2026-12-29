r"""Generate PWA/tray/Stream-Deck icons from the shared fleet icon-brand generator.

Thin caller onto ``project-scaffolding``'s ``brand_gen.render_set()`` — the
master art is this app's vendored Lucide ``radar.svg``, not a bespoke
Pillow-drawn silhouette, so the icon is part of a coherent family across the
fleet, in the fleet's monochrome white-on-`#0A0A0A` look.

Writes into ``app/webapp/static/``: ``icon-512.png``, ``icon-512-maskable.png``,
``icon-180.png``, ``icon-192.png``, ``favicon.ico``. Into ``assets/tray/``:
``<slug>.ico``. Into ``assets/stream-deck/``: ``<slug>-144.png``.

Set ``PROJECT_SCAFFOLDING_DIR`` to point at a non-default checkout of
``project-scaffolding``; otherwise the fleet resolver locates it.

Usage:
    python scripts/gen_icons.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# scripts/ is sys.path[0] when run as a file — put the repo root on it too, so `src` resolves.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.files.paths import PROJECT_ROOT  # noqa: E402
from src.fleet_paths import repo  # noqa: E402


def _scaffolding_dir() -> Path:
    """The env override, then the fleet resolver, then the pre-resolver location."""
    override = os.environ.get("PROJECT_SCAFFOLDING_DIR")
    if override:
        return Path(override)
    resolved = repo("project-scaffolding")
    if resolved.path is not None:
        return resolved.path
    # machine-path-exempt: fallback for a machine the resolver cannot answer on yet
    # no-drive-path-exempt: same fallback, owner-run dev script; user-path-exempt: the same
    return Path(r"E:\automation\project-scaffolding")


SCAFFOLDING_DIR = _scaffolding_dir()
sys.path.insert(0, str(SCAFFOLDING_DIR / "scripts"))

from brand_gen import render_set  # noqa: E402

STATIC_DIR = PROJECT_ROOT / "app" / "webapp" / "static"


def main() -> None:
    render_set(
        master=SCAFFOLDING_DIR / "brand" / "radar.svg",
        out_dir=STATIC_DIR,
        tray_out_dir=PROJECT_ROOT / "assets" / "tray",
        stream_deck_out_dir=PROJECT_ROOT / "assets" / "stream-deck",
        project_slug="whatsapp-radar",  # term-app-exempt: this app's fixed identifier
    )
    print(f"wrote icons to {STATIC_DIR}")


if __name__ == "__main__":
    main()
