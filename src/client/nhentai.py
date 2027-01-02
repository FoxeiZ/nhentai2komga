# pyright: reportUnnecessaryIsInstance=false
from __future__ import annotations

import asyncio
import ipaddress
import math
import os
import random
import time
import uuid
import weakref
from collections.abc import AsyncGenerator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, override
from urllib.parse import urlsplit

import anyio
import dns.asyncquery
import dns.message
import dns.rdatatype
import dns.rdtypes.IN.A
import dns.rdtypes.IN.AAAA
import httpx2
from pyrate_limiter import Limiter, Rate

from ..__about__ import __version__
from .._types.nhentai import GalleryListItem, TagSort
from ..config import Config
from ..db import DatabaseManager
from ..utils.cache import KeyValueCacheManager, LRUCache, MetadataCacheManager
from ..utils.logger import get_logger
from ..utils.singleton import Singleton

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from .._types.nhentai import (
        CdnConfigResponse,
        GalleryDetailResponse,
        GalleryListItem,
        PaginatedResponseGalleryListItem,
        SuggestionListResponse,
        TagPaginatedResponse,
        TagResponse,
    )

logger = get_logger(__name__)


class UpstreamUnavailableError(RuntimeError):
    """raised when an upstream nhentai listing request fails"""


class RateLimitTimeoutError(httpx2.ConnectTimeout):
    """raised when waiting for a local rate limit slot or cooldown times out"""


@dataclass
class TransferTelemetry:
    retry_count: int = 0
    failover_count: int = 0
    rate_limit_hits: int = 0


_active_transfer_telemetry: ContextVar[TransferTelemetry | None] = ContextVar(
    "active_transfer_telemetry",
    default=None,
)


@contextmanager
def capture_transfer_telemetry():
    collector = TransferTelemetry()
    token = _active_transfer_telemetry.set(collector)
    try:
        yield collector
    finally:
        _active_transfer_telemetry.reset(token)


class CdnImageStreamError(Exception):
    """raised when streaming an image from candidate cdn servers fails"""

    def __init__(
        self,
        detail: str,
        *,
        last_status: int | None = None,
        last_error: str | None = None,
        is_transient: bool = False,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.last_status = last_status
        self.last_error = last_error
        self.is_transient = is_transient

    @property
    def suggested_http_status(self) -> int:
        if self.last_status == 429:
            return 429
        if self.is_transient:
            return 502
        return 404


def _is_api_host(host: str) -> bool:
    normalized = host.lower().rstrip(".")
    return normalized in {"nhentai.net", "www.nhentai.net"}


def _is_transient_status(status_code: int) -> bool:
    return status_code in {408, 429} or status_code >= 500


_NON_IMAGE_CONTENT_TYPES = ("text/", "application/json", "application/xml", "application/xhtml+xml")


def _is_non_image_content_type(content_type: str | None) -> bool:
    if not content_type:
        return False
    media_type = content_type.split(";", 1)[0].strip().lower()
    return media_type.startswith(_NON_IMAGE_CONTENT_TYPES)


def _has_image_magic_bytes(data: bytes) -> bool:
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return True
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return True
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return True
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    return len(data) >= 12 and data[4:8] == b"ftyp"


async def _iter_validated_image_chunks(
    response: httpx2.Response,
) -> AsyncGenerator[bytes, None]:
    content_type = response.headers.get("content-type")
    if _is_non_image_content_type(content_type):
        raise ValueError(f"unexpected content-type: {content_type}")

    checked = False
    prefix = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=8192):
        if not chunk:
            continue
        if not checked:
            if not prefix and len(chunk) >= 12:
                if not _has_image_magic_bytes(chunk):
                    raise ValueError("invalid image magic bytes")
                checked = True
                yield chunk
                continue
            prefix.extend(chunk)
            if len(prefix) < 12:
                continue
            if not _has_image_magic_bytes(bytes(prefix)):
                raise ValueError("invalid image magic bytes")
            checked = True
            yield bytes(prefix)
            prefix.clear()
            continue
        yield chunk

    if not checked and prefix:
        if not _has_image_magic_bytes(bytes(prefix)):
            raise ValueError("invalid image magic bytes")
        yield bytes(prefix)


def _build_limiter(rps: float, burst: int) -> Limiter:
    safe_rps = max(0.01, rps)
    safe_burst = max(1, burst)
    interval_ms = max(1, round(1000.0 * safe_burst / safe_rps))
    return Limiter(Rate(limit=safe_burst, interval=interval_ms))


