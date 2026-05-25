# pyright: reportUnnecessaryIsInstance=false
from __future__ import annotations

import os
import time
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import TYPE_CHECKING, Literal, override

import anyio
import httpx
from fastapi import HTTPException
from sqlmodel import desc, select

from .._types.nhentai import GalleryListItem
from ..config import Config
from ..db import DatabaseManager
from ..models.tag import Artist, Category, Character, Group, Language, Parody, Tag
from ..utils.cache import KeyValueCacheManager, MetadataCacheManager
from ..utils.logger import get_logger
from ..utils.singleton import Singleton

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from .._types.nhentai import (
        CdnConfigResponse,
        GalleryDetailResponse,
        GalleryListItem,
        PaginatedResponseGalleryListItem,
        TagPaginatedResponse,
        TagResponse,
    )

logger = get_logger(__name__)


class NhentaiClient(Singleton):
    BASE_URL = "https://nhentai.net"

    def __init__(self) -> None:
        super().__init__()
        limits = httpx.Limits(max_keepalive_connections=5, max_connections=10)
        self._client = httpx.AsyncClient(
            limits=limits,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                )
            },
            follow_redirects=True,
        )
        self._cdn_config: CdnConfigResponse | None = None
        self._cdn_config_updated_at: float = 0.0

    def _get_auth_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        api_key = os.environ.get("NHENTAI_API_KEY")
        user_token = os.environ.get("NHENTAI_USER_TOKEN")
        if api_key:
            headers["Authorization"] = f"Key {api_key}"
        elif user_token:
            headers["Authorization"] = f"User {user_token}"
        return headers

    async def get_cdn_config(self) -> CdnConfigResponse:
        now = time.time()
        if self._cdn_config is not None and (now - self._cdn_config_updated_at < 3600):
            return self._cdn_config

        url = f"{self.BASE_URL}/api/v2/cdn"
        headers = self._get_auth_headers()
        try:
            logger.info("fetching cdn configuration from %s", url)
            response = await self._client.get(url, headers=headers, timeout=10)
            if response.status_code == 200:
                cdn_data: CdnConfigResponse = response.json()
                self._cdn_config = cdn_data
                self._cdn_config_updated_at = now
                return cdn_data
        except Exception as e:
            logger.error("failed to fetch cdn config: %s", e)

        # fallback defaults
        return {
            "image_servers": ["i1.nhentai.net", "i2.nhentai.net", "i3.nhentai.net", "i4.nhentai.net", "i5.nhentai.net"],
            "thumb_servers": ["t1.nhentai.net", "t2.nhentai.net", "t3.nhentai.net", "t4.nhentai.net", "t5.nhentai.net"],
        }

    async def get_gallery(self, gallery_id: int) -> GalleryDetailResponse | None:
        url = f"{self.BASE_URL}/api/v2/galleries/{gallery_id}"
        logger.info("fetching gallery %d from %s", gallery_id, url)
        headers = self._get_auth_headers()
        try:
            response = await self._client.get(url, headers=headers, timeout=30)
            if response.status_code != 200:
                logger.warning("failed to fetch gallery %d: status %d", gallery_id, response.status_code)
                return None
            return response.json()
        except Exception as e:
            logger.error("error fetching gallery %d: %s", gallery_id, e)
            return None

    async def search(self, query: str, page: int = 1) -> list[GalleryListItem]:
        url = f"{self.BASE_URL}/api/v2/search"
        params = {"query": query, "page": page}
        logger.info("searching with query '%s' on page %d", query, page)
        headers = self._get_auth_headers()
        try:
            response = await self._client.get(url, params=params, headers=headers, timeout=30)
            if response.status_code != 200:
                logger.warning("failed to search galleries: status %d", response.status_code)
                return []
            data: PaginatedResponseGalleryListItem = response.json()
            return data.get("result", [])
        except Exception as e:
            logger.error("error searching galleries: %s", e)
            return []

    async def get_homepage(self, page: int = 1) -> list[GalleryListItem]:
        url = f"{self.BASE_URL}/api/v2/galleries"
        params = {"page": page}
        logger.info("fetching homepage galleries on page %d", page)
        headers = self._get_auth_headers()
        try:
            response = await self._client.get(url, params=params, headers=headers, timeout=30)
            if response.status_code != 200:
                logger.warning("failed to fetch homepage galleries: status %d", response.status_code)
                return []
            data: PaginatedResponseGalleryListItem = response.json()
            return data.get("result", [])
        except Exception as e:
            logger.error("error fetching homepage galleries: %s", e)
            return []

    async def get_tags_by_type(
        self,
        tag_type: str,
        page: int = 1,
        per_page: int = 50,
        minimum_count: int = 5,
        sort: Literal["popular", "name"] = "name",
    ) -> list[TagResponse]:
        """retrieve taxonomy tags of a specific type (e.g. category, group, artist)"""
        url = f"{self.BASE_URL}/api/v2/tags/{tag_type}"
        params = {"page": page, "sort": sort, "per_page": per_page}
        logger.info("fetching tags of type %s on page %d", tag_type, page)
        headers = self._get_auth_headers()
        try:
            response = await self._client.get(url, params=params, headers=headers, timeout=30)
            if response.status_code != 200:
                logger.warning("failed to fetch tags by type: status %d", response.status_code)
                logger.warning("response: %s", response.text)
                return []
            data: TagPaginatedResponse = response.json()
            result = data.get("result", [])
            filtered_tags = [t for t in result if t.get("count", 0) >= minimum_count]
            logger.info(
                "fetched %d tags of type %s, %d after filtering by minimum count %d",
                len(result),
                tag_type,
                len(filtered_tags),
                minimum_count,
            )
            return filtered_tags
        except Exception as e:
            logger.error("error fetching tags by type: %s", e)
            return []

    async def search_tags(self, query: str, tag_type: str | None = None, limit: int = 10) -> list[TagResponse]:
        url = f"{self.BASE_URL}/api/v2/tags/search"
        payload = {"query": query, "limit": limit}
        if tag_type:
            payload["type"] = tag_type
        logger.info("searching tags with query '%s' of type '%s'", query, tag_type)
        headers = self._get_auth_headers()
        try:
            response = await self._client.post(url, json=payload, headers=headers, timeout=30)
            if response.status_code != 200:
                logger.warning("failed to search tags: status %d", response.status_code)
                return []
            return response.json()
        except Exception as e:
            logger.error("error searching tags: %s", e)
            return []

    def _ensure_http_url(self, url: str) -> str:
        if url.startswith("//"):
            return "https:" + url
        if not url.startswith("http://") and not url.startswith("https://"):
            return "https://" + url
        return url

    async def get_page_image_stream(
        self,
        page_path: str,
    ) -> AsyncGenerator[bytes, None]:
        cdn_config = await self.get_cdn_config()
        image_servers = cdn_config.get("image_servers", [])
        if not image_servers:
            image_servers = ["i1.nhentai.net"]

        for server in image_servers:
            url = self._ensure_http_url(f"{server}/{page_path}")
            try:
                async with self._client.stream("GET", url, timeout=30) as r:
                    if r.status_code == 200:
                        async for chunk in r.aiter_bytes(chunk_size=8192):
                            yield chunk
                        return
                    else:
                        logger.warning("failed to stream page from server %s: status %d", server, r.status_code)
            except Exception as e:
                logger.error("error streaming page image from %s: %s", url, e)
                continue
        raise HTTPException(status_code=404, detail="Page image not found on any nHentai CDN server")

    async def get_thumbnail_image_stream(self, cover_path: str) -> AsyncGenerator[bytes, None]:
        cdn_config = await self.get_cdn_config()
        thumb_servers = cdn_config.get("thumb_servers", [])
        if not thumb_servers:
            thumb_servers = ["t1.nhentai.net"]

        for server in thumb_servers:
            url = self._ensure_http_url(f"{server}/{cover_path}")
            try:
                async with self._client.stream("GET", url, timeout=30) as r:
                    if r.status_code == 200:
                        async for chunk in r.aiter_bytes(chunk_size=8192):
                            yield chunk
                        return
            except Exception as e:
                logger.error("error streaming cover image from %s: %s", url, e)
                continue
        raise HTTPException(status_code=404, detail="Cover image not found on any nHentai CDN server")


