# pyright: reportPrivateUsage=false
from __future__ import annotations

import asyncio
import os
import shutil
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from fastapi import HTTPException

from src.client.nhentai import (
    CdnImageStreamError,
    DoHAsyncTransport,
    NhentaiClient,
    NhentaiClientWithCache,
    RateLimitTransport,
    RetryAsyncTransport,
    _build_limiter,
    capture_transfer_telemetry,
)
from src.config import Config, ConfigSingleton
from src.downloader import DownloadPool, DownloadProgressWithLock
from src.enums import DownloadStatus
from src.manga import _GalleryScanner
from src.routes._common import open_cdn_streaming_response
from tests.conftest import make_test_gallery

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from fastapi.testclient import TestClient

_MISSING = object()


class _ScriptedTransport(httpx2.AsyncBaseTransport):
    def __init__(self, outcomes: list[httpx2.Response | Exception]) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.calls += 1
        item = self.outcomes.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _snapshot_config(keys: list[str]) -> dict[str, Any]:
    return {key: Config._config.get(key, _MISSING) for key in keys}


def _restore_config(snapshot: dict[str, Any]) -> None:
    for key, value in snapshot.items():
        if value is _MISSING:
            Config._config.pop(key, None)
        else:
            Config._config[key] = value


def test_config_phase2_defaults_and_clamping() -> None:
    keys = [
        "NHENTAI_API_RPS",
        "NHENTAI_API_BURST",
        "NHENTAI_CDN_RPS",
        "NHENTAI_CDN_BURST",
        "RATE_LIMIT_TIMEOUT_SECONDS",
        "HTTP_RETRY_ATTEMPTS",
        "HTTP_RETRY_MAX_WAIT_SECONDS",
        "CDN_IMAGE_TOTAL_TIMEOUT_SECONDS",
        "DOWNLOAD_MAX_WORKERS",
        "DOWNLOAD_MAX_IMAGE_WORKERS",
    ]
    snapshot = _snapshot_config(keys)
    try:
        for key in keys:
            Config._config.pop(key, None)
        assert Config.nhentai_api_rps == 3.0
        assert Config.nhentai_api_burst == 3
        assert Config.nhentai_cdn_rps == 6.0
        assert Config.nhentai_cdn_burst == 6
        assert Config.rate_limit_timeout_seconds == 30.0
        assert Config.http_retry_attempts == 4
        assert Config.http_retry_max_wait_seconds == 30.0
        assert Config.cdn_image_total_timeout_seconds == 90.0
        assert Config.download_max_workers == 5
        assert Config.download_max_image_workers == 10

        Config.set("NHENTAI_API_RPS", 0.1)
        Config.set("NHENTAI_API_BURST", 0)
        Config.set("NHENTAI_CDN_RPS", 0.1)
        Config.set("NHENTAI_CDN_BURST", 0)
        Config.set("RATE_LIMIT_TIMEOUT_SECONDS", 0.2)
        Config.set("HTTP_RETRY_ATTEMPTS", 0)
        Config.set("HTTP_RETRY_MAX_WAIT_SECONDS", 0.2)
        Config.set("CDN_IMAGE_TOTAL_TIMEOUT_SECONDS", 1.0)
        Config.set("DOWNLOAD_MAX_WORKERS", 0)
        Config.set("DOWNLOAD_MAX_IMAGE_WORKERS", 0)
        assert Config.nhentai_api_rps == 0.5
        assert Config.nhentai_api_burst == 1
        assert Config.nhentai_cdn_rps == 0.5
        assert Config.nhentai_cdn_burst == 1
        assert Config.rate_limit_timeout_seconds == 1.0
        assert Config.http_retry_attempts == 1
        assert Config.http_retry_max_wait_seconds == 1.0
        assert Config.cdn_image_total_timeout_seconds == 5.0
        assert Config.download_max_workers == 1
        assert Config.download_max_image_workers == 1

        Config.set("HTTP_RETRY_ATTEMPTS", 50)
        Config.set("DOWNLOAD_MAX_WORKERS", 99)
        Config.set("DOWNLOAD_MAX_IMAGE_WORKERS", 999)
        assert Config.http_retry_attempts == 10
        assert Config.download_max_workers == 20
        assert Config.download_max_image_workers == 50
    finally:
        _restore_config(snapshot)