def is_ip(host: str) -> bool:
    """Check if the string is already a valid IP address to avoid loops."""
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504, 522, 524})
_RETRYABLE_METHODS = frozenset({"GET", "HEAD"})
_RETRYABLE_EXCEPTIONS = (
    httpx2.ConnectError,
    httpx2.ConnectTimeout,
    httpx2.ReadTimeout,
    httpx2.WriteTimeout,
    httpx2.RemoteProtocolError,
)


class RetryAsyncTransport(httpx2.AsyncBaseTransport):
    """wrap an async httpx2 transport with exponential backoff and Retry-After handling"""

    def __init__(
        self,
        transport: httpx2.AsyncBaseTransport,
        *,
        attempts: int = 4,
        wait_initial: float = 1.0,
        wait_max: float = 30.0,
        wait_jitter: float = 0.5,
        status_forcelist: frozenset[int] = _RETRYABLE_STATUS_CODES,
        allowed_methods: frozenset[str] = _RETRYABLE_METHODS,
        cooldown_callback: Callable[[str, float], None] | None = None,
    ) -> None:
        self._transport = transport
        self._attempts = max(1, attempts)
        self._wait_initial = wait_initial
        self._wait_max = wait_max
        self._wait_jitter = wait_jitter
        self._status_forcelist = status_forcelist
        self._allowed_methods = allowed_methods
        self._cooldown_callback = cooldown_callback

    def _parse_retry_after(self, response: httpx2.Response) -> float | None:
        raw = response.headers.get("Retry-After")
        if raw is None:
            return None
        value = raw.strip()
        if not value:
            return None
        try:
            delay = float(value)
        except ValueError:
            try:
                dt = parsedate_to_datetime(value)
            except (TypeError, ValueError, IndexError):
                return None
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            delay = (dt - datetime.now(UTC)).total_seconds()
            return max(0.0, min(delay, self._wait_max))
        if not math.isfinite(delay) or delay < 0.0:
            return None
        return min(delay, self._wait_max)

    @staticmethod
    def _parse_deadline(request: httpx2.Request) -> float | None:
        raw = request.extensions.get("deadline")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
        return None

    @staticmethod
    def _can_wait_for_retry(deadline: float | None, delay: float) -> bool:
        if deadline is None:
            return True
        remaining = deadline - time.monotonic()
        return remaining > 0.0 and delay < remaining

    def _compute_backoff(self, attempt_num: int) -> float:
        base = min(self._wait_max, self._wait_initial * (2 ** (attempt_num - 1)))
        jitter = random.uniform(0.0, self._wait_jitter) if self._wait_jitter > 0 else 0.0  # noqa: S311
        return min(self._wait_max, base + jitter)

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        is_retryable_method = request.method.upper() in self._allowed_methods
        is_opted_in = request.extensions.get("retryable") is True
        if not is_retryable_method and not is_opted_in:
            return await self._transport.handle_async_request(request)

        deadline = self._parse_deadline(request)
        telemetry = _active_transfer_telemetry.get()
        for attempt_num in range(1, self._attempts + 1):
            try:
                response = await self._transport.handle_async_request(request)
            except RateLimitTimeoutError:
                raise
            except _RETRYABLE_EXCEPTIONS:
                if attempt_num >= self._attempts:
                    raise
                delay = self._compute_backoff(attempt_num)
                if not self._can_wait_for_retry(deadline, delay):
                    raise
                if telemetry is not None:
                    telemetry.retry_count += 1
                if delay > 0:
                    await asyncio.sleep(delay)
                continue

            if response.status_code not in self._status_forcelist:
                return response

            if response.status_code == 429 and telemetry is not None:
                telemetry.rate_limit_hits += 1

            retry_after = self._parse_retry_after(response)
            delay = retry_after if retry_after is not None else self._compute_backoff(attempt_num)
            should_cooldown = response.status_code == 429 or (response.status_code == 503 and retry_after is not None)
            if should_cooldown and self._cooldown_callback is not None and delay > 0:
                self._cooldown_callback(request.url.host.lower(), delay)

            if attempt_num >= self._attempts:
                return response
            if not self._can_wait_for_retry(deadline, delay):
                return response

            if telemetry is not None:
                telemetry.retry_count += 1
            await response.aclose()
            if delay > 0:
                await asyncio.sleep(delay)

        raise httpx2.ConnectError(f"request failed after {self._attempts} attempts", request=request)

    @override
    async def aclose(self) -> None:
        await self._transport.aclose()