class NhentaiClientWithCache(NhentaiClient):
    def __init__(self) -> None:
        super().__init__()
        self._database = DatabaseManager()
        self._cache = MetadataCacheManager()
        self._kv = KeyValueCacheManager()

    @override
    async def get_cdn_config(self) -> CdnConfigResponse:
        cache_key = "cdn_config"
        cached_config = self._kv.get(cache_key)
        if cached_config and isinstance(cached_config, dict):
            return cached_config  # type: ignore

        config = await super().get_cdn_config()
        self._kv.put(cache_key, config, ttl=3600)
        return config

    @override
    async def get_gallery(self, gallery_id: int) -> GalleryDetailResponse | None:
        try:
            cached_gallery = self._cache.get_series(gallery_id)
            if cached_gallery:
                logger.info("found cached series %d in SQLite database", gallery_id)
                return cached_gallery
        except Exception as e:
            logger.error("failed to check sqlite database cache: %s", e)

        series = await super().get_gallery(gallery_id)
        if series:
            self._cache.save_series(series)
        return series

    @override
    async def search(self, query: str, page: int = 1) -> list[GalleryListItem]:
        cache_key = f"search_{query}_page_{page}"
        cached_result = self._kv.get(cache_key)
        if cached_result and isinstance(cached_result, list):
            return cached_result

        result = await super().search(query, page)
        self._kv.put(cache_key, result, ttl=300)
        return result

    @override
    async def get_homepage(self, page: int = 1) -> list[GalleryListItem]:
        cache_key = f"homepage_page_{page}"
        cached_result = self._kv.get(cache_key)
        if cached_result and isinstance(cached_result, list):
            return cached_result

        result = await super().get_homepage(page)
        self._kv.put(cache_key, result, ttl=300)
        return result

    @override
    async def get_tags_by_type(
        self,
        tag_type: str,
        page: int = 1,
        per_page: int = 50,
        minimum_count: int = 5,
        sort: Literal["popular", "name"] = "name",
    ) -> list[TagResponse]:
        _map = {
            "artist": Artist,
            "parody": Parody,
            "character": Character,
            "group": Group,
            "language": Language,
            "category": Category,
            "tag": Tag,
        }
        tag_cls = _map.get(tag_type, Tag)
        with self._database.session_scope() as session:
            # fmt: off
            smtm = (
                select(tag_cls)
                .where(tag_cls.count >= minimum_count)
                .order_by(desc(tag_cls.count))
                .limit(per_page)
            )
            # fmt: on
            tags = session.exec(smtm).all()
            if tags:
                logger.info("fetched %d tags of type %s from SQLite database cache", len(tags), tag_type)
                return [t.to_json() for t in tags]

        result = await super().get_tags_by_type(tag_type, page, per_page, minimum_count, sort)
        for tag_data in result:
            try:
                tag_obj = tag_cls(
                    id=tag_data.get("id"),
                    name=tag_data.get("name", ""),
                    slug=tag_data.get("slug", ""),
                    url=tag_data.get("url", ""),
                    count=tag_data.get("count", 0),
                )
                with self._database.session_scope() as session:
                    session.merge(tag_obj)
            except Exception as e:
                logger.error("failed to save tag %s to database: %s", tag_data.get("name"), e)
        return result

    async def get_page_image_cache(self, page_num: int, media_id: str, page_path: str) -> AsyncGenerator[bytes, None]:
        cache_key = f"image_{media_id}_page_{page_num}"
        cache_path = await anyio.Path(
            f"{Config.cache_path}/galleries/{media_id}/{page_num}{Path(page_path).suffix}"
        ).resolve()
        if self._kv.get(cache_key, type="image") and await cache_path.exists():
            async with await cache_path.open("rb") as f:
                while True:
                    chunk = await f.read(8192)
                    if not chunk:
                        break
                    yield chunk
            return

        if not (await cache_path.parent.exists()):
            await cache_path.parent.mkdir(parents=True, exist_ok=True)

        async with await cache_path.open("wb") as f:
            async for chunk in super().get_page_image_stream(page_path):
                await f.write(chunk)
                yield chunk
        self._kv.put(cache_key, str(cache_path), 86400, "image")

    async def get_thumbnail_image_cache(self, media_id: str, cover_path: str) -> AsyncGenerator[bytes, None]:
        cache_path = await anyio.Path(f"{Config.cache_path}/galleries/{media_id}/{Path(cover_path).name}").resolve()
        if self._kv.get(media_id, type="thumbnail") and await cache_path.exists():
            async with await cache_path.open("rb") as f:
                while True:
                    chunk = await f.read(8192)
                    if not chunk:
                        break
                    yield chunk
            return

        if not (await cache_path.parent.exists()):
            await cache_path.parent.mkdir(parents=True, exist_ok=True)

        async with await cache_path.open("wb") as f:
            async for chunk in super().get_thumbnail_image_stream(cover_path):
                await f.write(chunk)
                yield chunk
        self._kv.put(media_id, str(cache_path), 86400, "thumbnail")
