# pyright: reportPrivateUsage=false
from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from src.client.nhentai import NhentaiClientWithCache
from src.config import Config
from src.downloader import DownloadPool, DownloadProgressWithLock
from src.enums import DownloadStatus
from src.manga import GalleryScanner
from src.routes.series import render_html_page
from src.utils.auth import create_api_key, create_user, delete_user

from .conftest import make_test_gallery, write_off_test_cbz

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


def test_series_status_requires_auth_when_enabled(client: TestClient) -> None:
    old_enabled = Config.auth_enabled
    old_key = Config.api_key
    Config.set("AUTH_ENABLED", True)
    Config.set("API_KEY", None)
    try:
        resp = client.post("/api/v1/series/status", json={"items": []})
        assert resp.status_code == 401
    finally:
        Config.set("AUTH_ENABLED", old_enabled)
        Config.set("API_KEY", old_key)


async def test_series_status_batch_local_only_and_permissions(client: TestClient) -> None:
    old_enabled = Config.auth_enabled
    old_key = Config.api_key
    gid_cbz = 950101
    gid_active = 950102
    gid_missing = 950103
    gdir = Path(Config.gallery_path) / "english" / f"batch_status_{gid_cbz}"
    pool = DownloadPool()

    try:
        Config.set("AUTH_ENABLED", True)
        Config.set("API_KEY", None)
        write_off_test_cbz(gdir / f"{gid_cbz}.cbz", gid_cbz, title="Batch Status CBZ")
        GalleryScanner.clear_gallery_dirs()

        pool._progress[gid_active] = DownloadProgressWithLock(
            gallery_id=gid_active,
            gallery_title="Active Download",
            total_images=10,
            downloaded_images=4,
            failed_images=1,
            status=DownloadStatus.DOWNLOADING,
        )

        await create_user("us-viewer", "viewer-pw-1", roles=("READ",))
        await create_user("us-admin", "admin-pw-1", roles=("USER", "ADMIN"))
        viewer_key = await create_api_key("us-viewer", "viewer-us")
        admin_key = await create_api_key("us-admin", "admin-us")

        with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock) as mock_get:
            resp = client.post(
                "/api/v1/series/status",
                json={
                    "items": [
                        {"id": gid_cbz, "title": "Batch Status CBZ", "language": "english"},
                        {"id": gid_active, "title": "Active Download", "language": "english"},
                        {"id": gid_missing, "title": "Missing Book", "language": "unsupported_lang"},
                    ]
                },
                headers={"X-API-Key": viewer_key["key"]},
            )
            mock_get.assert_not_awaited()

        assert resp.status_code == 200
        body = resp.json()
        assert body["permissions"] == ["READ"]

        cbz_entry = body["statuses"][str(gid_cbz)]
        assert cbz_entry["fileStatus"] == "converted"
        assert cbz_entry["downloadStatus"] is None
        assert cbz_entry["progress"] == 100.0

        active_entry = body["statuses"][str(gid_active)]
        assert active_entry["downloadStatus"] == "downloading"
        assert active_entry["downloaded"] == 4
        assert active_entry["failed"] == 1
        assert active_entry["total"] == 10

        missing_entry = body["statuses"][str(gid_missing)]
        assert missing_entry["fileStatus"] == "not_found"
        assert missing_entry["downloadStatus"] is None

        admin_resp = client.post(
            "/api/v1/series/status",
            json={"items": []},
            headers={"X-API-Key": admin_key["key"]},
        )
        assert admin_resp.status_code == 200
        assert set(admin_resp.json()["permissions"]) >= {"READ", "DOWNLOAD", "DELETE", "ADMIN"}
    finally:
        await pool._remove_progress_and_task(gid_active)
        pool.clear_history()
        await delete_user("us-viewer")
        await delete_user("us-admin")
        shutil.rmtree(gdir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()
        Config.set("AUTH_ENABLED", old_enabled)
        Config.set("API_KEY", old_key)


def test_series_status_validation(client: TestClient) -> None:
    too_many = [{"id": i, "title": f"Book {i}", "language": "english"} for i in range(1, 102)]
    assert client.post("/api/v1/series/status", json={"items": too_many}).status_code == 400
    assert (
        client.post(
            "/api/v1/series/status",
            json={"items": [{"id": 0, "title": "Bad", "language": "english"}]},
        ).status_code
        == 400
    )


def test_render_html_page_polls_only_while_active_and_visible() -> None:
    html = render_html_page(make_test_gallery(950200), "950200")  # type: ignore[arg-type]
    assert "setInterval(updateStatus, 2000);" not in html or "function startPolling()" in html
    assert "if (document.hidden || pollTimer !== null) return;" in html
    assert "if (isActiveStatus(data.status) && !document.hidden)" in html
    assert 'document.addEventListener("visibilitychange"' in html
    assert 'window.addEventListener("pagehide", stopPolling)' in html
    assert "stopPolling();" in html


def test_render_html_page_mobile_layout_prevents_cover_stretch_and_overflow() -> None:
    html = render_html_page(make_test_gallery(950201), "950201")  # type: ignore[arg-type]
    assert "align-items: flex-start;" in html
    assert "flex-shrink: 0;" in html
    assert "object-fit: cover;" in html
    assert "min-width: 0;" in html
    assert "overflow-wrap: anywhere;" in html
    assert "@media (max-width: 520px)" in html
    assert "flex-direction: column;" in html
    assert "max-width: 240px;" in html
