from __future__ import annotations

import json
import re
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING

from .series_dto import parse_gallery

if TYPE_CHECKING:
    from .._types.nhentai import GalleryDetailResponse
    from ..manga import GalleryCbzFile
    from ..utils.xml import ComicInfoDict

_SERIES_HTML_PATH = Path(__file__).resolve().parent.parent / "templates" / "series.html"
_PLACEHOLDER_RE = re.compile(r"__SAFE_(?:TITLE|SERIES_ID|SERIES_ID_JS|ARTISTS|GROUPS|LANGUAGES|CATEGORIES|PAGES)__")


def render_local_html_page(cbz: GalleryCbzFile, info: ComicInfoDict, series_id: str) -> str:
    title = info.get("series") or info.get("title") or str(cbz.id)
    artists = info.get("penciller") or "Unknown"
    groups = info.get("writer") or "None"
    languages = info.get("language") or "Unknown"
    categories = ", ".join(info.get("genre", [])) or "None"
    pages = info.get("page_count") or 0
    return _build_html_page(
        series_id=series_id,
        title=title,
        artists=artists,
        groups=groups,
        categories=categories,
        languages=languages,
        pages=pages,
    )


def render_html_page(gallery: GalleryDetailResponse, series_id: str) -> str:
    parsed_data = parse_gallery(gallery)
    title = parsed_data["raw_title"]
    pages = gallery.get("num_pages", 0)

    tags_list = gallery.get("tags", [])
    artists = ", ".join([t["name"] for t in tags_list if t.get("type") == "artist"]) or "Unknown"
    groups = ", ".join([t["name"] for t in tags_list if t.get("type") == "group"]) or "None"
    languages = ", ".join([t["name"] for t in tags_list if t.get("type") == "language"]) or "English"
    categories = ", ".join([t["name"] for t in tags_list if t.get("type") == "category"]) or "None"
    return _build_html_page(
        series_id=series_id,
        title=title,
        artists=artists,
        groups=groups,
        categories=categories,
        languages=languages,
        pages=pages,
    )


def _build_html_page(
    *,
    series_id: str,
    title: str,
    artists: str,
    groups: str,
    categories: str,
    languages: str,
    pages: int,
) -> str:
    replacements = {
        "__SAFE_TITLE__": escape(title),
        "__SAFE_SERIES_ID__": escape(series_id, quote=True),
        "__SAFE_SERIES_ID_JS__": json.dumps(series_id),
        "__SAFE_ARTISTS__": escape(artists),
        "__SAFE_GROUPS__": escape(groups),
        "__SAFE_LANGUAGES__": escape(languages),
        "__SAFE_CATEGORIES__": escape(categories),
        "__SAFE_PAGES__": escape(str(pages)),
    }
    template = _SERIES_HTML_PATH.read_text(encoding="utf-8")
    # single-pass substitution prevents gallery text containing token names from re-expanding
    return _PLACEHOLDER_RE.sub(lambda match: replacements[match.group(0)], template)
