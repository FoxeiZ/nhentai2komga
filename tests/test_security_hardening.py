from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.client.nhentai import NhentaiClient, NhentaiClientWithCache, RetryAsyncTransport
from src.config import Config, ConfigSingleton
from src.downloader import DownloadPool
from src.enums import Permission
from src.routes.series import render_html_page
from src.utils.auth import AuthUser, create_api_key, create_user, delete_user

from .conftest import make_test_gallery

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from fastapi.testclient import TestClient


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/libraries"),
        ("GET", "/api/v1/libraries/lang-english"),
        ("GET", "/api/v1/authors"),
        ("GET", "/api/v1/genres"),
        ("GET", "/api/v1/publishers"),
        ("GET", "/api/v1/tags"),
        ("GET", "/api/v1/collections"),
        ("GET", "/api/v1/collections/col-1"),
        ("GET", "/api/v1/books"),
        ("GET", "/api/v1/books/1"),
        ("GET", "/api/v1/books/1/pages"),
        ("GET", "/api/v1/books/1/pages/1"),
        ("GET", "/api/v1/series/1/html"),
        ("GET", "/api/v1/series/1/thumbnail"),
        ("GET", "/api/v1/series/1/download-status"),
        ("GET", "/api/v1/series/1/suggestions"),
        ("POST", "/api/v1/series/1/download"),
        ("POST", "/api/v1/series/1/delete"),
        ("POST", "/api/v1/series/1/redownload"),
        ("POST", "/api/v1/series/1/refresh"),
        ("GET", "/api/v1/downloads"),
        ("POST", "/api/v1/downloads/1/cancel"),
        ("POST", "/api/v1/downloads/1/retry"),
        ("POST", "/api/v1/maintenance/prune-cache"),
        ("POST", "/api/v1/maintenance/refresh-metadata"),
        ("GET", "/api/v1/admin/health"),
        ("GET", "/api/v1/admin/users"),
        ("GET", "/api/v2/users/me"),
    ],
)
def test_api_routes_fail_closed_when_auth_enabled(client: TestClient, method: str, path: str) -> None:
    old_enabled = Config.auth_enabled
    old_key = Config.api_key
    Config.set("AUTH_ENABLED", True)
    Config.set("API_KEY", None)
    try:
        resp = client.request(method, path)
        assert resp.status_code == 401, f"expected 401 for {method} {path}, got {resp.status_code}"
    finally:
        Config.set("AUTH_ENABLED", old_enabled)
        Config.set("API_KEY", old_key)


def test_public_health_and_root_do_not_call_upstream(client: TestClient) -> None:
    old_enabled = Config.auth_enabled
    old_key = Config.api_key
    Config.set("AUTH_ENABLED", True)
    Config.set("API_KEY", None)
    try:
        with (
            patch.object(NhentaiClientWithCache, "ping", new_callable=AsyncMock) as mock_ping,
            patch.object(NhentaiClientWithCache, "get_cdn_config", new_callable=AsyncMock) as mock_cdn,
        ):
            assert client.get("/health").status_code == 200
            assert client.get("/").status_code == 200
            assert client.get("/generate-api-key").status_code == 404
            mock_ping.assert_not_awaited()
            mock_cdn.assert_not_awaited()
    finally:
        Config.set("AUTH_ENABLED", old_enabled)
        Config.set("API_KEY", old_key)


def test_permission_enum_mapping() -> None:
    regular = AuthUser(id="u1", email="u1@localhost", roles=("USER",))
    assert regular.has_permission(Permission.READ)
    assert regular.has_permission(Permission.DOWNLOAD)
    assert not regular.has_permission(Permission.DELETE)
    assert not regular.has_permission(Permission.ADMIN)
    assert not regular.is_admin

    admin = AuthUser(id="a1", email="a1@localhost", roles=("USER", "ADMIN"))
    for perm in Permission:
        assert admin.has_permission(perm)
    assert admin.is_admin

    viewer = AuthUser(id="v1", email="v1@localhost", roles=("READ",))
    assert viewer.has_permission(Permission.READ)
    assert not viewer.has_permission(Permission.DOWNLOAD)
    assert not viewer.has_permission(Permission.DELETE)
    assert not viewer.has_permission(Permission.ADMIN)