class RateLimitTransport(httpx2.AsyncBaseTransport):
    """compose rate limiting and host cooldown around any async httpx2 transport"""

    def __init__(
        self,
        limiter: Limiter,
        transport: httpx2.AsyncBaseTransport,
        *,
        cdn_limiter: Limiter | None = None,
        acquire_timeout: float | None = None,
    ) -> None:
        self._limiter = limiter
        self._cdn_limiter = cdn_limiter
        self._acquire_timeout: float = -1 if acquire_timeout is None else acquire_timeout
        self._transport = transport
        self._cooldown_until: dict[str, float] = {}
        self._cooldown_lock = asyncio.Lock()

    def trigger_cooldown(self, host: str, delay_seconds: float) -> None:
        normalized = host.lower().rstrip(".")
        if not normalized or delay_seconds <= 0:
            return
        target = time.monotonic() + delay_seconds
        current = self._cooldown_until.get(normalized, 0.0)
        if target > current:
            self._cooldown_until[normalized] = target

    async def wait_for_cooldown(
        self,
        host: str,
        *,
        deadline: float | None = None,
        request: httpx2.Request | None = None,
    ) -> None:
        normalized = host.lower().rstrip(".")
        if not normalized:
            return
        while True:
            async with self._cooldown_lock:
                until = self._cooldown_until.get(normalized, 0.0)
                now = time.monotonic()
                if until <= now:
                    self._cooldown_until.pop(normalized, None)
                    return
                sleep_for = until - now
            if deadline is not None and sleep_for >= (deadline - now):
                raise RateLimitTimeoutError(f"host cooldown exceeds deadline for {normalized}", request=request)
            await asyncio.sleep(sleep_for)

    def _select_limiter(self, host: str) -> tuple[str, Limiter]:
        if self._cdn_limiter is not None and not _is_api_host(host):
            return "cdn", self._cdn_limiter
        return "api", self._limiter

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        host = request.url.host
        raw_deadline = request.extensions.get("deadline")
        deadline = (
            float(raw_deadline)
            if isinstance(raw_deadline, (int, float)) and not isinstance(raw_deadline, bool)
            else None
        )
        await self.wait_for_cooldown(host, deadline=deadline, request=request)
        bucket, limiter = self._select_limiter(host)
        acquire_timeout = self._acquire_timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise RateLimitTimeoutError(f"request deadline exceeded before {bucket} rate limit", request=request)
            clamped = max(0.001, remaining)
            acquire_timeout = clamped if acquire_timeout < 0 else min(acquire_timeout, clamped)
        acquired = await limiter.try_acquire_async(bucket, timeout=acquire_timeout)
        if not acquired:
            raise RateLimitTimeoutError(f"rate limit acquire timed out for {bucket}", request=request)
        return await self._transport.handle_async_request(request)

    @override
    async def aclose(self) -> None:
        await self._transport.aclose()


