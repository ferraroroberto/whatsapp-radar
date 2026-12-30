"""Where the inspectable prompt and keyword assets are, and how to read them.

The prompts are plain files in ``assets/prompts/`` rather than Python string
literals, so they can be read, reviewed and edited without touching code.
"""

from __future__ import annotations

from pathlib import Path

from src.files.paths import PROJECT_ROOT

PROMPTS_DIR = PROJECT_ROOT / "assets" / "prompts"


def prompt_path(filename: str) -> Path:
    """Absolute path to one asset in ``assets/prompts/``."""
    return PROMPTS_DIR / filename


def load_prompt(name: str) -> str:
    """Return the verbatim text of ``<name>.md``, stripped."""
    return prompt_path(f"{name}.md").read_text(encoding="utf-8").strip()
