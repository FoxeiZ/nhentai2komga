# pyright: reportPrivateUsage=false
from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2

from src.client.nhentai import (
    DoHAsyncTransport,
    NhentaiClient,
    NhentaiClientWithCache,
    RateLimitTransport,
    RetryAsyncTransport,
)
from src.config import Config


async def test_auth_headers() -> None:
    clean_env = {k: v for k, v in os.environ.items() if k not in ("NHENTAI_API_KEY", "NHENTAI_USER_TOKEN")}
    old_api_key = Config.get("API_KEY")
    nhentai_client = NhentaiClient.__new__(NhentaiClient)
    try:
        Config.set("API_KEY", "cfg-key")
        nhentai_client.__init__()
        assert "authorization" not in nhentai_client._client.headers
        Config.set("API_KEY", None)
        with patch.dict(os.environ, clean_env, clear=True):
            assert nhentai_client._get_auth_headers() == {}
            os.environ["NHENTAI_API_KEY"] = "test-key"
            os.environ["NHENTAI_USER_TOKEN"] = "test-token"  # noqa: S105
            assert nhentai_client._get_auth_headers() == {"Authorization": "Key test-key"}
            os.environ.pop("NHENTAI_API_KEY")
            assert nhentai_client._get_auth_headers() == {"Authorization": "User test-token"}
            os.environ.pop("NHENTAI_USER_TOKEN")
            Config.set("API_KEY", "cfg-key")
            assert nhentai_client._get_auth_headers() == {"Authorization": "Key cfg-key"}
    finally:
        Config.set("API_KEY", old_api_key)
        await nhentai_client._client.aclose()


async def test_get_gallery_inflight() -> None:
    nhentai_client = NhentaiClient()
    started_a = asyncio.Event()
    started_b = asyncio.Event()
    release_a = asyncio.Event()

    def make_response(gallery_id: int) -> MagicMock:
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"id": gallery_id}
        return response

    async def fake_get(url: str, **kwargs: object) -> MagicMock:
        if url.endswith("/111111"):
            started_a.set()
            await release_a.wait()
            return make_response(111111)
        if url.endswith("/222222"):
            started_b.set()
            return make_response(222222)
        raise AssertionError(f"unexpected url {url}")

    with patch.object(nhentai_client._client, "get", side_effect=fake_get):
        owner = asyncio.create_task(nhentai_client.get_gallery(111111))
        waiter = None
        other = None
        try:
            await asyncio.wait_for(started_a.wait(), timeout=2)
            waiter = asyncio.create_task(nhentai_client.get_gallery(111111))
            await asyncio.sleep(0)
            other = asyncio.create_task(nhentai_client.get_gallery(222222))
            await asyncio.wait_for(started_b.wait(), timeout=2)
            assert await asyncio.wait_for(other, timeout=2) == {"id": 222222}
            owner.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await owner
            release_a.set()
            assert await asyncio.wait_for(waiter, timeout=2) == {"id": 111111}
        finally:
            release_a.set()
            for task in (owner, waiter, other):
                if task is not None and not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
        await asyncio.sleep(0)
        assert 111111 not in nhentai_client._gallery_in_flight
        assert 222222 not in nhentai_client._gallery_in_flight