class DoHAsyncTransport(httpx2.AsyncBaseTransport):
    # non-IP DoH providers carry a bootstrap_address so fallback lookups do not leak to system DNS
    DOH_PROVIDERS: ClassVar[tuple[tuple[str, str | None], ...]] = (
        ("https://1.1.1.1/dns-query", None),
        ("https://dns.google/dns-query", "8.8.8.8"),
        ("https://dns.quad9.net/dns-query", "9.9.9.9"),
    )
    DOH_URL_LIST: ClassVar[list[str]] = [url for url, _ in DOH_PROVIDERS]
    DOH_HOST_LIST: ClassVar[list[str]] = [httpx2.URL(url).host for url, _ in DOH_PROVIDERS]

    DNS_CACHE_TTL = 60.0  # seconds, default TTL if not provided by DNS response
    DNS_MIN_TTL = 15.0  # seconds, lower clamp for short upstream TTLs
    DNS_MAX_TTL = 3600.0  # seconds, upper clamp to avoid pinning stale CDN IPs
    DNS_NEGATIVE_CACHE_TTL = 15.0  # seconds, cache duration when all DoH providers fail

    # empty IP list denotes a negative cache entry (fail-closed unless DOH_FAIL_OPEN=true)
    _dns_cache: ClassVar[dict[str, tuple[list[str], float]]] = {}
    # keyed by event loop and refcounted so locks are cleaned up without racing queued waiters
    _dns_locks: ClassVar[weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, tuple[asyncio.Lock, int]]]] = (
        weakref.WeakKeyDictionary()
    )
    _http_client: ClassVar[httpx2.AsyncClient | None] = None

    def __init__(self, transport: httpx2.AsyncBaseTransport | None = None) -> None:
        self._transport: httpx2.AsyncBaseTransport = transport or httpx2.AsyncHTTPTransport()

    @classmethod
    def get_http_client(cls) -> httpx2.AsyncClient:
        if cls._http_client is None or cls._http_client.is_closed:
            cls._http_client = httpx2.AsyncClient(limits=httpx2.Limits(max_keepalive_connections=5, max_connections=10))
        return cls._http_client

    @classmethod
    async def aclose_http_client(cls) -> None:
        if cls._http_client is not None:
            client = cls._http_client
            cls._http_client = None
            if not client.is_closed:
                await client.aclose()

    @classmethod
    def _acquire_host_lock(cls, host: str) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        loop_locks = cls._dns_locks.setdefault(loop, {})
        lock, refs = loop_locks.get(host, (asyncio.Lock(), 0))
        loop_locks[host] = (lock, refs + 1)
        return lock

    @classmethod
    def _release_host_lock(cls, host: str, lock: asyncio.Lock) -> None:
        loop = asyncio.get_running_loop()
        loop_locks = cls._dns_locks.get(loop)
        if not loop_locks:
            return
        entry = loop_locks.get(host)
        if entry is None or entry[0] is not lock:
            return
        refs = entry[1] - 1
        if refs <= 0:
            loop_locks.pop(host, None)
        else:
            loop_locks[host] = (lock, refs)

    def _build_doh_request(self, request: httpx2.Request, original_host: str, resolved_ip: str) -> httpx2.Request:
        headers = request.headers.copy()
        headers["Host"] = original_host
        extensions = dict(request.extensions)
        extensions["sni_hostname"] = original_host
        return httpx2.Request(
            method=request.method,
            url=request.url.copy_with(host=resolved_ip),
            headers=headers,
            stream=request.stream,
            extensions=extensions,
        )

    def _promote_ip(self, original_host: str, ip: str) -> None:
        entry = self._dns_cache.get(original_host)
        if not entry:
            return
        ips, expires_at = entry
        if ip in ips and ips[0] != ip:
            reordered = [ip, *(candidate for candidate in ips if candidate != ip)]
            self._dns_cache[original_host] = (reordered, expires_at)

    @staticmethod
    def _extract_ips(response: dns.message.Message, rdtype: dns.rdatatype.RdataType) -> tuple[list[str], float | None]:
        ips: list[str] = []
        ttl: float | None = None
        for section in response.answer:
            if section.rdtype != rdtype:
                continue
            section_ttl = getattr(section, "ttl", None)
            if isinstance(section_ttl, (int, float)) and (ttl is None or float(section_ttl) < ttl):
                ttl = float(section_ttl)
            for rr in section:  # type: ignore[attr-defined]
                if isinstance(rr, (dns.rdtypes.IN.A.A, dns.rdtypes.IN.AAAA.AAAA)):
                    addr = str(rr.address)
                    if addr not in ips:
                        ips.append(addr)
        return ips, ttl

    async def _query_provider(
        self,
        original_host: str,
        doh_url: str,
        bootstrap_address: str | None,
    ) -> tuple[list[str], float]:
        client = self.get_http_client()
        for rdtype in (dns.rdatatype.A, dns.rdatatype.AAAA):
            query = dns.message.make_query(original_host, rdtype)
            response = await dns.asyncquery.https(
                query,
                doh_url,
                client=client,
                timeout=2.0,
                bootstrap_address=bootstrap_address,
            )
            ips, ttl = self._extract_ips(response, rdtype)
            if ips:
                raw_ttl = self.DNS_CACHE_TTL if ttl is None else ttl
                clamped_ttl = max(self.DNS_MIN_TTL, min(raw_ttl, self.DNS_MAX_TTL))
                return ips, clamped_ttl
        return [], self.DNS_CACHE_TTL

    async def _resolve_ips(self, original_host: str) -> list[str]:
        # check cache without lock first
        now = time.monotonic()
        cached = self._dns_cache.get(original_host)
        if cached is not None and now < cached[1]:
            if cached[0]:
                logger.debug("found cached DNS entries for %s: %s", original_host, cached[0])
            else:
                logger.debug("found cached negative DNS entry for %s", original_host)
            return list(cached[0])

        lock = self._acquire_host_lock(original_host)
        try:
            async with lock:
                # double-check cache after acquiring lock
                now = time.monotonic()
                cached = self._dns_cache.get(original_host)
                if cached is not None and now < cached[1]:
                    return list(cached[0])

                logger.info("resolving DNS for %s via DoH", original_host)
                resolved_ips: list[str] = []
                record_ttl = self.DNS_CACHE_TTL

                for doh_url, bootstrap_address in self.DOH_PROVIDERS:
                    try:
                        ips, ttl = await self._query_provider(original_host, doh_url, bootstrap_address)
                        if ips:
                            resolved_ips = ips
                            record_ttl = ttl
                            break
                    except Exception as e:
                        logger.warning("DoH resolution via %s failed for %s: %s", doh_url, original_host, e)

                finished_at = time.monotonic()
                if resolved_ips:
                    self._dns_cache[original_host] = (resolved_ips, finished_at + record_ttl)
                else:
                    logger.warning(
                        "DoH resolution yielded no results for %s; caching negative result for %d seconds",
                        original_host,
                        int(self.DNS_NEGATIVE_CACHE_TTL),
                    )
                    self._dns_cache[original_host] = ([], finished_at + self.DNS_NEGATIVE_CACHE_TTL)

                return list(resolved_ips)
        finally:
            self._release_host_lock(original_host, lock)

    async def _send_with_ip_failover(
        self,
        request: httpx2.Request,
        original_host: str,
        resolved_ips: list[str],
    ) -> httpx2.Response:
        last_error: Exception | None = None
        for idx, ip in enumerate(resolved_ips):
            doh_request = self._build_doh_request(request, original_host, ip)
            try:
                response = await self._transport.handle_async_request(doh_request)
            except (httpx2.ConnectError, httpx2.ConnectTimeout) as e:
                last_error = e
                logger.warning("connection to %s (%s) failed: %s", original_host, ip, e)
                if idx + 1 < len(resolved_ips):
                    continue
                raise
            else:
                if idx > 0:
                    self._promote_ip(original_host, ip)
                return response

        if last_error is not None:
            raise last_error
        raise httpx2.ConnectError(f"DoH resolution failed for {original_host}", request=request)

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        original_host = request.url.host
        if is_ip(original_host) or original_host in self.DOH_HOST_LIST:
            return await self._transport.handle_async_request(request)

        resolved_ips = await self._resolve_ips(original_host)
        if not resolved_ips:
            if Config.doh_fail_open:
                logger.warning("DoH failed for %s; falling back to system DNS (DOH_FAIL_OPEN=true)", original_host)
                return await self._transport.handle_async_request(request)
            raise httpx2.ConnectError(f"DoH resolution failed for {original_host}", request=request)

        return await self._send_with_ip_failover(request, original_host, resolved_ips)

    @override
    async def aclose(self) -> None:
        await self._transport.aclose()


