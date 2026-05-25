# pyright: reportUnnecessaryIsInstance=false
from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING

import httpx
from fastapi import HTTPException

from ..utils.cache import MetadataCacheManager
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
        cache_manager = MetadataCacheManager()
        try:
            cached_gallery = cache_manager.get_series(gallery_id)
            if cached_gallery:
                logger.info("found cached series %d in SQLite database", gallery_id)
                return cached_gallery
        except Exception as e:
            logger.error("failed to check sqlite database cache: %s", e)

        url = f"{self.BASE_URL}/api/v2/galleries/{gallery_id}"
        logger.info("fetching gallery %d from %s", gallery_id, url)
        headers = self._get_auth_headers()
        try:
            response = await self._client.get(url, headers=headers, timeout=30)
            if response.status_code != 200:
                logger.warning("failed to fetch gallery %d: status %d", gallery_id, response.status_code)
                return None
            detail: GalleryDetailResponse = response.json()

            try:
                # save full series details and harvest metadata
                cache_manager.save_series(detail)
            except Exception as e:
                logger.error("failed to harvest metadata to sqlite cache: %s", e)

            return detail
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

    async def get_tags_by_type(self, tag_type: str, page: int = 1, sort: str = "count") -> list[TagResponse]:
        """retrieve taxonomy tags of a specific type (e.g. category, group, artist)"""
        url = f"{self.BASE_URL}/api/v2/tags/{tag_type}"
        params = {"page": page, "sort": sort, "per_page": 50}
        logger.info("fetching tags of type %s on page %d", tag_type, page)
        headers = self._get_auth_headers()
        try:
            response = await self._client.get(url, params=params, headers=headers, timeout=30)
            if response.status_code != 200:
                logger.warning("failed to fetch tags by type: status %d", response.status_code)
                return []
            data: TagPaginatedResponse = response.json()
            return data.get("result", [])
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