async def test_health_cdn_dependency() -> None:
    nhentai_client = NhentaiClientWithCache()
    bad_response = httpx2.Response(503, request=httpx2.Request("GET", "https://nhentai.net/api/v2/cdn"))
    good_config = {"image_servers": ["i.example"], "thumb_servers": ["t.example"]}
    old_cdn_config = nhentai_client._cdn_config
    old_updated = nhentai_client._cdn_config_updated_at
    try:
        nhentai_client._cdn_config = None
        nhentai_client._cdn_config_updated_at = 0.0
        with patch.object(nhentai_client._client, "get", new_callable=AsyncMock, return_value=bad_response):
            try:
                await nhentai_client.get_cdn_config(fallback=False, bypass_cache=True)
                raise AssertionError("expected CDN non-200 to raise when fallback=False")
            except httpx2.HTTPStatusError:
                pass
            fallback = await nhentai_client.get_cdn_config(fallback=True, bypass_cache=True)
            assert fallback["image_servers"][0] == "i1.nhentai.net"

        await nhentai_client._kv.put("cdn_config", good_config, ttl=3600)
        nhentai_client._cdn_config = good_config
        nhentai_client._cdn_config_updated_at = time.time()
        with patch.object(nhentai_client._client, "get", new_callable=AsyncMock, return_value=bad_response):
            try:
                await nhentai_client.get_cdn_config(fallback=False, bypass_cache=True)
                raise AssertionError("expected bypass_cache to ignore cached CDN config")
            except httpx2.HTTPStatusError:
                pass
    finally:
        nhentai_client._cdn_config = old_cdn_config
        nhentai_client._cdn_config_updated_at = old_updated
        await nhentai_client._kv.remove("cdn_config")


async def test_doh_hardening() -> None:
    assert not issubclass(DoHAsyncTransport, RateLimitTransport)
    providers = dict(DoHAsyncTransport.DOH_PROVIDERS)
    assert providers["https://1.1.1.1/dns-query"] is None
    assert providers["https://dns.google/dns-query"] == "8.8.8.8"
    assert providers["https://dns.quad9.net/dns-query"] == "9.9.9.9"

    calls: list[tuple[str, str, str | None]] = []

    class FakeInnerTransport(httpx2.AsyncBaseTransport):
        def __init__(self, fail_hosts: set[str] | None = None) -> None:
            self.fail_hosts = fail_hosts or set()

        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            calls.append((request.url.host, request.headers.get("Host", ""), request.extensions.get("sni_hostname")))
            if request.url.host in self.fail_hosts:
                raise httpx2.ConnectError("simulated connect failure", request=request)
            return httpx2.Response(200, text="ok")

    old_fail_open = Config.get("DOH_FAIL_OPEN")
    DoHAsyncTransport._dns_cache.clear()
    try:
        Config.set("DOH_FAIL_OPEN", False)
        transport = DoHAsyncTransport(FakeInnerTransport())
        with patch("src.client.nhentai.dns.asyncquery.https", new_callable=AsyncMock) as mock_https:
            mock_https.side_effect = RuntimeError("doh down")
            try:
                await transport.handle_async_request(httpx2.Request("GET", "https://failclosed.example/"))
                raise AssertionError("expected ConnectError when DOH_FAIL_OPEN is False")
            except httpx2.ConnectError:
                pass
            assert calls == []
            bootstraps = [call.kwargs.get("bootstrap_address") for call in mock_https.call_args_list]
            assert "8.8.8.8" in bootstraps and "9.9.9.9" in bootstraps

        DoHAsyncTransport._dns_cache.clear()
        Config.set("DOH_FAIL_OPEN", True)
        with patch("src.client.nhentai.dns.asyncquery.https", new_callable=AsyncMock, side_effect=RuntimeError("down")):
            resp = await transport.handle_async_request(httpx2.Request("GET", "https://failopen.example/"))
            assert resp.status_code == 200
            assert calls[-1][0] == "failopen.example"

        Config.set("DOH_FAIL_OPEN", False)
        DoHAsyncTransport._dns_cache.clear()
        calls.clear()
        failover_transport = DoHAsyncTransport(FakeInnerTransport(fail_hosts={"198.51.100.1"}))
        with patch.object(
            failover_transport,
            "_query_provider",
            new_callable=AsyncMock,
            return_value=(["198.51.100.1", "198.51.100.2"], 60.0),
        ):
            resp = await failover_transport.handle_async_request(httpx2.Request("GET", "https://multi.example/"))
            assert resp.status_code == 200
            assert calls == [
                ("198.51.100.1", "multi.example", "multi.example"),
                ("198.51.100.2", "multi.example", "multi.example"),
            ]
            assert DoHAsyncTransport._dns_cache["multi.example"][0] == ["198.51.100.2", "198.51.100.1"]

        lock_a = DoHAsyncTransport._acquire_host_lock("lock.example")
        lock_b = DoHAsyncTransport._acquire_host_lock("lock.example")
        assert lock_a is lock_b
        DoHAsyncTransport._release_host_lock("lock.example", lock_a)
        lock_c = DoHAsyncTransport._acquire_host_lock("lock.example")
        assert lock_c is lock_a
        DoHAsyncTransport._release_host_lock("lock.example", lock_b)
        DoHAsyncTransport._release_host_lock("lock.example", lock_c)
    finally:
        Config.set("DOH_FAIL_OPEN", old_fail_open)
        DoHAsyncTransport._dns_cache.clear()