async def test_role_permission_boundaries_http(client: TestClient) -> None:
    old_enabled = Config.auth_enabled
    old_key = Config.api_key
    Config.set("AUTH_ENABLED", True)
    Config.set("API_KEY", None)

    user_name = "sec-user"
    admin_name = "sec-admin"
    gallery = make_test_gallery(999991, title="Security Boundary Test")
    try:
        await create_user(user_name, "user-pass-123", roles=("USER",))
        await create_user(admin_name, "admin-pass-123", roles=("USER", "ADMIN"))
        user_key = await create_api_key(user_name, "userscript-test")
        admin_key = await create_api_key(admin_name, "admin-test")
        user_hdr = {"X-API-Key": user_key["key"]}
        admin_hdr = {"X-API-Key": admin_key["key"]}

        # regular USER can read and mask library root path
        libs_resp = client.get("/api/v1/libraries", headers=user_hdr)
        assert libs_resp.status_code == 200
        for lib in libs_resp.json():
            assert lib["root"] == "/library"
            assert lib["root"] != Config.gallery_path

        # regular USER can view queue, cancel, trigger download, and refresh
        assert client.get("/api/v1/downloads", headers=user_hdr).status_code == 200
        assert client.post("/api/v1/downloads/999991/cancel", headers=user_hdr).status_code == 200

        with (
            patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery),
            patch.object(DownloadPool, "add", new_callable=AsyncMock, return_value="started"),
        ):
            assert client.post("/api/v1/series/999991/download", headers=user_hdr).status_code == 200
            assert client.post("/api/v1/series/999991/refresh", headers=user_hdr).status_code == 200

        # regular USER is denied DELETE and ADMIN actions
        assert client.post("/api/v1/series/999991/delete", headers=user_hdr).status_code == 403
        assert client.post("/api/v1/series/999991/redownload", headers=user_hdr).status_code == 403
        assert client.post("/api/v1/maintenance/prune-cache", headers=user_hdr).status_code == 403
        assert client.post("/api/v1/maintenance/refresh-metadata", headers=user_hdr).status_code == 403
        assert client.get("/api/v1/admin/health", headers=user_hdr).status_code == 403
        assert client.get("/api/v1/admin/users", headers=user_hdr).status_code == 403

        # ADMIN is allowed DELETE, maintenance, and upstream health
        with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=None):
            assert client.post("/api/v1/series/999991/delete", headers=admin_hdr).status_code == 200
        assert client.post("/api/v1/maintenance/prune-cache", headers=admin_hdr).status_code == 200
        with (
            patch.object(NhentaiClientWithCache, "ping", new_callable=AsyncMock, return_value=True),
            patch.object(
                NhentaiClientWithCache,
                "get_cdn_config",
                new_callable=AsyncMock,
                return_value={"image_servers": [], "thumb_servers": []},
            ),
        ):
            assert client.get("/api/v1/admin/health", headers=admin_hdr).status_code == 200
    finally:
        await delete_user(user_name)
        await delete_user(admin_name)
        Config.set("AUTH_ENABLED", old_enabled)
        Config.set("API_KEY", old_key)


async def test_read_only_permission_token_blocks_downloads(client: TestClient) -> None:
    old_enabled = Config.auth_enabled
    old_key = Config.api_key
    Config.set("AUTH_ENABLED", True)
    Config.set("API_KEY", None)

    viewer_name = "sec-viewer"
    try:
        await create_user(viewer_name, "viewer-pass-123", roles=("READ",))
        viewer_key = await create_api_key(viewer_name, "viewer-test")
        viewer_hdr = {"X-API-Key": viewer_key["key"]}

        assert client.get("/api/v1/libraries", headers=viewer_hdr).status_code == 200
        assert client.post("/api/v1/downloads/999991/cancel", headers=viewer_hdr).status_code == 403
        assert client.post("/api/v1/series/999991/download", headers=viewer_hdr).status_code == 403
    finally:
        await delete_user(viewer_name)
        Config.set("AUTH_ENABLED", old_enabled)
        Config.set("API_KEY", old_key)


def test_html_page_routes_cancel_to_downloads_endpoint() -> None:
    html = render_html_page(make_test_gallery(999992), "999992")  # type: ignore[arg-type]
    assert 'btnDelete.dataset.action = "cancel";' in html
    assert "/api/v1/downloads/${seriesId}/cancel" in html


async def test_read_permission_required_on_content_routers(client: TestClient) -> None:
    old_enabled = Config.auth_enabled
    old_key = Config.api_key
    Config.set("AUTH_ENABLED", True)
    Config.set("API_KEY", None)

    dl_only = "sec-dl-only"
    try:
        await create_user(dl_only, "dlonly-pass-123", roles=("DOWNLOAD",))
        dl_key = await create_api_key(dl_only, "dl-only-key")
        dl_hdr = {"X-API-Key": dl_key["key"]}

        assert client.get("/api/v2/users/me", headers=dl_hdr).status_code == 200
        assert client.get("/api/v1/libraries", headers=dl_hdr).status_code == 403
        assert client.get("/api/v1/downloads", headers=dl_hdr).status_code == 403
        assert client.get("/api/v1/tags", headers=dl_hdr).status_code == 403
        assert client.get("/api/v1/books/1", headers=dl_hdr).status_code == 403
        assert client.get("/api/v1/series/1/download-status", headers=dl_hdr).status_code == 403
    finally:
        await delete_user(dl_only)
        Config.set("AUTH_ENABLED", old_enabled)
        Config.set("API_KEY", old_key)


