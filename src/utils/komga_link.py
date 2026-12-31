from __future__ import annotations

import asyncio
import re
import time
from typing import TYPE_CHECKING, Any, ClassVar, cast
from urllib.parse import quote

import httpx

from ..config import Config
from .logger import get_logger

if TYPE_CHECKING:
    from pathlib import Path

logger = get_logger(__name__)

_MISS_TTL_SECONDS = 60.0
_REQUEST_TIMEOUT_SECONDS = 5.0
_SEARCH_PAGE_SIZE = 20


def _link_matches_gallery(links: object, gallery_id: int) -> bool:
    if not isinstance(links, list):
        return False
    pattern = re.compile(rf"(?:^|/)nhentai\.net/g/{gallery_id}(?:/|$|\?|#)", re.IGNORECASE)
    for item in cast("list[object]", links):
        if not isinstance(item, dict):
            continue
        url = cast("dict[str, object]", item).get("url")
        if isinstance(url, str) and pattern.search(url):
            return True
    return False


def _path_matches_cbz(book_url: object, gallery_id: int, cbz_name: str | None) -> bool:
    if not isinstance(book_url, str) or not book_url:
        return False
    normalized = book_url.replace("\\", "/").lower()
    if cbz_name and normalized.endswith("/" + cbz_name.lower()):
        return True
    return normalized.endswith(f"/{gallery_id}.cbz") or normalized == f"{gallery_id}.cbz"


def _normalize_title(value: str) -> str:
    return " ".join(value.lower().split())


def _build_series_url(public_url: str, series_id: str) -> str:
    return f"{public_url.rstrip('/')}/series/{quote(series_id, safe='')}"