def test_config_env_parsing_float_and_bool_before_int() -> None:
    def _load_with_env(env: dict[str, str]) -> ConfigSingleton:
        cfg = ConfigSingleton.__new__(ConfigSingleton)
        cfg._config = {}
        with (
            patch.dict(os.environ, env, clear=True),
            patch("src.config.load_dotenv"),
            patch("src.config.find_dotenv", return_value=""),
        ):
            cfg._load_from_env()
        return cfg

    parsed = _load_with_env(
        {
            "NHENTAI_API_RPS": "1.75",
            "NHENTAI_API_BURST": "5",
            "NHENTAI_CDN_RPS": "8.5",
            "NHENTAI_CDN_BURST": "12",
            "RATE_LIMIT_TIMEOUT_SECONDS": "12.5",
            "HTTP_RETRY_ATTEMPTS": "6",
            "HTTP_RETRY_MAX_WAIT_SECONDS": "15.25",
            "CDN_IMAGE_TOTAL_TIMEOUT_SECONDS": "45.5",
            "DOWNLOAD_MAX_WORKERS": "4",
            "DOWNLOAD_MAX_IMAGE_WORKERS": "14",
            "LOG_FUNCTION_CALL": "true",
            "DOH_FAIL_OPEN": "yes",
            "MAINTENANCE_ENABLED": "1",
            "AUTH_ENABLED": "false",
        }
    )
    assert parsed.nhentai_api_rps == 1.75
    assert parsed.nhentai_api_burst == 5
    assert parsed.nhentai_cdn_rps == 8.5
    assert parsed.nhentai_cdn_burst == 12
    assert parsed.rate_limit_timeout_seconds == 12.5
    assert parsed.http_retry_attempts == 6
    assert parsed.http_retry_max_wait_seconds == 15.25
    assert parsed.cdn_image_total_timeout_seconds == 45.5
    assert parsed.download_max_workers == 4
    assert parsed.download_max_image_workers == 14
    assert parsed.get("LOG_FUNCTION_CALL") is True
    assert parsed.get("DOH_FAIL_OPEN") is True
    assert parsed.get("MAINTENANCE_ENABLED") is True
    assert parsed.get("AUTH_ENABLED") is False

    invalid = _load_with_env(
        {
            "NHENTAI_API_RPS": "not-a-float",
            "HTTP_RETRY_ATTEMPTS": "not-an-int",
        }
    )
    assert invalid.nhentai_api_rps == 3.0
    assert invalid.http_retry_attempts == 4


async def test_h4_get_cdn_config_does_not_persist_fallback() -> None:
    client = NhentaiClientWithCache()
    old_config = client._cdn_config
    old_updated = client._cdn_config_updated_at
    bad_response = httpx2.Response(503, request=httpx2.Request("GET", "https://nhentai.net/api/v2/cdn"))
    try:
        client._cdn_config = None
        client._cdn_config_updated_at = 0.0
        await client._kv.remove("cdn_config")

        with patch.object(client._client, "get", new_callable=AsyncMock, return_value=bad_response):
            fallback = await client.get_cdn_config(fallback=True)
            assert fallback["image_servers"][0] == "i1.nhentai.net"
            assert client._cdn_config is None
            assert await client._kv.get("cdn_config") is None

            with pytest.raises(httpx2.HTTPStatusError):
                await client.get_cdn_config(fallback=False)
    finally:
        client._cdn_config = old_config
        client._cdn_config_updated_at = old_updated
        await client._kv.remove("cdn_config")


