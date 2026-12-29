from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from src.client.nhentai import NhentaiClientWithCache
from src.config import Config
from src.downloader import DownloadPool
from src.enums import Permission
from src.routes.series import render_html_page
from src.utils.auth import AuthUser, create_api_key, create_user, delete_user

from .conftest import make_test_gallery

if TYPE_CHECKING:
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