class NhentaiClient(Singleton):
    BASE_URL = "https://nhentai.net"
    _created_instances: ClassVar[weakref.WeakSet[NhentaiClient]] = weakref.WeakSet()

    def __init__(self) -> None:
        super().__init__()
        self._created_instances.add(self)
        max_connections = max(16, Config.download_max_image_workers + 6)
        limits = httpx2.Limits(max_keepalive_connections=8, max_connections=max_connections)
        doh_transport = DoHAsyncTransport(httpx2.AsyncHTTPTransport(limits=limits))
        api_limiter = _build_limiter(Config.nhentai_api_rps, Config.nhentai_api_burst)
        cdn_limiter = _build_limiter(Config.nhentai_cdn_rps, Config.nhentai_cdn_burst)
        rate_limited_transport = RateLimitTransport(
            api_limiter,
            doh_transport,
            cdn_limiter=cdn_limiter,
            acquire_timeout=Config.rate_limit_timeout_seconds,
        )
        retry_transport = RetryAsyncTransport(
            rate_limited_transport,
            attempts=Config.http_retry_attempts,
            wait_max=Config.http_retry_max_wait_seconds,
            cooldown_callback=rate_limited_transport.trigger_cooldown,
        )
        self._client = httpx2.AsyncClient(
            limits=limits,
            headers={"User-Agent": f"nhentai2komga/{__version__} (https://github.com/FoxeiZ/nhentai2komga)"},
            transport=retry_transport,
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
        return headers

    async def _fetch_cdn_config(
        self,
        *,
        fallback: bool = True,
        bypass_cache: bool = False,
    ) -> tuple[CdnConfigResponse, bool]:
        # callers must hold self._cdn_lock before invoking this helper
        now = time.monotonic()
        if not bypass_cache and self._cdn_config is not None and (now - self._cdn_config_updated_at < 3600):
            return self._cdn_config, True

        url = f"{self.BASE_URL}/api/v2/cdn"
        headers = self._get_auth_headers()
        try:
            logger.info("fetching cdn configuration from %s", url)
            response = await self._client.get(url, headers=headers, timeout=10)
            response.raise_for_status()
            cdn_data: CdnConfigResponse = response.json()
            self._cdn_config = cdn_data
            self._cdn_config_updated_at = time.monotonic()
            return cdn_data, True
        except Exception as e:
            if not fallback:
                raise
            logger.error("failed to fetch cdn config: %s", e)

        return (
            {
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
            },
            False,
        )

    async def get_cdn_config(self, fallback: bool = True, bypass_cache: bool = False) -> CdnConfigResponse:
        now = time.monotonic()
        if not bypass_cache and self._cdn_config is not None and (now - self._cdn_config_updated_at < 3600):
            return self._cdn_config

        async with self._cdn_lock:
            config, _ = await self._fetch_cdn_config(fallback=fallback, bypass_cache=bypass_cache)
            return config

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

    async def get_gallery_suggestions(
        self,
        gallery_id: int,
        *,
        tier: str = "all",
        limit: int = 20,
    ) -> SuggestionListResponse | None:
        url = f"{self.BASE_URL}/api/v2/galleries/{gallery_id}/suggestions"
        params: dict[str, str | int] = {"tier": tier, "limit": limit}
        logger.info("fetching tag suggestions for gallery %d (tier=%s, limit=%d)", gallery_id, tier, limit)
        headers = self._get_auth_headers()
        try:
            response = await self._client.get(url, params=params, headers=headers, timeout=30)
            if response.status_code != 200:
                logger.warning(
                    "failed to fetch suggestions for gallery %d: status %d", gallery_id, response.status_code
                )
                return None
            return response.json()
        except Exception as e:
            logger.error("error fetching suggestions for gallery %d: %s", gallery_id, e)
            return None

    async def search_paginated(
        self,
        query: str,
        sort: str = "date",
        page: int = 1,
        *,
        raise_on_error: bool = False,
    ) -> PaginatedResponseGalleryListItem:
        url = f"{self.BASE_URL}/api/v2/search"
        params = {"query": query, "page": page, "sort": sort}
        logger.info("searching with query '%s' on page %d with sort '%s'", query, page, sort)
        headers = self._get_auth_headers()
        try:
            response = await self._client.get(url, params=params, headers=headers, timeout=30)
            if response.status_code != 200:
                logger.warning("failed to search galleries: status %d", response.status_code)
                if raise_on_error:
                    raise UpstreamUnavailableError(f"upstream search returned status {response.status_code}")
                return {"result": [], "num_pages": 0, "per_page": 25, "total": 0}
            return response.json()
        except UpstreamUnavailableError:
            raise
        except Exception as e:
            logger.error("error searching galleries: %s", e)
            if raise_on_error:
                raise UpstreamUnavailableError(f"upstream search failed: {e}") from e
            return {"result": [], "num_pages": 0, "per_page": 25, "total": 0}

    async def search(self, query: str, sort: str = "date", page: int = 1) -> list[GalleryListItem]:
        data = await self.search_paginated(query, sort, page)
        return data.get("result", [])

    async def get_homepage_paginated(
        self,
        page: int = 1,
        *,
        raise_on_error: bool = False,
    ) -> PaginatedResponseGalleryListItem:
        url = f"{self.BASE_URL}/api/v2/galleries"
        params = {"page": page}
        logger.info("fetching homepage galleries on page %d", page)
        headers = self._get_auth_headers()
        try:
            response = await self._client.get(url, params=params, headers=headers, timeout=30)
            if response.status_code != 200:
                logger.warning("failed to fetch homepage galleries: status %d", response.status_code)
                if raise_on_error:
                    raise UpstreamUnavailableError(f"upstream homepage returned status {response.status_code}")
                return {"result": [], "num_pages": 0, "per_page": 25, "total": 0}
            return response.json()
        except UpstreamUnavailableError:
            raise
        except Exception as e:
            logger.error("error fetching homepage galleries: %s", e)
            if raise_on_error:
                raise UpstreamUnavailableError(f"upstream homepage failed: {e}") from e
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
            response = await self._client.post(
                url,
                json=payload,
                headers=headers,
                timeout=30,
                extensions={"retryable": True},
            )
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

        deadline = time.monotonic() + Config.cdn_image_total_timeout_seconds
        last_status: int | None = None
        last_error: str | None = None
        saw_transient = False

        telemetry = _active_transfer_telemetry.get()
        for server_idx, server in enumerate(image_servers):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                last_error = "total cdn image timeout exceeded"
                saw_transient = True
                break
            if server_idx > 0 and telemetry is not None:
                telemetry.failover_count += 1
            url = self._ensure_http_url(f"{server}/{page_path}")
            yielded_any = False
            try:
                async with self._client.stream(
                    "GET",
                    url,
                    timeout=min(30.0, remaining),
                    extensions={"deadline": deadline},
                ) as r:
                    if r.status_code == 200:
                        try:
                            async for chunk in _iter_validated_image_chunks(r):
                                yielded_any = True
                                yield chunk
                            return
                        except ValueError as e:
                            last_status = 200
                            last_error = str(e)
                            saw_transient = True
                            logger.warning("invalid page image from server %s: %s", server, e)
                            continue
                    last_status = r.status_code
                    if _is_transient_status(r.status_code):
                        saw_transient = True
                    logger.warning("failed to stream page from server %s: status %d", server, r.status_code)
            except Exception as e:
                last_error = str(e)
                if isinstance(e, (httpx2.RequestError, TimeoutError, OSError)):
                    saw_transient = True
                logger.error("error streaming page image from %s: %s", url, e)
                if yielded_any:
                    raise
                continue
        raise CdnImageStreamError(
            "Page image not found on any nHentai CDN server",
            last_status=last_status,
            last_error=last_error,
            is_transient=saw_transient,
        )

    async def get_thumbnail_image_stream(self, cover_path: str) -> AsyncGenerator[bytes, None]:
        cdn_config = await self.get_cdn_config()
        thumb_servers = cdn_config.get("thumb_servers", [])
        if not thumb_servers:
            thumb_servers = ["t1.nhentai.net"]

        deadline = time.monotonic() + Config.cdn_image_total_timeout_seconds
        last_status: int | None = None
        last_error: str | None = None
        saw_transient = False

        telemetry = _active_transfer_telemetry.get()
        for server_idx, server in enumerate(thumb_servers):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                last_error = "total cdn image timeout exceeded"
                saw_transient = True
                break
            if server_idx > 0 and telemetry is not None:
                telemetry.failover_count += 1
            url = self._ensure_http_url(f"{server}/{cover_path}")
            yielded_any = False
            try:
                async with self._client.stream(
                    "GET",
                    url,
                    timeout=min(30.0, remaining),
                    extensions={"deadline": deadline},
                ) as r:
                    if r.status_code == 200:
                        try:
                            async for chunk in _iter_validated_image_chunks(r):
                                yielded_any = True
                                yield chunk
                            return
                        except ValueError as e:
                            last_status = 200
                            last_error = str(e)
                            saw_transient = True
                            logger.warning("invalid cover image from server %s: %s", server, e)
                            continue
                    last_status = r.status_code
                    if _is_transient_status(r.status_code):
                        saw_transient = True
                    logger.warning("failed to stream cover from server %s: status %d", server, r.status_code)
            except Exception as e:
                last_error = str(e)
                if isinstance(e, (httpx2.RequestError, TimeoutError, OSError)):
                    saw_transient = True
                logger.error("error streaming cover image from %s: %s", url, e)
                if yielded_any:
                    raise
                continue
        raise CdnImageStreamError(
            "Cover image not found on any nHentai CDN server",
            last_status=last_status,
            last_error=last_error,
            is_transient=saw_transient,
        )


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
                return cached_config  # type: ignore[return-value]

        async with self._cdn_lock:
            if not bypass_cache:
                cached_config = await self._kv.get(cache_key)
                if cached_config and isinstance(cached_config, dict):
                    return cached_config  # type: ignore[return-value]

            config, from_upstream = await self._fetch_cdn_config(fallback=fallback, bypass_cache=bypass_cache)
            if from_upstream:
                await self._kv.put(cache_key, config, ttl=3600)
            return config

    def _cache_cover_path(self, gallery_id: int, gallery: GalleryDetailResponse) -> None:
        cover = gallery.get("cover", {})
        if path := cover.get("path"):
            self._cover_cache.put(gallery_id, path)

    @override
    async def get_gallery(self, gallery_id: int, *, bypass_cache: bool = False) -> GalleryDetailResponse | None:
        if not bypass_cache:
            try:
                cached_gallery = await self._cache.get_series(gallery_id)
                if cached_gallery:
                    logger.info("found cached series %d in SQLite database", gallery_id)
                    self._cache_cover_path(gallery_id, cached_gallery)
                    return cached_gallery
            except Exception as e:
                logger.error("failed to check sqlite database cache: %s", e)

        series = await super().get_gallery(gallery_id)
        if series:
            await self._cache.save_series(series)
            self._cache_cover_path(gallery_id, series)
            return series

        # serve expired SQLite row when upstream is unreachable unless fresh data was requested
        if not bypass_cache:
            try:
                stale_gallery = await self._cache.get_series(gallery_id, check_ttl=False)
                if stale_gallery:
                    logger.warning("upstream fetch failed for series %d, serving stale SQLite cache", gallery_id)
                    self._cache_cover_path(gallery_id, stale_gallery)
                    return stale_gallery
            except Exception as e:
                logger.error("failed to check stale sqlite database cache: %s", e)

        return None

    @override
    async def search_paginated(
        self,
        query: str,
        sort: str = "date",
        page: int = 1,
        *,
        raise_on_error: bool = False,
    ) -> PaginatedResponseGalleryListItem:
        cache_key = f"search_paginated_{query}_{sort}_page_{page}"
        cached_result = await self._kv.get(cache_key)
        if cached_result and isinstance(cached_result, dict):
            cached_page: PaginatedResponseGalleryListItem = cached_result  # type: ignore[assignment]
            items = cached_page.get("result", [])
            if isinstance(items, list):
                self._cache_cover_paths_from_items(items)
            return cached_page

        result = await super().search_paginated(query, sort, page, raise_on_error=raise_on_error)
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
    async def get_homepage_paginated(
        self,
        page: int = 1,
        *,
        raise_on_error: bool = False,
    ) -> PaginatedResponseGalleryListItem:
        cache_key = f"homepage_paginated_page_{page}"
        cached_result = await self._kv.get(cache_key)
        if cached_result and isinstance(cached_result, dict):
            cached_page: PaginatedResponseGalleryListItem = cached_result  # type: ignore[assignment]
            items = cached_page.get("result", [])
            if isinstance(items, list):
                self._cache_cover_paths_from_items(items)
            return cached_page

        result = await super().get_homepage_paginated(page, raise_on_error=raise_on_error)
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
            f"{Config.cache_path}/galleries/{media_id}/{page_num}{Path(urlsplit(page_path).path).suffix.lower()}"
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

        tmp_path = cache_path.with_name(f"{cache_path.name}.{uuid.uuid4().hex}.tmp")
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
        cache_path = await anyio.Path(
            f"{Config.cache_path}/galleries/{media_id}/{Path(urlsplit(cover_path).path).name}"
        ).resolve()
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

        tmp_path = cache_path.with_name(f"{cache_path.name}.{uuid.uuid4().hex}.tmp")
        written_bytes = 0
        try:
            async with await tmp_path.open("wb") as f:
                async for chunk in super().get_thumbnail_image_stream(cover_path):
                    await f.write(chunk)
                    written_bytes += len(chunk)
                    yield chunk
            if written_bytes == 0:
                raise ValueError("received empty thumbnail stream")
            await tmp_path.replace(cache_path)
        except BaseException:
            if await tmp_path.exists():
                with suppress(OSError):
                    await tmp_path.unlink()
            raise
        await self._kv.put(media_id, str(cache_path), 86400, "thumbnail")