async def test_h4_get_cdn_config_coalesces_concurrent_misses() -> None:
    client = NhentaiClientWithCache()
    old_config = client._cdn_config
    old_updated = client._cdn_config_updated_at
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0
    payload = {"image_servers": ["i9.example"], "thumb_servers": ["t9.example"]}

    async def fake_get(url: str, **kwargs: object) -> httpx2.Response:
        nonlocal calls
        calls += 1
        started.set()
        await asyncio.wait_for(release.wait(), timeout=5.0)
        return httpx2.Response(200, json=payload, request=httpx2.Request("GET", url))

    try:
        client._cdn_config = None
        client._cdn_config_updated_at = 0.0
        await client._kv.remove("cdn_config")

        with patch.object(client._client, "get", side_effect=fake_get):
            task_one = asyncio.create_task(client.get_cdn_config())
            await asyncio.wait_for(started.wait(), timeout=5.0)
            task_two = asyncio.create_task(client.get_cdn_config())
            await asyncio.sleep(0)
            release.set()
            res_one, res_two = await asyncio.wait_for(asyncio.gather(task_one, task_two), timeout=5.0)

        assert calls == 1
        assert res_one == payload
        assert res_two == payload
        assert await client._kv.get("cdn_config") == payload
    finally:
        release.set()
        client._cdn_config = old_config
        client._cdn_config_updated_at = old_updated
        await client._kv.remove("cdn_config")


def test_h5_client_wires_separate_api_and_cdn_limiters() -> None:
    client = NhentaiClient()
    retry_transport = client._client._transport
    assert isinstance(retry_transport, RetryAsyncTransport)
    rate_limited = retry_transport._transport
    assert isinstance(rate_limited, RateLimitTransport)
    assert rate_limited._cdn_limiter is not None
    assert rate_limited._limiter is not rate_limited._cdn_limiter
    assert rate_limited._select_limiter("nhentai.net")[0] == "api"
    assert rate_limited._select_limiter("www.nhentai.net")[0] == "api"
    assert rate_limited._select_limiter("i1.nhentai.net")[0] == "cdn"
    assert rate_limited._select_limiter("t2.nhentai.net")[0] == "cdn"


async def test_h5_split_limiters_cdn_exhaustion_does_not_block_api() -> None:
    inner = _ScriptedTransport([httpx2.Response(200, text="cdn-ok"), httpx2.Response(200, text="api-ok")])
    transport = RateLimitTransport(
        _build_limiter(10.0, 2),
        inner,
        cdn_limiter=_build_limiter(0.5, 1),
        acquire_timeout=0.05,
    )
    cdn_first = await transport.handle_async_request(httpx2.Request("GET", "https://i1.nhentai.net/galleries/1/1.jpg"))
    assert cdn_first.status_code == 200

    with pytest.raises(httpx2.ConnectTimeout):
        await transport.handle_async_request(httpx2.Request("GET", "https://i1.nhentai.net/galleries/1/2.jpg"))

    api_resp = await transport.handle_async_request(httpx2.Request("GET", "https://nhentai.net/api/v2/galleries/1"))
    assert api_resp.status_code == 200
    assert inner.calls == 2


async def test_h5_rate_limit_acquire_timeout_raises_connect_timeout() -> None:
    inner = _ScriptedTransport([httpx2.Response(200, text="ok")])
    transport = RateLimitTransport(_build_limiter(0.5, 1), inner, acquire_timeout=0.05)

    first = await transport.handle_async_request(httpx2.Request("GET", "https://nhentai.net/api/v2/galleries/1"))
    assert first.status_code == 200

    with pytest.raises(httpx2.ConnectTimeout):
        await transport.handle_async_request(httpx2.Request("GET", "https://nhentai.net/api/v2/galleries/2"))
    assert inner.calls == 1