class KomgaLinkResolver:
    """resolve nhentai gallery IDs to standalone Komga series URLs with TTL caching"""

    _instances: ClassVar[list[KomgaLinkResolver]] = []
    _default_instance: ClassVar[KomgaLinkResolver | None] = None

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client
        self._owns_client = client is None
        self._cache: dict[int, tuple[str | None, float]] = {}
        self._lock = asyncio.Lock()
        KomgaLinkResolver._instances.append(self)

    @classmethod
    def get_instance(cls) -> KomgaLinkResolver:
        if cls._default_instance is None:
            cls._default_instance = cls()
        return cls._default_instance

    @classmethod
    async def close_all(cls) -> None:
        instances = list(cls._instances)
        cls._instances.clear()
        cls._default_instance = None
        for instance in instances:
            await instance.close()

    async def close(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
        self._client = None

    def invalidate(self, gallery_id: int) -> None:
        self._cache.pop(gallery_id, None)

    def clear_cache(self) -> None:
        self._cache.clear()

    def get_cached_series_url(self, gallery_id: int) -> str | None:
        entry = self._cache.get(gallery_id)
        if entry is None:
            return None
        url, expires_at = entry
        if time.monotonic() >= expires_at:
            self._cache.pop(gallery_id, None)
            return None
        return url

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=_REQUEST_TIMEOUT_SECONDS)
            self._owns_client = True
        return self._client

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        api_key = Config.komga_api_key
        if api_key:
            headers["X-API-Key"] = api_key
        return headers

    def _store_cache(self, gallery_id: int, url: str | None) -> None:
        ttl = float(Config.komga_cache_ttl_seconds) if url is not None else _MISS_TTL_SECONDS
        self._cache[gallery_id] = (url, time.monotonic() + ttl)

    async def _post_search(self, internal_url: str, path: str, body: dict[str, Any]) -> list[dict[str, Any]]:
        url = f"{internal_url}{path}?page=0&size={_SEARCH_PAGE_SIZE}"
        client = self._get_client()
        # komga 1.20+ returns an empty 200 response when reusing a SESSION cookie on API-key POSTs
        client.cookies.clear()
        response = await client.post(
            url,
            headers=self._headers(),
            json=body,
        )
        if response.status_code != 200:
            logger.warning("komga lookup %s returned HTTP %s", path, response.status_code)
            return []
        if not response.content:
            logger.warning("komga lookup %s returned an empty response body", path)
            return []
        payload: object = response.json()
        if not isinstance(payload, dict):
            return []
        content = cast("dict[str, object]", payload).get("content")
        if not isinstance(content, list):
            return []
        return [cast("dict[str, Any]", item) for item in cast("list[object]", content) if isinstance(item, dict)]

    @staticmethod
    def _match_book_series_id(books: list[dict[str, Any]], gallery_id: int, cbz_name: str | None) -> str | None:
        for book in books:
            raw_meta: object = book.get("metadata")
            links: object = cast("dict[str, object]", raw_meta).get("links") if isinstance(raw_meta, dict) else None
            series_id: object = book.get("seriesId")
            if isinstance(series_id, str) and series_id and _link_matches_gallery(links, gallery_id):
                return series_id
        for book in books:
            series_id = book.get("seriesId")
            if isinstance(series_id, str) and series_id and _path_matches_cbz(book.get("url"), gallery_id, cbz_name):
                return series_id
        return None

    async def _lookup_series_id(
        self,
        internal_url: str,
        gallery_id: int,
        *,
        title: str | None,
        cbz_name: str | None,
    ) -> str | None:
        normalized_target = _normalize_title(title) if title else ""
        if title and normalized_target:
            # komga fullTextSearch may skip numeric CBZ names/links; SQL title match is exact and Lucene-free
            title_body: dict[str, Any] = {"condition": {"title": {"operator": "contains", "value": title}}}
            books_by_title = await self._post_search(internal_url, "/api/v1/books/list", title_body)
            matched = self._match_book_series_id(books_by_title, gallery_id, cbz_name)
            if matched is not None:
                return matched

        books_by_id = await self._post_search(internal_url, "/api/v1/books/list", {"fullTextSearch": str(gallery_id)})
        matched = self._match_book_series_id(books_by_id, gallery_id, cbz_name)
        if matched is not None:
            return matched

        if not title or not normalized_target:
            return None

        series_items = await self._post_search(
            internal_url,
            "/api/v1/series/list",
            {"condition": {"title": {"operator": "contains", "value": title}}},
        )
        for series in series_items:
            raw_meta = series.get("metadata")
            links = cast("dict[str, object]", raw_meta).get("links") if isinstance(raw_meta, dict) else None
            series_id = series.get("id")
            if isinstance(series_id, str) and series_id and _link_matches_gallery(links, gallery_id):
                return series_id

        title_matches: list[str] = []
        for series in series_items:
            series_id = series.get("id")
            if not isinstance(series_id, str) or not series_id:
                continue
            raw_meta = series.get("metadata")
            meta_title: object = (
                cast("dict[str, object]", raw_meta).get("title") if isinstance(raw_meta, dict) else None
            )
            name: object = series.get("name")
            candidates = [c for c in (meta_title, name) if isinstance(c, str) and c.strip()]
            if any(_normalize_title(c) == normalized_target for c in candidates):
                title_matches.append(series_id)

        if len(title_matches) == 1:
            return title_matches[0]
        return None

    async def resolve_series_url(
        self,
        gallery_id: int,
        *,
        title: str | None = None,
        file_path: Path | None = None,
    ) -> str | None:
        internal_url = Config.komga_internal_url
        public_url = Config.komga_public_url
        if not internal_url or not public_url:
            return None

        cached = self._cache.get(gallery_id)
        if cached is not None and time.monotonic() < cached[1]:
            return cached[0]

        async with self._lock:
            cached = self._cache.get(gallery_id)
            if cached is not None and time.monotonic() < cached[1]:
                return cached[0]

            cbz_name = file_path.name if file_path is not None else None
            try:
                series_id = await self._lookup_series_id(
                    internal_url,
                    gallery_id,
                    title=title,
                    cbz_name=cbz_name,
                )
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("komga lookup failed for gallery %s: %s", gallery_id, exc)
                self._store_cache(gallery_id, None)
                return None

            url = _build_series_url(public_url, series_id) if series_id is not None else None
            self._store_cache(gallery_id, url)
            return url
