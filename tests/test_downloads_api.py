# pyright: reportPrivateUsage=false
from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from src.client.nhentai import NhentaiClientWithCache
from src.downloader import DownloadPool, DownloadProgressWithLock
from src.enums import DownloadStatus

from .conftest import make_test_gallery

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


async def test_queue_list_active_and_history(client: TestClient) -> None:
    pool = DownloadPool()
    pool.clear_history()

    active_gid = 810001
    hist_gid = 810002
    active_ctx = DownloadProgressWithLock(
        gallery_id=active_gid,
        gallery_title="Active Book",
        total_images=4,
        downloaded_images=1,
        status=DownloadStatus.DOWNLOADING,
    )
    hist_ctx = DownloadProgressWithLock(
        gallery_id=hist_gid,
        gallery_title="Partial Book",
        total_images=2,
        downloaded_images=1,
        failed_images=1,
        status=DownloadStatus.MISSING,
        error="timeout on page 2",
    )
    pool._progress[active_gid] = active_ctx
    pool._progress[hist_gid] = hist_ctx
    await pool._remove_progress_and_task(hist_gid)

    try:
        resp = client.get("/api/v1/downloads")
        assert resp.status_code == 200
        body = resp.json()
        assert body["activeCount"] == 1
        assert body["historyCount"] == 1
        by_id = {item["seriesId"]: item for item in body["items"]}
        assert by_id[str(active_gid)]["active"] is True
        assert by_id[str(active_gid)]["status"] == "downloading"
        assert by_id[str(hist_gid)]["active"] is False
        assert by_id[str(hist_gid)]["status"] == "partial"
        assert by_id[str(hist_gid)]["error"] == "timeout on page 2"

        only_active = client.get("/api/v1/downloads", params={"include_history": "false"})
        assert only_active.status_code == 200
        assert [i["seriesId"] for i in only_active.json()["items"]] == [str(active_gid)]

        filtered = client.get("/api/v1/downloads", params={"status": "partial"})
        assert filtered.status_code == 200
        assert [i["seriesId"] for i in filtered.json()["items"]] == [str(hist_gid)]

        assert client.get("/api/v1/downloads", params={"status": "bogus"}).status_code == 400
    finally:
        await pool._remove_progress_and_task(active_gid)
        pool.clear_history()


async def test_queue_cancel_and_retry(client: TestClient) -> None:
    pool = DownloadPool()
    gid = 810010
    gallery = make_test_gallery(gid)

    assert client.post("/api/v1/downloads/not-a-number/cancel").status_code == 400
    assert client.post("/api/v1/downloads/not-a-number/retry").status_code == 400

    with patch.object(DownloadPool, "cancel", new_callable=AsyncMock, return_value=True) as mock_cancel:
        resp = client.post(f"/api/v1/downloads/{gid}/cancel")
        assert resp.status_code == 200
        assert resp.json() == {"seriesId": str(gid), "cancelled": True}
        mock_cancel.assert_awaited_once_with(gid, wait=True, delete_artifacts=False)

    pool._reserved.add(gid)
    try:
        assert client.post(f"/api/v1/downloads/{gid}/retry").status_code == 409
    finally:
        pool._reserved.discard(gid)

    with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=None):
        assert client.post(f"/api/v1/downloads/{gid}/retry").status_code == 404

    with (
        patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery),
        patch.object(DownloadPool, "add", new_callable=AsyncMock, return_value="started") as mock_add,
    ):
        resp = client.post(f"/api/v1/downloads/{gid}/retry")
        assert resp.status_code == 200
        assert resp.json() == {"status": "started", "message": "download started"}
        mock_add.assert_awaited_once()

    with (
        patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery),
        patch.object(DownloadPool, "add", new_callable=AsyncMock, return_value="no_pages"),
    ):
        assert client.post(f"/api/v1/downloads/{gid}/retry").status_code == 422