async def test_h5_shared_host_cooldown_delays_concurrent_worker() -> None:
    cooldown_applied = asyncio.Event()
    dispatched: dict[str, float] = {}

    class CooldownInner(httpx2.AsyncBaseTransport):
        def __init__(self) -> None:
            self.w1_calls = 0

        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            dispatched[request.url.path] = time.monotonic()
            if request.url.path == "/w1":
                self.w1_calls += 1
                if self.w1_calls == 1:
                    return httpx2.Response(429, headers={"Retry-After": "0.25"}, request=request)
            return httpx2.Response(200, text="ok", request=request)

    inner = CooldownInner()
    rate_limited = RateLimitTransport(_build_limiter(50.0, 20), inner, acquire_timeout=2.0)

    def on_cooldown(host: str, delay: float) -> None:
        rate_limited.trigger_cooldown(host, delay)
        cooldown_applied.set()

    retry_transport = RetryAsyncTransport(
        rate_limited,
        attempts=2,
        wait_initial=0.0,
        wait_max=5.0,
        wait_jitter=0.0,
        cooldown_callback=on_cooldown,
    )

    async def worker_one() -> httpx2.Response:
        return await retry_transport.handle_async_request(httpx2.Request("GET", "https://i1.example/w1"))

    async def worker_two() -> tuple[httpx2.Response, float]:
        await asyncio.wait_for(cooldown_applied.wait(), timeout=5.0)
        started_at = time.monotonic()
        resp = await rate_limited.handle_async_request(httpx2.Request("GET", "https://i1.example/w2"))
        return resp, started_at

    resp_one, (resp_two, w2_started) = await asyncio.wait_for(asyncio.gather(worker_one(), worker_two()), timeout=5.0)
    assert resp_one.status_code == 200
    assert resp_two.status_code == 200
    assert dispatched["/w2"] - w2_started >= 0.2


def test_h6a_parse_retry_after_http_date() -> None:
    transport = RetryAsyncTransport(_ScriptedTransport([]), wait_max=30.0)
    future_header = format_datetime(datetime.now(UTC) + timedelta(seconds=10), usegmt=True)
    far_future_header = format_datetime(datetime.now(UTC) + timedelta(seconds=120), usegmt=True)
    past_header = format_datetime(datetime.now(UTC) - timedelta(seconds=10), usegmt=True)

    parsed_future = transport._parse_retry_after(httpx2.Response(429, headers={"Retry-After": future_header}))
    assert parsed_future is not None
    assert 0.0 < parsed_future <= 11.0

    assert transport._parse_retry_after(httpx2.Response(429, headers={"Retry-After": far_future_header})) == 30.0
    assert transport._parse_retry_after(httpx2.Response(429, headers={"Retry-After": past_header})) == 0.0
    assert transport._parse_retry_after(httpx2.Response(429, headers={"Retry-After": "not-a-date"})) is None


