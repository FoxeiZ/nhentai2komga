# pyright: reportUnnecessaryIsInstance=false
from __future__ import annotations

import asyncio
import ipaddress
import os
import time
from collections.abc import AsyncGenerator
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
from sqlmodel import desc, select

from ..__about__ import __version__
from .._types.nhentai import GalleryListItem, TagSort
from ..config import Config
from ..db import DatabaseManager
from ..models.tag import Artist, Category, Character, Group, Language, Parody, Tag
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
        if cls._http_client is None:
            cls._http_client = httpx.AsyncClient(limits=httpx.Limits(max_keepalive_connections=5, max_connections=10))
        return cls._http_client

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

    def __init__(self) -> None:
        super().__init__()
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
        if Config.api_key:
            self._client.headers["Authorization"] = Config.api_key

        self._cdn_config: CdnConfigResponse | None = None
        self._cdn_config_updated_at: float = 0.0
        self._cdn_lock = asyncio.Lock()
        self._gallery_in_flight: dict[int, asyncio.Future[GalleryDetailResponse | None]] = {}
        self._gallery_in_flight_lock = asyncio.Lock()
        self._gallery_semaphore = asyncio.Semaphore(5)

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

        async with self._cdn_lock:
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

    async def get_gallery(self, gallery_id: int) -> GalleryDetailResponse | None:
        async with self._gallery_in_flight_lock:
            if gallery_id in self._gallery_in_flight:
                logger.debug("gallery %d fetch already in-flight, waiting for result", gallery_id)
                return await self._gallery_in_flight[gallery_id]

            loop = asyncio.get_running_loop()
            fut: asyncio.Future[GalleryDetailResponse | None] = loop.create_future()
            self._gallery_in_flight[gallery_id] = fut

        try:
            async with self._gallery_semaphore:
                url = f"{self.BASE_URL}/api/v2/galleries/{gallery_id}"
                logger.info("fetching gallery %d from %s", gallery_id, url)
                headers = self._get_auth_headers()
                try:
                    response = await self._client.get(url, headers=headers, timeout=30)
                    if response.status_code != 200:
                        logger.warning("failed to fetch gallery %d: status %d", gallery_id, response.status_code)
                        res = None
                    else:
                        res = response.json()
                except Exception as e:
                    logger.error("error fetching gallery %d: %s", gallery_id, e)
                    res = None
            fut.set_result(res)
            return res
        except Exception as exc:
            if not fut.done():
                fut.set_exception(exc)
            raise
        finally:
            async with self._gallery_in_flight_lock:
                self._gallery_in_flight.pop(gallery_id, None)

    async def search(self, query: str, sort: str = "date", page: int = 1) -> list[GalleryListItem]:
        url = f"{self.BASE_URL}/api/v2/search"
        params = {"query": query, "page": page, "sort": sort}
        logger.info("searching with query '%s' on page %d with sort '%s'", query, page, sort)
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
        self._running_tag_updates: set[str] = set()
        self._tag_update_queue: asyncio.Queue[tuple[str, int, str, str]] = asyncio.Queue()
        self._tag_worker_task: asyncio.Task[None] | None = None

    def _start_tag_worker_if_needed(self) -> None:
        if self._tag_worker_task is None or self._tag_worker_task.done():
            self._tag_worker_task = asyncio.create_task(self._tag_queue_worker())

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

    async def _tag_queue_worker(self) -> None:
        try:
            while True:
                item = await self._tag_update_queue.get()
                tag_type, start_page, is_running_key, last_page_key = item
                try:
                    await self._background_update_tags(
                        tag_type,
                        start_page=start_page,
                        is_running_key=is_running_key,
                        last_page_key=last_page_key,
                    )
                except Exception as e:
                    logger.error("error in background tag update worker for type %s: %s", tag_type, e)
                finally:
                    self._running_tag_updates.discard(tag_type)
                    self._tag_update_queue.task_done()
        except asyncio.CancelledError:
            pass

    @override
    async def get_cdn_config(self) -> CdnConfigResponse:
        cache_key = "cdn_config"
        cached_config = await self._kv.get(cache_key)
        if cached_config and isinstance(cached_config, dict):
            return cached_config  # type: ignore

        config = await super().get_cdn_config()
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
    async def search(self, query: str, sort: str = "date", page: int = 1) -> list[GalleryListItem]:
        cache_key = f"search_{query}_{sort}_page_{page}"
        cached_result = await self._kv.get(cache_key)
        if cached_result and isinstance(cached_result, list):
            self._cache_cover_paths_from_items(cached_result)
            return cached_result

        result = await super().search(query, sort, page)
        if result:
            self._cache_cover_paths_from_items(result)
            await self._kv.put(cache_key, result, ttl=300)
        return result

    @override
    async def get_homepage(self, page: int = 1) -> list[GalleryListItem]:
        cache_key = f"homepage_page_{page}"
        cached_result = await self._kv.get(cache_key)
        if cached_result and isinstance(cached_result, list):
            self._cache_cover_paths_from_items(cached_result)
            return cached_result

        result = await super().get_homepage(page)
        if result:
            self._cache_cover_paths_from_items(result)
            await self._kv.put(cache_key, result, ttl=300)
        return result

    async def _background_update_tags(
        self,
        tag_type: str,
        start_page: int = 1,
        is_running_key: str | None = None,
        last_page_key: str | None = None,
    ) -> None:
        logger.info("starting background tag update for type: %s", tag_type)
        is_running_key = is_running_key or f"tags_{tag_type}_update_running"
        last_page_key = last_page_key or f"tags_{tag_type}_last_page"
        await self._kv.put(is_running_key, "true", type="flag", ttl=-1)
        try:
            all_tags: list[TagResponse] = []
            max_pages = 300
            page = start_page
            total = -1

            while page <= max_pages:
                data = await self.get_tags_by_type(
                    tag_type,
                    page=page,
                    per_page=100,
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

                results = data.get("result", [])
                if not results:
                    break

                try:
                    await self._cache._save_tags(results, tag_type)
                    await self._kv.put(last_page_key, str(page), type="counter", ttl=-1)
                except Exception:
                    logger.exception("failed to save fetched tags of type %s on page %d", tag_type, page)

                all_tags.extend(results)
                if total != -1 and len(all_tags) >= total:
                    break

                page += 1
                await asyncio.sleep(5.0)

            update_at_key = f"tags_{tag_type}_last_updated"
            await self._kv.put(update_at_key, str(time.time()), ttl=86400, type="timestamp")
            await self._kv.put(is_running_key, "false", type="flag", ttl=-1)
            await self._kv.remove(last_page_key)
            logger.info(
                "background tag update for type %s completed successfully. total tags: %d", tag_type, len(all_tags)
            )
        except Exception as e:
            logger.error("error in background tag update for type %s: %s", tag_type, e)

    @override
    async def get_all_tags_by_type(self, tag_type: str, minimum_count: int = 5) -> list[TagResponse]:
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

        async def _fetch_tags_from_db() -> list[Any]:
            async with self._database.session_scope() as session:
                # fmt: off
                smtm = (
                    select(tag_cls)
                    .where(tag_cls.count >= minimum_count)
                    .order_by(desc(tag_cls.count))
                )
                # fmt: on
                res = await session.exec(smtm)
                return list(res.all())

        tags = await _fetch_tags_from_db()

        _prefix_ = f"tags_{tag_type}"
        is_running_key = f"{_prefix_}_update_running"
        last_page_key = f"{_prefix_}_last_page"
        update_at_key = f"{_prefix_}_last_updated"

        last_updated_at = float((await self._kv.get(update_at_key, type="timestamp")) or 0)  # type: ignore

        # if database is empty, fetch page 1 synchronously for immediate results
        if not tags:
            logger.info("cold tag cache for type %s, fetching page 1 synchronously", tag_type)
            try:
                data = await self.get_tags_by_type(
                    tag_type,
                    page=1,
                    per_page=100,
                    sort=TagSort.POPULAR,
                )
                if data:
                    results = data.get("result", [])
                    await self._cache._save_tags(results, tag_type)
                    tags = await _fetch_tags_from_db()
            except Exception as e:
                logger.error("failed to fetch page 1 synchronously for type %s: %s", tag_type, e)

        # trigger background refresh if cache is expired or missing
        if (
            Config.background_tag_fetch_enabled
            and (not last_updated_at or (time.time() - last_updated_at >= 3600))
            and (tag_type not in self._running_tag_updates)
        ):
            is_running = (await self._kv.get(is_running_key, type="flag")) == "true"
            last_page = int((await self._kv.get(last_page_key, type="counter")) or 0)  # type: ignore
            start_page = last_page + 1 if is_running else 1

            logger.info("enqueuing background tag update for type %s from page %d", tag_type, start_page)
            self._running_tag_updates.add(tag_type)
            self._tag_update_queue.put_nowait((tag_type, start_page, is_running_key, last_page_key))
            self._start_tag_worker_if_needed()

        logger.info("fetched %d tags of type %s from SQLite database cache", len(tags), tag_type)
        return [t.to_json() for t in tags]

    @override
    async def search_tags(self, query: str, tag_type: str | None = None, limit: int = 10) -> list[TagResponse]:
        cache_key = f"search_tags_{query}_{tag_type}_{limit}"
        cached_result = await self._kv.get(cache_key)
        if cached_result and isinstance(cached_result, list):
            return cached_result

        result = await super().search_tags(query, tag_type, limit)
        if result:
            await self._kv.put(cache_key, result, ttl=300)
            if tag_type:
                try:
                    await self._cache._save_tags(result, tag_type)
                except Exception as e:
                    logger.error("failed to save searched tags of type %s to database: %s", tag_type, e)
        return result

    async def get_page_image_cache(self, page_num: int, media_id: str, page_path: str) -> AsyncGenerator[bytes, None]:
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

        async with await cache_path.open("wb") as f:
            async for chunk in super().get_page_image_stream(page_path):
                await f.write(chunk)
                yield chunk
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
