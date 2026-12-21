# pyright: reportUnnecessaryIsInstance=false
from __future__ import annotations

import asyncio
import ipaddress
import os
import time
import weakref
from collections.abc import AsyncGenerator
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, override

import anyio
import dns.asyncquery
import dns.message
import dns.rdatatype
import dns.rdtypes.IN.A
import httpx
from fastapi import HTTPException
from httpx_retries import Retry, RetryTransport
from pyrate_limiter import limiter_factory
from pyrate_limiter.extras.httpx_limiter import AsyncRateLimiterTransport

from ..__about__ import __version__
from .._types.nhentai import GalleryListItem, TagSort
from ..config import Config
from ..db import DatabaseManager
from ..utils.cache import KeyValueCacheManager, LRUCache, MetadataCacheManager
from ..utils.logger import get_logger
from ..utils.singleton import Singleton

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from typing import Any

    from .._types.nhentai import (
        CdnConfigResponse,
        GalleryDetailResponse,
        GalleryListItem,
        PaginatedResponseGalleryListItem,
        TagPaginatedResponse,
        TagResponse,
    )

logger = get_logger(__name__)


def is_ip(host: str) -> bool:
    """Check if the string is already a valid IP address to avoid loops."""
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


class DoHAsyncTransport(AsyncRateLimiterTransport):
    DOH_URL_LIST: ClassVar[list[str]] = [
        "https://1.1.1.1/dns-query",
        "https://dns.google/dns-query",
        "https://dns.quad9.net/dns-query",
    ]
    DOH_HOST_LIST: ClassVar[list[str]] = [httpx.URL(url).host for url in DOH_URL_LIST]
    DOH_URL = "https://1.1.1.1/dns-query"
    DOH_HOST = httpx.URL(DOH_URL).host

    DNS_CACHE_TTL = 60.0  # seconds, default TTL if not provided by DNS response
    DNS_NEGATIVE_CACHE_TTL = 15.0

    _dns_cache: ClassVar[dict[str, tuple[str | None, float]]] = {}
    # we probably don't need to clean up the locks,
    # since the number of unique hosts is likely to be limited (those that related to nhentai.net and its CDNs)
    _dns_lock: ClassVar[dict[str, asyncio.Lock]] = {}
    _http_client: ClassVar[httpx.AsyncClient | None] = None

    @classmethod
    def get_http_client(cls) -> httpx.AsyncClient:
        if cls._http_client is None or cls._http_client.is_closed:
            cls._http_client = httpx.AsyncClient(limits=httpx.Limits(max_keepalive_connections=5, max_connections=10))
        return cls._http_client

    @classmethod
    async def aclose_http_client(cls) -> None:
        if cls._http_client is not None:
            client = cls._http_client
            cls._http_client = None
            if not client.is_closed:
                await client.aclose()

    def _modify_request_for_doh(self, request: httpx.Request, original_host: str, resolved_ip: str) -> None:
        request.headers["Host"] = original_host
        request.extensions["sni_hostname"] = original_host
        request.url = request.url.copy_with(host=resolved_ip)

    async def handle_async_request(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        original_host = request.url.host

        if not (is_ip(original_host) or original_host in self.DOH_HOST_LIST):
            # check cache without lock first
            now = time.time()
            if original_host in self._dns_cache:
                ip, expires_at = self._dns_cache[original_host]
                if now < expires_at:
                    if ip is not None:
                        logger.debug("found cached DNS entry for %s: %s", original_host, ip)
                        self._modify_request_for_doh(request, original_host, ip)
                    else:
                        logger.debug(
                            "found cached negative DNS entry for %s, falling back to system DNS", original_host
                        )
                    return await super().handle_async_request(request, **kwargs)

            if original_host not in self._dns_lock:
                self._dns_lock[original_host] = asyncio.Lock()
            lock = self._dns_lock[original_host]

            async with lock:
                # double-check cache after acquiring lock
                now = time.time()
                if original_host in self._dns_cache:
                    ip, expires_at = self._dns_cache[original_host]
                    if now < expires_at:
                        if ip is not None:
                            self._modify_request_for_doh(request, original_host, ip)
                        return await super().handle_async_request(request, **kwargs)

                logger.info("resolving DNS for %s via DoH", original_host)
                resolved_ip = None
                record_ttl = self.DNS_CACHE_TTL

                for doh_url in self.DOH_URL_LIST:
                    try:
                        query = dns.message.make_query(original_host, dns.rdatatype.A)
                        client = self.get_http_client()
                        response = await dns.asyncquery.https(query, doh_url, client=client, timeout=2.0)

                        for section in response.answer:
                            if section.rdtype == dns.rdatatype.A:
                                record_ttl = float(getattr(section, "ttl", self.DNS_CACHE_TTL))
                                for rr in section:  # type: ignore
                                    if isinstance(rr, dns.rdtypes.IN.A.A):
                                        resolved_ip = str(rr.address)
                                        break
                            if resolved_ip:
                                break
                    except Exception as e:
                        logger.warning("DoH resolution via %s failed for %s: %s", doh_url, original_host, e)

                    if resolved_ip:
                        break

                if resolved_ip:
                    self._dns_cache[original_host] = (resolved_ip, now + record_ttl)
                    self._modify_request_for_doh(request, original_host, resolved_ip)
                else:
                    logger.info(
                        "DoH resolution yielded no results for %s. Caching negative result for %d seconds.",
                        original_host,
                        int(self.DNS_NEGATIVE_CACHE_TTL),
                    )
                    self._dns_cache[original_host] = (None, now + self.DNS_NEGATIVE_CACHE_TTL)

                self._dns_lock.pop(original_host, None)

        return await super().handle_async_request(request, **kwargs)


class NhentaiClient(Singleton):
    BASE_URL = "https://nhentai.net"
    _created_instances: ClassVar[weakref.WeakSet[NhentaiClient]] = weakref.WeakSet()

    def __init__(self) -> None:
        super().__init__()
        self._created_instances.add(self)
        limits = httpx.Limits(max_keepalive_connections=5, max_connections=10)
        self._client = httpx.AsyncClient(
            limits=limits,
            headers={"User-Agent": f"nhentai2komga/{__version__} (https://github.com/FoxeiZ/nhentai2komga)"},
            transport=RetryTransport(
                transport=DoHAsyncTransport(limiter_factory.create_inmemory_limiter()),
                retry=Retry(
                    total=3,
                    backoff_factor=1,
                    status_forcelist=[500, 502, 503, 504, 429, 431, 408, 522, 524],
                    allowed_methods=["GET", "POST"],
                ),
            ),
            follow_redirects=True,
        )
        self._cdn_config: CdnConfigResponse | None = None
        self._cdn_config_updated_at: float = 0.0
        self._cdn_lock = asyncio.Lock()
        self._gallery_in_flight: dict[int, asyncio.Task[GalleryDetailResponse | None]] = {}
        self._gallery_in_flight_lock = asyncio.Lock()
        self._gallery_semaphore = asyncio.Semaphore(5)

    @classmethod
    async def close_all(cls) -> None:
        for inst in list(cls._created_instances):
            await inst.close()
        await DoHAsyncTransport.aclose_http_client()

    async def close(self) -> None:
        in_flight_lock = getattr(self, "_gallery_in_flight_lock", None)
        if in_flight_lock is not None:
            async with in_flight_lock:
                tasks = [task for task in self._gallery_in_flight.values() if not task.done()]
                for task in tasks:
                    task.cancel()
                self._gallery_in_flight.clear()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        client = getattr(self, "_client", None)
        if client is not None and not client.is_closed:
            await client.aclose()
        await DoHAsyncTransport.aclose_http_client()

    async def ping(self) -> bool:
        try:
            response = await self._client.get(
                f"{self.BASE_URL}/api/v2/galleries", headers=self._get_auth_headers(), timeout=5
            )
            return response.status_code == 200
        except Exception as e:
            logger.error("ping failed: %s", e)
            return False

    def _get_auth_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        api_key = os.environ.get("NHENTAI_API_KEY")
        user_token = os.environ.get("NHENTAI_USER_TOKEN")
        if api_key:
            headers["Authorization"] = f"Key {api_key}"
        elif user_token:
            headers["Authorization"] = f"User {user_token}"
        elif Config.api_key:
            headers["Authorization"] = f"Key {Config.api_key}"
        return headers

    async def get_cdn_config(self, fallback: bool = True, bypass_cache: bool = False) -> CdnConfigResponse:
        now = time.time()
        if not bypass_cache and self._cdn_config is not None and (now - self._cdn_config_updated_at < 3600):
            return self._cdn_config

        async with self._cdn_lock:
            if not bypass_cache and self._cdn_config is not None and (now - self._cdn_config_updated_at < 3600):
                return self._cdn_config

            url = f"{self.BASE_URL}/api/v2/cdn"
            headers = self._get_auth_headers()
            try:
                logger.info("fetching cdn configuration from %s", url)
                response = await self._client.get(url, headers=headers, timeout=10)
                response.raise_for_status()
                cdn_data: CdnConfigResponse = response.json()
                self._cdn_config = cdn_data
                self._cdn_config_updated_at = time.time()
                return cdn_data
            except Exception as e:
                if not fallback:
                    raise
                logger.error("failed to fetch cdn config: %s", e)

            return {
                "image_servers": [
                    "i1.nhentai.net",
                    "i2.nhentai.net",
                    "i3.nhentai.net",
                    "i4.nhentai.net",
                    "i5.nhentai.net",
                ],
                "thumb_servers": [
                    "t1.nhentai.net",
                    "t2.nhentai.net",
                    "t3.nhentai.net",
                    "t4.nhentai.net",
                    "t5.nhentai.net",
                ],
            }

    async def _fetch_gallery(self, gallery_id: int) -> GalleryDetailResponse | None:
        async with self._gallery_semaphore:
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

    def _remove_in_flight_gallery(self, gallery_id: int, task: asyncio.Task[GalleryDetailResponse | None]) -> None:
        if self._gallery_in_flight.get(gallery_id) is task:
            self._gallery_in_flight.pop(gallery_id, None)

    async def get_gallery(self, gallery_id: int) -> GalleryDetailResponse | None:
        async with self._gallery_in_flight_lock:
            task = self._gallery_in_flight.get(gallery_id)
            if task is None:
                task = asyncio.create_task(self._fetch_gallery(gallery_id))
                self._gallery_in_flight[gallery_id] = task
                task.add_done_callback(lambda done_task, gid=gallery_id: self._remove_in_flight_gallery(gid, done_task))
            else:
                logger.debug("gallery %d fetch already in-flight, waiting for result", gallery_id)

        # shield shared task so one caller cancellation does not abort other waiters
        return await asyncio.shield(task)

    async def search_paginated(self, query: str, sort: str = "date", page: int = 1) -> PaginatedResponseGalleryListItem:
        url = f"{self.BASE_URL}/api/v2/search"
        params = {"query": query, "page": page, "sort": sort}
        logger.info("searching with query '%s' on page %d with sort '%s'", query, page, sort)
        headers = self._get_auth_headers()
        try:
            response = await self._client.get(url, params=params, headers=headers, timeout=30)
            if response.status_code != 200:
                logger.warning("failed to search galleries: status %d", response.status_code)
                return {"result": [], "num_pages": 0, "per_page": 25, "total": 0}
            return response.json()
        except Exception as e:
            logger.error("error searching galleries: %s", e)
            return {"result": [], "num_pages": 0, "per_page": 25, "total": 0}

    async def search(self, query: str, sort: str = "date", page: int = 1) -> list[GalleryListItem]:
        data = await self.search_paginated(query, sort, page)
        return data.get("result", [])

    async def get_homepage_paginated(self, page: int = 1) -> PaginatedResponseGalleryListItem:
        url = f"{self.BASE_URL}/api/v2/galleries"
        params = {"page": page}
        logger.info("fetching homepage galleries on page %d", page)
        headers = self._get_auth_headers()
        try:
            response = await self._client.get(url, params=params, headers=headers, timeout=30)
            if response.status_code != 200:
                logger.warning("failed to fetch homepage galleries: status %d", response.status_code)
                return {"result": [], "num_pages": 0, "per_page": 25, "total": 0}
            return response.json()
        except Exception as e:
            logger.error("error fetching homepage galleries: %s", e)
            return {"result": [], "num_pages": 0, "per_page": 25, "total": 0}

    async def get_homepage(self, page: int = 1) -> list[GalleryListItem]:
        data = await self.get_homepage_paginated(page)
        return data.get("result", [])

    async def get_tags_by_type(
        self,
        tag_type: str,
        page: int = 1,
        per_page: int = 50,
        sort: TagSort = TagSort.NAME,
    ) -> TagPaginatedResponse | None:
        """retrieve taxonomy tags of a specific type (e.g. category, group, artist)"""
        url = f"{self.BASE_URL}/api/v2/tags/{tag_type}"
        params = {"page": page, "sort": sort.value, "per_page": per_page}
        logger.info("fetching tags of type %s on page %d", tag_type, page)
        headers = self._get_auth_headers()
        try:
            response = await self._client.get(url, params=params, headers=headers, timeout=30)
            if response.status_code != 200:
                logger.warning("failed to fetch tags by type: status %d", response.status_code)
                logger.warning("response: %s", response.text)
                return None
            return response.json()
        except Exception as e:
            logger.error("error fetching tags by type: %s", e)
            return None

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

    async def get_all_tags_by_type(self, tag_type: str, minimum_count: int = 5) -> list[TagResponse]:
        all_tags: list[TagResponse] = []
        max_pages = 300  # safety limit to prevent infinite loop, can be adjusted as needed
        page = 1
        total = -1
        while page <= max_pages:
            data = await self.get_tags_by_type(
                tag_type,
                page=page,
                per_page=120,  # currently api don't accept per_page param, but we do know it uses 120 as default
                sort=TagSort.POPULAR,
            )
            if not data:
                break
            if data.get("num_pages", 0) < page:
                break
            if total == -1:
                total = data.get("total") or -1
                if total == 0:
                    break
            if total != -1 and len(all_tags) >= total:
                break
            all_tags.extend(data.get("result", []))
            page += 1

        filtered_tags = [t for t in all_tags if t.get("count", 0) >= minimum_count]
        logger.info("fetched %d tags of type %s with count >= %d", len(filtered_tags), tag_type, minimum_count)
        return filtered_tags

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
        self._cover_cache = LRUCache[int, str](max_size=1000)
        self._tag_catalog_locks: dict[str, asyncio.Lock] = {}

    def _cache_cover_paths_from_items(self, items: list[GalleryListItem]) -> None:
        for item in items:
            gid = item.get("id")
            thumb = item.get("thumbnail")
            if gid and thumb:
                self._cover_cache.put(gid, thumb)

    async def get_cover_path(self, gallery_id: int) -> str | None:
        if cover_path := self._cover_cache.get(gallery_id):
            return cover_path

        try:
            cached_gallery = await self._cache.get_series(gallery_id)
            if cached_gallery:
                cover = cached_gallery.get("cover", {})
                if path := cover.get("path"):
                    self._cover_cache.put(gallery_id, path)
                    return path
        except Exception as e:
            logger.error("failed to check sqlite database cache for cover path: %s", e)

        return None

    @override
    async def get_cdn_config(self, fallback: bool = True, bypass_cache: bool = False) -> CdnConfigResponse:
        cache_key = "cdn_config"
        if not bypass_cache:
            cached_config = await self._kv.get(cache_key)
            if cached_config and isinstance(cached_config, dict):
                return cached_config  # type: ignore

        config = await super().get_cdn_config(fallback=fallback, bypass_cache=bypass_cache)
        await self._kv.put(cache_key, config, ttl=3600)
        return config

    @override
    async def get_gallery(self, gallery_id: int) -> GalleryDetailResponse | None:
        try:
            cached_gallery = await self._cache.get_series(gallery_id)
            if cached_gallery:
                logger.info("found cached series %d in SQLite database", gallery_id)
                cover = cached_gallery.get("cover", {})
                if path := cover.get("path"):
                    self._cover_cache.put(gallery_id, path)
                return cached_gallery
        except Exception as e:
            logger.error("failed to check sqlite database cache: %s", e)

        series = await super().get_gallery(gallery_id)
        if series:
            await self._cache.save_series(series)
            cover = series.get("cover", {})
            if path := cover.get("path"):
                self._cover_cache.put(gallery_id, path)
        return series

    @override
    async def search_paginated(self, query: str, sort: str = "date", page: int = 1) -> PaginatedResponseGalleryListItem:
        cache_key = f"search_paginated_{query}_{sort}_page_{page}"
        cached_result = await self._kv.get(cache_key)
        if cached_result and isinstance(cached_result, dict):
            cached_page: PaginatedResponseGalleryListItem = cached_result  # type: ignore[assignment]
            items = cached_page.get("result", [])
            if isinstance(items, list):
                self._cache_cover_paths_from_items(items)
            return cached_page

        result = await super().search_paginated(query, sort, page)
        items = result.get("result", [])
        if items:
            self._cache_cover_paths_from_items(items)
            await self._kv.put(cache_key, result, ttl=300)
        return result

    @override
    async def search(self, query: str, sort: str = "date", page: int = 1) -> list[GalleryListItem]:
        data = await self.search_paginated(query, sort, page)
        return data.get("result", [])

    @override
    async def get_homepage_paginated(self, page: int = 1) -> PaginatedResponseGalleryListItem:
        cache_key = f"homepage_paginated_page_{page}"
        cached_result = await self._kv.get(cache_key)
        if cached_result and isinstance(cached_result, dict):
            cached_page: PaginatedResponseGalleryListItem = cached_result  # type: ignore[assignment]
            items = cached_page.get("result", [])
            if isinstance(items, list):
                self._cache_cover_paths_from_items(items)
            return cached_page

        result = await super().get_homepage_paginated(page)
        items = result.get("result", [])
        if items:
            self._cache_cover_paths_from_items(items)
            await self._kv.put(cache_key, result, ttl=300)
        return result

    @override
    async def get_homepage(self, page: int = 1) -> list[GalleryListItem]:
        data = await self.get_homepage_paginated(page)
        return data.get("result", [])

    @override
    async def get_all_tags_by_type(self, tag_type: str, minimum_count: int = 5) -> list[TagResponse]:
        cache_key = f"tags_catalog_{tag_type}"
        cached_result = await self._kv.get(cache_key)
        if isinstance(cached_result, list):
            cached_tags: list[TagResponse] = cached_result
            return [t for t in cached_tags if t.get("count", 0) >= minimum_count]

        lock = self._tag_catalog_locks.setdefault(tag_type, asyncio.Lock())
        async with lock:
            # double-check cache after acquiring per-type lock to prevent cold-cache stampede
            cached_result = await self._kv.get(cache_key)
            if isinstance(cached_result, list):
                cached_tags = cached_result
                return [t for t in cached_tags if t.get("count", 0) >= minimum_count]

            logger.info("taxonomy catalog cache miss for type %s, fetching page 1", tag_type)
            data = await self.get_tags_by_type(
                tag_type,
                page=1,
                per_page=100,
                sort=TagSort.POPULAR,
            )
            results: list[TagResponse] = data.get("result", []) if data else []
            if results:
                await self._kv.put(cache_key, results, ttl=Config.metadata_cache_ttl)
            return [t for t in results if t.get("count", 0) >= minimum_count]

    @override
    async def search_tags(self, query: str, tag_type: str | None = None, limit: int = 10) -> list[TagResponse]:
        cache_key = f"search_tags_{query}_{tag_type}_{limit}"
        cached_result = await self._kv.get(cache_key)
        if cached_result and isinstance(cached_result, list):
            return cached_result

        result = await super().search_tags(query, tag_type, limit)
        if result:
            await self._kv.put(cache_key, result, ttl=300)
        return result

    async def get_page_image_cache(self, page_num: int, media_id: str, page_path: str) -> AsyncGenerator[bytes, None]:
        if not page_path:
            raise ValueError("page_path is required")
        cache_key = f"image_{media_id}_page_{page_num}"
        cache_path = await anyio.Path(
            f"{Config.cache_path}/galleries/{media_id}/{page_num}{Path(page_path).suffix}"
        ).resolve()
        if (await self._kv.get(cache_key, type="image")) and await cache_path.exists():
            async with await cache_path.open("rb") as f:
                while True:
                    chunk = await f.read(8192)
                    if not chunk:
                        break
                    yield chunk
            return

        if not (await cache_path.parent.exists()):
            await cache_path.parent.mkdir(parents=True, exist_ok=True)

        tmp_path = cache_path.with_name(f"{cache_path.name}.tmp")
        written_bytes = 0
        try:
            async with await tmp_path.open("wb") as f:
                async for chunk in super().get_page_image_stream(page_path):
                    await f.write(chunk)
                    written_bytes += len(chunk)
                    yield chunk
            if written_bytes == 0:
                raise ValueError("received empty image stream")
            await tmp_path.replace(cache_path)
        except BaseException:
            if await tmp_path.exists():
                with suppress(OSError):
                    await tmp_path.unlink()
            raise
        await self._kv.put(cache_key, str(cache_path), 86400, "image")

    async def get_thumbnail_image_cache(self, media_id: str, cover_path: str) -> AsyncGenerator[bytes, None]:
        cache_path = await anyio.Path(f"{Config.cache_path}/galleries/{media_id}/{Path(cover_path).name}").resolve()
        if (await self._kv.get(media_id, type="thumbnail")) and await cache_path.exists():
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
        await self._kv.put(media_id, str(cache_path), 86400, "thumbnail")