async def test_h6b_retry_after_zero_skips_backoff_sleep() -> None:
    inner = _ScriptedTransport(
        [
            httpx2.Response(429, headers={"Retry-After": "0"}),
            httpx2.Response(200, text="ok"),
        ]
    )
    transport = RetryAsyncTransport(inner, attempts=2, wait_initial=5.0, wait_max=30.0, wait_jitter=1.0)
    with patch("src.client.nhentai.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        resp = await transport.handle_async_request(httpx2.Request("GET", "https://retry.example/"))

    assert resp.status_code == 200
    assert inner.calls == 2
    mock_sleep.assert_not_awaited()


async def test_h6c_does_not_retry_http_431() -> None:
    inner = _ScriptedTransport([httpx2.Response(431, text="headers too large")])
    transport = RetryAsyncTransport(inner, attempts=3, wait_initial=0.0, wait_max=0.0, wait_jitter=0.0)
    resp = await transport.handle_async_request(httpx2.Request("GET", "https://retry.example/"))
    assert resp.status_code == 431
    assert inner.calls == 1


async def test_h6d_post_retry_requires_opt_in_extension() -> None:
    inner_default = _ScriptedTransport([httpx2.Response(503)])
    transport_default = RetryAsyncTransport(inner_default, attempts=3, wait_initial=0.0, wait_max=0.0, wait_jitter=0.0)
    resp_default = await transport_default.handle_async_request(httpx2.Request("POST", "https://retry.example/"))
    assert resp_default.status_code == 503
    assert inner_default.calls == 1

    inner_opted = _ScriptedTransport([httpx2.Response(503), httpx2.Response(200, text="ok")])
    transport_opted = RetryAsyncTransport(inner_opted, attempts=3, wait_initial=0.0, wait_max=0.0, wait_jitter=0.0)
    opted_req = httpx2.Request("POST", "https://retry.example/", extensions={"retryable": True})
    resp_opted = await transport_opted.handle_async_request(opted_req)
    assert resp_opted.status_code == 200
    assert inner_opted.calls == 2

    client = NhentaiClient()
    fake_resp = httpx2.Response(200, json=[], request=httpx2.Request("POST", "https://nhentai.net/api/v2/tags/search"))
    with patch.object(client._client, "post", new_callable=AsyncMock, return_value=fake_resp) as mock_post:
        assert await client.search_tags("test") == []
    assert mock_post.await_args is not None
    assert mock_post.await_args.kwargs.get("extensions") == {"retryable": True}


@pytest.mark.parametrize("kind", ["page", "thumb"])
@pytest.mark.parametrize(
    ("status_code", "expected_transient", "expected_http_status"),
    [
        (429, True, 429),
        (503, True, 502),
        (404, False, 404),
    ],
)
async def test_m9_stream_errors_status_mapping(
    kind: str,
    status_code: int,
    expected_transient: bool,
    expected_http_status: int,
) -> None:
    client = NhentaiClient()
    cdn_cfg = {"image_servers": ["i1.example"], "thumb_servers": ["t1.example"]}

    @asynccontextmanager
    async def fake_stream(
        method: str,
        url: str,
        timeout: float = 30.0,
        extensions: dict[str, object] | None = None,
    ) -> AsyncGenerator[httpx2.Response, None]:
        yield httpx2.Response(status_code, request=httpx2.Request(method, url))

    with (
        patch.object(client, "get_cdn_config", new_callable=AsyncMock, return_value=cdn_cfg),
        patch.object(client._client, "stream", side_effect=fake_stream),
        pytest.raises(CdnImageStreamError) as exc_info,
    ):
        stream = (
            client.get_page_image_stream("galleries/1/1.jpg")
            if kind == "page"
            else client.get_thumbnail_image_stream("galleries/1/cover.jpg")
        )
        async for _ in stream:
            pass

    err = exc_info.value
    assert err.last_status == status_code
    assert err.is_transient is expected_transient
    assert err.suggested_http_status == expected_http_status


@pytest.mark.parametrize("kind", ["page", "thumb"])
async def test_m9_stream_total_deadline_stops_failover(kind: str) -> None:
    snapshot = _snapshot_config(["CDN_IMAGE_TOTAL_TIMEOUT_SECONDS"])
    client = NhentaiClient()
    cdn_cfg = {
        "image_servers": ["i1.example", "i2.example", "i3.example"],
        "thumb_servers": ["t1.example", "t2.example", "t3.example"],
    }
    attempted_urls: list[str] = []
    seen_extensions: list[dict[str, object] | None] = []
    now = 100.0

    def fake_monotonic() -> float:
        return now

    @asynccontextmanager
    async def fake_stream(
        method: str,
        url: str,
        timeout: float = 30.0,
        extensions: dict[str, object] | None = None,
    ) -> AsyncGenerator[httpx2.Response, None]:
        nonlocal now
        attempted_urls.append(url)
        seen_extensions.append(extensions)
        now = 110.0
        yield httpx2.Response(503, request=httpx2.Request(method, url))

    try:
        Config.set("CDN_IMAGE_TOTAL_TIMEOUT_SECONDS", 5.0)
        with (
            patch.object(client, "get_cdn_config", new_callable=AsyncMock, return_value=cdn_cfg),
            patch.object(client._client, "stream", side_effect=fake_stream),
            patch("src.client.nhentai.time.monotonic", side_effect=fake_monotonic),
            pytest.raises(CdnImageStreamError) as exc_info,
        ):
            stream = (
                client.get_page_image_stream("galleries/1/1.jpg")
                if kind == "page"
                else client.get_thumbnail_image_stream("galleries/1/cover.jpg")
            )
            async for _ in stream:
                pass

        assert len(attempted_urls) == 1
        assert seen_extensions == [{"deadline": 105.0}]
        assert exc_info.value.is_transient is True
        assert exc_info.value.suggested_http_status == 502
        assert exc_info.value.last_error == "total cdn image timeout exceeded"
    finally:
        _restore_config(snapshot)


@pytest.mark.parametrize(
    ("last_status", "is_transient", "expected_http_status"),
    [
        (429, True, 429),
        (503, True, 502),
        (404, False, 404),
    ],
)
async def test_m9_open_cdn_streaming_response_maps_status(
    last_status: int,
    is_transient: bool,
    expected_http_status: int,
) -> None:
    closed = False

    async def failing_stream() -> AsyncGenerator[bytes, None]:
        nonlocal closed
        try:
            raise CdnImageStreamError("upstream failure", last_status=last_status, is_transient=is_transient)
            yield b""
        finally:
            closed = True

    with pytest.raises(HTTPException) as exc_info:
        await open_cdn_streaming_response(failing_stream(), media_type="image/jpeg")

    assert exc_info.value.status_code == expected_http_status
    assert closed is True


@pytest.mark.parametrize(
    ("last_status", "is_transient", "expected_http_status"),
    [
        (429, True, 429),
        (503, True, 502),
        (404, False, 404),
    ],
)
def test_m9_routes_map_cdn_stream_error_to_http_status(
    client: TestClient,
    last_status: int,
    is_transient: bool,
    expected_http_status: int,
) -> None:
    gid = 991001
    gallery = make_test_gallery(gid)

    async def failing_thumb(media_id: str, cover_path: str) -> AsyncGenerator[bytes, None]:
        raise CdnImageStreamError("cover failed", last_status=last_status, is_transient=is_transient)
        yield b""

    async def failing_page(page_num: int, media_id: str, page_path: str) -> AsyncGenerator[bytes, None]:
        raise CdnImageStreamError("page failed", last_status=last_status, is_transient=is_transient)
        yield b""

    with (
        patch.object(_GalleryScanner, "get_chapter_file", new_callable=AsyncMock, return_value=None),
        patch.object(
            NhentaiClientWithCache,
            "get_cover_path",
            new_callable=AsyncMock,
            return_value=f"galleries/{gid}/cover.jpg",
        ),
        patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery),
        patch.object(NhentaiClientWithCache, "get_thumbnail_image_cache", side_effect=failing_thumb),
        patch.object(NhentaiClientWithCache, "get_page_image_cache", side_effect=failing_page),
    ):
        thumb_resp = client.get(f"/api/v1/series/{gid}/thumbnail")
        page_resp = client.get(f"/api/v1/books/{gid}-1/pages/1")

    assert thumb_resp.status_code == expected_http_status
    assert page_resp.status_code == expected_http_status


