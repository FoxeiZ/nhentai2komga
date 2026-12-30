from __future__ import annotations

from pathlib import Path

_ADMIN_HTML_PATH = Path(__file__).resolve().parent.parent / "templates" / "admin.html"


def render_admin_page() -> str:
    return _ADMIN_HTML_PATH.read_text(encoding="utf-8")