async def test_dlbug06_cache_suffix_lowercase() -> None:
    cached_client = NhentaiClientWithCache()
    media_id = "990007"
    cache_dir = Path(Config.cache_path) / "galleries" / media_id

    async def fake_stream(page_path: str):
        yield b"upper-ext-bytes"

    try:
        with patch.object(NhentaiClient, "get_page_image_stream", side_effect=fake_stream):
            chunks = [chunk async for chunk in cached_client.get_page_image_cache(1, media_id, "galleries/x/1.JPG")]
        assert b"".join(chunks) == b"upper-ext-bytes"
        actual_names = {p.name for p in cache_dir.iterdir()}
        assert "1.jpg" in actual_names, f"expected lowercase 1.jpg in {actual_names}"
    finally:
        shutil.rmtree(cache_dir, ignore_errors=True)
        await cached_client._kv.remove(f"image_{media_id}_page_1", type="image")


async def test_retry_transport_with_stamina() -> None:
    class ScriptedTransport(httpx2.AsyncBaseTransport):
        def __init__(self, outcomes: list[httpx2.Response | Exception]) -> None:
            self.outcomes = list(outcomes)
            self.calls = 0

        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            self.calls += 1
            item = self.outcomes.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    # retries transient 503 and ConnectError until 200
    inner_ok = ScriptedTransport(
        [
            httpx2.Response(503, text="busy"),
            httpx2.ConnectError("reset"),
            httpx2.Response(200, text="recovered"),
        ]
    )
    retry_ok = RetryAsyncTransport(inner_ok, attempts=3, wait_initial=0.0, wait_max=0.0, wait_jitter=0.0)
    resp = await retry_ok.handle_async_request(httpx2.Request("GET", "https://retry.example/"))
    assert resp.status_code == 200
    assert inner_ok.calls == 3

    # exhausted retries return the final retryable response
    inner_exhaust = ScriptedTransport([httpx2.Response(503), httpx2.Response(503)])
    retry_exhaust = RetryAsyncTransport(inner_exhaust, attempts=2, wait_initial=0.0, wait_max=0.0, wait_jitter=0.0)
    resp_exhaust = await retry_exhaust.handle_async_request(httpx2.Request("GET", "https://retry.example/"))
    assert resp_exhaust.status_code == 503
    assert inner_exhaust.calls == 2

    # non-retryable status (404) and disallowed method (DELETE) are not retried
    inner_404 = ScriptedTransport([httpx2.Response(404)])
    retry_404 = RetryAsyncTransport(inner_404, attempts=3, wait_initial=0.0, wait_max=0.0, wait_jitter=0.0)
    assert (await retry_404.handle_async_request(httpx2.Request("GET", "https://retry.example/"))).status_code == 404
    assert inner_404.calls == 1

    inner_del = ScriptedTransport([httpx2.Response(503)])
    retry_del = RetryAsyncTransport(inner_del, attempts=3, wait_initial=0.0, wait_max=0.0, wait_jitter=0.0)
    assert (await retry_del.handle_async_request(httpx2.Request("DELETE", "https://retry.example/"))).status_code == 503
    assert inner_del.calls == 1