async def test_l2_download_image_empty_stream_records_error_and_cleans_tmp() -> None:
    pool = DownloadPool()
    gid = 991002
    work_dir = Path(Config.gallery_path) / "test-l2-empty"
    work_dir.mkdir(parents=True, exist_ok=True)
    dest_path = work_dir / "1.jpg"
    tmp_path = dest_path.with_suffix(".jpg.tmp")
    progress_ctx = DownloadProgressWithLock(gallery_id=gid, total_images=1)

    async def empty_stream(page_path: str) -> AsyncGenerator[bytes, None]:
        if False:
            yield b""

    try:
        async with pool._lock:
            pool._progress[gid] = progress_ctx
        with patch.object(NhentaiClientWithCache, "get_page_image_stream", side_effect=empty_stream):
            await pool._download_image("galleries/empty/1.jpg", 1, "jpg", dest_path, gid)

        async with progress_ctx.context_lock() as progress:
            assert progress.failed_images == 1
            assert progress.downloaded_images == 0
            assert progress.status == DownloadStatus.FAILED
            assert progress.error == "received empty image stream"

        assert not dest_path.exists()
        assert not tmp_path.exists()
        assert list(work_dir.glob("*.tmp")) == []
    finally:
        async with pool._lock:
            pool._progress.pop(gid, None)
        pool.clear_history()
        shutil.rmtree(work_dir, ignore_errors=True)