async def test_redownload_requires_both_delete_and_download(client: TestClient) -> None:
    old_enabled = Config.auth_enabled
    old_key = Config.api_key
    Config.set("AUTH_ENABLED", True)
    Config.set("API_KEY", None)

    del_only = "sec-del-only"
    try:
        await create_user(del_only, "delonly-pass-123", roles=("READ", "DELETE"))
        del_key = await create_api_key(del_only, "del-only-key")
        del_hdr = {"X-API-Key": del_key["key"]}

        assert client.post("/api/v1/series/999991/redownload", headers=del_hdr).status_code == 403
    finally:
        await delete_user(del_only)
        Config.set("AUTH_ENABLED", old_enabled)
        Config.set("API_KEY", old_key)


async def test_create_user_normalizes_roles_and_handles_integrity_error() -> None:
    with pytest.raises(ValueError, match="invalid role"):
        await create_user("bad-role-user", "pass-1234", roles=("BOGUS",))

    async def _raise_integrity(self: AsyncSession, objects: object = None) -> None:
        raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed"))

    with patch.object(AsyncSession, "flush", _raise_integrity), pytest.raises(ValueError, match="already exists"):
        await create_user("race-dup-user", "pass-1234", roles=("USER",))


def test_nhentai_auth_headers_do_not_use_local_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NHENTAI_API_KEY", raising=False)
    monkeypatch.delenv("NHENTAI_USER_TOKEN", raising=False)
    old_key = Config.api_key
    Config.set("API_KEY", "local-server-secret")
    try:
        client = NhentaiClient()
        assert client._get_auth_headers() == {}
    finally:
        Config.set("API_KEY", old_key)


async def test_retry_transport_sleeps_once_for_retry_after() -> None:
    attempts = 0

    async def _handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx2.Response(429, headers={"Retry-After": "1.5"}, request=request)
        return httpx2.Response(200, text="ok", request=request)

    transport = RetryAsyncTransport(
        httpx2.MockTransport(_handler),
        attempts=3,
        wait_initial=5.0,
        wait_max=10.0,
        wait_jitter=0.0,
    )
    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    with patch("src.client.nhentai.asyncio.sleep", side_effect=_fake_sleep):
        resp = await transport.handle_async_request(httpx2.Request("GET", "https://example.test/data"))
    assert resp.status_code == 200
    assert attempts == 2
    assert sleeps == [1.5]


async def test_thumbnail_cache_atomic_write_and_cleanup() -> None:
    client = NhentaiClientWithCache()
    media_id = "thumb-atomic-test"
    cover_path = "galleries/thumb-atomic-test/cover.jpg"
    target = Path(Config.cache_path) / "galleries" / media_id / "cover.jpg"
    tmp_target = target.with_name("cover.jpg.tmp")

    async def _failing_stream(self: NhentaiClient, path: str) -> AsyncGenerator[bytes, None]:
        yield b"partial"
        raise RuntimeError("stream interrupted")

    with (
        patch.object(NhentaiClient, "get_thumbnail_image_stream", _failing_stream),
        pytest.raises(RuntimeError, match="stream interrupted"),
    ):
        async for _ in client.get_thumbnail_image_cache(media_id, cover_path):
            pass
    assert not target.exists()
    assert not tmp_target.exists()


async def test_get_cdn_config_rechecks_time_inside_lock() -> None:
    client = NhentaiClient()
    old_cfg = client._cdn_config
    old_updated = client._cdn_config_updated_at
    client._cdn_config = None
    client._cdn_config_updated_at = 0.0
    fetched = {"image_servers": ["https://i1.test"], "thumb_servers": ["https://t1.test"]}

    async def _fake_get(*args: object, **kwargs: object) -> httpx2.Response:
        await asyncio.sleep(0.05)
        return httpx2.Response(200, json=fetched, request=httpx2.Request("GET", "https://nhentai.net/api/v2/cdn"))

    try:
        with patch.object(client._client, "get", side_effect=_fake_get) as mock_get:
            r1, r2 = await asyncio.gather(
                client.get_cdn_config(fallback=False),
                client.get_cdn_config(fallback=False),
            )
            assert r1 == fetched
            assert r2 == fetched
            assert mock_get.await_count == 1
    finally:
        client._cdn_config = old_cfg
        client._cdn_config_updated_at = old_updated


@pytest.mark.parametrize(
    ("addr", "expected_host", "expected_port"),
    [
        ("0.0.0.0:25601", "0.0.0.0", 25601),  # noqa: S104
        ("localhost", "localhost", 5000),
        ("[::1]:8080", "::1", 8080),
        ("[::1]", "::1", 5000),
        ("::1", "::1", 5000),
    ],
)
def test_config_parse_addr_supports_ipv6(addr: str, expected_host: str, expected_port: int) -> None:
    assert ConfigSingleton._parse_addr(addr) == (expected_host, expected_port)