async def test_b03_retry_transport_does_not_retry_rate_limit_timeout() -> None:
    inner = _ScriptedTransport([httpx2.Response(200, text="ok")])

    class CountingRateLimitTransport(RateLimitTransport):
        def __init__(self) -> None:
            super().__init__(_build_limiter(0.5, 1), inner, acquire_timeout=0.05)
            self.calls = 0

        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            self.calls += 1
            return await super().handle_async_request(request)

    rate_limited = CountingRateLimitTransport()
    retry_transport = RetryAsyncTransport(
        rate_limited,
        attempts=3,
        wait_initial=0.0,
        wait_max=1.0,
        wait_jitter=0.0,
    )

    first = await retry_transport.handle_async_request(httpx2.Request("GET", "https://i1.example/1.jpg"))
    assert first.status_code == 200

    with capture_transfer_telemetry() as telemetry, pytest.raises(httpx2.ConnectTimeout):
        await retry_transport.handle_async_request(httpx2.Request("GET", "https://i1.example/2.jpg"))

    assert rate_limited.calls == 2
    assert inner.calls == 1
    assert telemetry.retry_count == 0


@pytest.mark.parametrize("raw_value", ["NaN", "inf", "-inf", "-5", "-0.1"])
def test_b04_parse_retry_after_rejects_nan_inf_and_negative(raw_value: str) -> None:
    transport = RetryAsyncTransport(_ScriptedTransport([]), wait_max=30.0)
    resp = httpx2.Response(429, headers={"Retry-After": raw_value})
    assert transport._parse_retry_after(resp) is None


async def test_b05_retry_sleep_bounded_by_request_deadline() -> None:
    cooldown_calls: list[tuple[str, float]] = []
    inner = _ScriptedTransport([httpx2.Response(429, headers={"Retry-After": "25"})])
    transport = RetryAsyncTransport(
        inner,
        attempts=3,
        wait_initial=1.0,
        wait_max=30.0,
        wait_jitter=0.0,
        cooldown_callback=lambda host, delay: cooldown_calls.append((host, delay)),
    )
    req = httpx2.Request("GET", "https://i1.example/1.jpg", extensions={"deadline": 105.0})
    with (
        patch("src.client.nhentai.time.monotonic", return_value=100.0),
        patch("src.client.nhentai.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
    ):
        resp = await transport.handle_async_request(req)

    assert resp.status_code == 429
    assert inner.calls == 1
    mock_sleep.assert_not_awaited()
    assert cooldown_calls == [("i1.example", 25.0)]

    exc_inner = _ScriptedTransport([httpx2.ReadTimeout("slow")])
    exc_transport = RetryAsyncTransport(exc_inner, attempts=3, wait_initial=10.0, wait_max=30.0, wait_jitter=0.0)
    exc_req = httpx2.Request("GET", "https://i1.example/2.jpg", extensions={"deadline": 105.0})
    with (
        patch("src.client.nhentai.time.monotonic", return_value=100.0),
        patch("src.client.nhentai.asyncio.sleep", new_callable=AsyncMock) as mock_exc_sleep,
        pytest.raises(httpx2.ReadTimeout),
    ):
        await exc_transport.handle_async_request(exc_req)

    assert exc_inner.calls == 1
    mock_exc_sleep.assert_not_awaited()


async def test_b05_cooldown_respects_request_deadline() -> None:
    inner = _ScriptedTransport([httpx2.Response(200, text="ok")])
    rate_limited = RateLimitTransport(_build_limiter(10.0, 5), inner, acquire_timeout=1.0)
    mono_now = 100.0
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        nonlocal mono_now
        slept.append(seconds)
        mono_now += seconds

    with patch("src.client.nhentai.time.monotonic", side_effect=lambda: mono_now):
        rate_limited.trigger_cooldown("i1.example", 25.0)
        req = httpx2.Request("GET", "https://i1.example/1.jpg", extensions={"deadline": 105.0})
        with (
            patch("src.client.nhentai.asyncio.sleep", side_effect=fake_sleep),
            pytest.raises(httpx2.ConnectTimeout),
        ):
            await rate_limited.handle_async_request(req)

    assert inner.calls == 0
    assert slept == []


async def test_monotonic_dns_cache_and_cdn_config_ttl() -> None:
    host = "monotonic-audit.example"
    client = NhentaiClient()
    old_cdn = client._cdn_config
    old_updated = client._cdn_config_updated_at
    old_dns = DoHAsyncTransport._dns_cache.pop(host, None)
    wall_now = 1_700_000_000.0
    mono_now = 500.0
    transport = DoHAsyncTransport(_ScriptedTransport([]))
    cdn_payload = {"image_servers": ["i1.example"], "thumb_servers": ["t1.example"]}

    try:
        with (
            patch("src.client.nhentai.time.time", side_effect=lambda: wall_now),
            patch("src.client.nhentai.time.monotonic", side_effect=lambda: mono_now),
            patch.object(transport, "_query_provider", new_callable=AsyncMock, return_value=(["203.0.113.1"], 60.0)),
        ):
            first_ips = await transport._resolve_ips(host)
            assert first_ips == ["203.0.113.1"]
            wall_now -= 7200.0
            mono_now += 61.0
            with patch.object(
                transport,
                "_query_provider",
                new_callable=AsyncMock,
                return_value=(["203.0.113.2"], 60.0),
            ):
                refreshed_ips = await transport._resolve_ips(host)
            assert refreshed_ips == ["203.0.113.2"]

        client._cdn_config = None
        client._cdn_config_updated_at = 0.0
        wall_now = 1_700_000_000.0
        mono_now = 500.0
        cdn_resp = httpx2.Response(
            200, json=cdn_payload, request=httpx2.Request("GET", "https://nhentai.net/api/v2/cdn")
        )
        with (
            patch("src.client.nhentai.time.time", side_effect=lambda: wall_now),
            patch("src.client.nhentai.time.monotonic", side_effect=lambda: mono_now),
            patch.object(client._client, "get", new_callable=AsyncMock, return_value=cdn_resp) as mock_get,
        ):
            assert await client.get_cdn_config() == cdn_payload
            assert mock_get.await_count == 1
            wall_now -= 7200.0
            mono_now += 3601.0
            assert await client.get_cdn_config() == cdn_payload
            assert mock_get.await_count == 2
    finally:
        client._cdn_config = old_cdn
        client._cdn_config_updated_at = old_updated
        if old_dns is None:
            DoHAsyncTransport._dns_cache.pop(host, None)
        else:
            DoHAsyncTransport._dns_cache[host] = old_dns
