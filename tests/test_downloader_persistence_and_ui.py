# pyright: reportPrivateUsage=false
from __future__ import annotations

import asyncio
import shutil
import time
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import httpx2
from sqlmodel import delete

from src.client.nhentai import (
    NhentaiClient,
    NhentaiClientWithCache,
    RetryAsyncTransport,
    capture_transfer_telemetry,
)
from src.config import Config
from src.db import DatabaseManager
from src.downloader import DownloadPool, DownloadProgressWithLock
from src.enums import DownloadStatus, FileStatus
from src.models.download_job import DownloadJob

from .conftest import make_test_gallery

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


async def _clear_download_jobs_table() -> None:
    db = DatabaseManager()
    await db.ensure_initialized()
    async with db.session_scope() as session:
        await session.exec(delete(DownloadJob))  # type: ignore[arg-type]


async def _reset_pool() -> DownloadPool:
    pool = DownloadPool()
    await pool.shutdown(wait=True)
    pool._shutting_down = False
    pool._shutdown_persisted_ids.clear()
    pool.clear_history()
    await _clear_download_jobs_table()
    return pool


async def test_persist_shutdown_and_restore_as_paused_manual_resume() -> None:
    pool = await _reset_pool()
    gid = 980001
    gallery = make_test_gallery(gid, title="Persist Restart Gallery")
    started = asyncio.Event()
    resumed_download = asyncio.Event()

    async def slow_download(progress_ctx: DownloadProgressWithLock, info: dict[str, object]) -> None:
        del info
        async with progress_ctx.context_lock() as progress:
            progress.status = DownloadStatus.DOWNLOADING
            progress.started_at = time.time()
        started.set()
        await asyncio.sleep(10)

    async def quick_download(progress_ctx: DownloadProgressWithLock, info: dict[str, object]) -> None:
        del info
        async with progress_ctx.context_lock() as progress:
            progress.downloaded_images = progress.total_images
            progress.bytes_downloaded = 2048
            progress.status = DownloadStatus.COMPLETED
            progress.finished_at = time.time()
        resumed_download.set()

    try:
        with (
            patch(
                "src.downloader.check_file_status_gallery",
                new_callable=AsyncMock,
                return_value=FileStatus.NOT_FOUND,
            ),
            patch.object(pool, "_download", side_effect=slow_download),
        ):
            assert await pool.add(gallery) == "started"  # type: ignore[arg-type]
            await asyncio.wait_for(started.wait(), timeout=5.0)

            await pool.shutdown(wait=True)
            items_after_shutdown, active_after, _ = await pool.list_progress(include_history=True)
            assert active_after == 0
            hist_entry = next(i for i in items_after_shutdown if i["seriesId"] == str(gid))
            assert hist_entry["status"] == "cancelled"

        pool.clear_history()
        restored_active, restored_history = await pool.restore_from_db()
        assert restored_active == 1
        assert restored_history == 0

        items, active_count, _ = await pool.list_progress(include_history=True)
        assert active_count == 1
        restored = next(i for i in items if i["seriesId"] == str(gid))
        assert restored["status"] == "paused"
        assert restored["active"] is True
        assert gid not in pool._tasks

        with (
            patch.object(pool, "_download", side_effect=quick_download),
            patch.object(pool, "save_cbz", new_callable=AsyncMock),
        ):
            assert await pool.resume(gid) is True
            await asyncio.wait_for(resumed_download.wait(), timeout=5.0)
            task = pool._tasks.get(gid)
            if task is not None:
                await asyncio.wait_for(task, timeout=5.0)

        done_item = await pool.get_latest_status(gid)
        assert done_item is not None
        assert done_item["status"] == "completed"
        assert done_item["active"] is False
    finally:
        await _reset_pool()


async def test_restore_invalid_payload_marks_failed_and_clear_history_keeps_active() -> None:
    pool = await _reset_pool()
    bad_gid = 980002
    good_gid = 980003
    hist_gid = 980004
    gallery = make_test_gallery(good_gid, title="Good Paused")

    try:
        await pool._persist_job_snapshot(
            {
                "seriesId": str(bad_gid),
                "title": "Corrupt Job",
                "status": "downloading",
                "totalImages": 3,
                "downloadedImages": 0,
                "failedImages": 0,
                "progressPercentage": 0.0,
                "active": True,
                "error": None,
                "updatedAt": time.time(),
            }
        )
        await pool._persist_job_snapshot(
            {
                "seriesId": str(good_gid),
                "title": "Good Paused",
                "status": "paused",
                "totalImages": 2,
                "downloadedImages": 0,
                "failedImages": 0,
                "progressPercentage": 0.0,
                "active": True,
                "error": None,
                "updatedAt": time.time(),
            },
            payload=gallery,  # type: ignore[arg-type]
        )
        await pool._persist_job_snapshot(
            {
                "seriesId": str(hist_gid),
                "title": "Old Done",
                "status": "completed",
                "totalImages": 1,
                "downloadedImages": 1,
                "failedImages": 0,
                "progressPercentage": 100.0,
                "active": False,
                "error": None,
                "updatedAt": time.time(),
            }
        )

        restored_active, restored_history = await pool.restore_from_db()
        assert restored_active == 1
        assert restored_history == 2

        bad_status = await pool.get_latest_status(bad_gid)
        assert bad_status is not None
        assert bad_status["status"] == "failed"
        assert bad_status["active"] is False

        cleared = await pool.clear_history_async()
        assert cleared == 2

        assert await pool.cancel(good_gid, wait=True) is True
        cancelled = await pool.get_latest_status(good_gid)
        assert cancelled is not None
        assert cancelled["status"] == "cancelled"
        assert cancelled["active"] is False
        assert good_gid not in pool._progress
    finally:
        await _reset_pool()


async def test_queue_backpressure_and_429_mapping(client: TestClient) -> None:
    pool = await _reset_pool()
    gid_active = 980010
    gid_extra = 980011
    gallery_extra = make_test_gallery(gid_extra, title="Overflow Gallery")
    old_limit = Config.get("DOWNLOAD_MAX_QUEUE_SIZE")
    Config.set("DOWNLOAD_MAX_QUEUE_SIZE", 1)

    try:
        pool._progress[gid_active] = DownloadProgressWithLock(
            gallery_id=gid_active,
            gallery_title="Occupant",
            total_images=1,
            status=DownloadStatus.DOWNLOADING,
        )

        assert await pool.add(gallery_extra) == "queue_full"  # type: ignore[arg-type]

        with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery_extra):
            resp_retry = client.post(f"/api/v1/downloads/{gid_extra}/retry")
            assert resp_retry.status_code == 429
            resp_start = client.post(f"/api/v1/series/{gid_extra}/download")
            assert resp_start.status_code == 429

        Config.set("DOWNLOAD_MAX_QUEUE_SIZE", 0)
        with (
            patch(
                "src.downloader.check_file_status_gallery",
                new_callable=AsyncMock,
                return_value=FileStatus.NOT_FOUND,
            ),
            patch.object(pool, "_download", new_callable=AsyncMock),
            patch.object(pool, "save_cbz", new_callable=AsyncMock),
        ):
            assert await pool.add(gallery_extra) == "started"  # type: ignore[arg-type]
            task = pool._tasks.get(gid_extra)
            if task is not None:
                await asyncio.wait_for(task, timeout=5.0)
    finally:
        Config.set("DOWNLOAD_MAX_QUEUE_SIZE", old_limit)
        await _reset_pool()


async def test_retry_failed_endpoint(client: TestClient) -> None:
    pool = await _reset_pool()
    gid_fail_ok = 980020
    gid_fail_missing = 980021
    gid_completed = 980022
    gallery_ok = make_test_gallery(gid_fail_ok, title="Retry Me")

    pool._history[gid_fail_ok] = {
        "seriesId": str(gid_fail_ok),
        "title": "Retry Me",
        "status": "failed",
        "totalImages": 1,
        "downloadedImages": 0,
        "failedImages": 1,
        "progressPercentage": 0.0,
        "active": False,
        "error": "boom",
        "updatedAt": time.time(),
    }
    pool._history[gid_fail_missing] = {
        "seriesId": str(gid_fail_missing),
        "title": "Missing",
        "status": "failed",
        "totalImages": 1,
        "downloadedImages": 0,
        "failedImages": 1,
        "progressPercentage": 0.0,
        "active": False,
        "error": "404",
        "updatedAt": time.time(),
    }
    pool._history[gid_completed] = {
        "seriesId": str(gid_completed),
        "title": "Already Done",
        "status": "completed",
        "totalImages": 1,
        "downloadedImages": 1,
        "failedImages": 0,
        "progressPercentage": 100.0,
        "active": False,
        "error": None,
        "updatedAt": time.time(),
    }

    async def fake_get_gallery(gid: int, *, bypass_cache: bool = False):
        del bypass_cache
        return gallery_ok if gid == gid_fail_ok else None

    try:
        with (
            patch.object(NhentaiClientWithCache, "get_gallery", side_effect=fake_get_gallery),
            patch.object(DownloadPool, "add", new_callable=AsyncMock, return_value="started"),
        ):
            resp = client.post("/api/v1/downloads/retry-failed")
            assert resp.status_code == 200
            body = resp.json()
            assert body["retriedIds"] == [str(gid_fail_ok)]
            assert body["skippedIds"] == []
            assert body["errors"] == {str(gid_fail_missing): "series not found"}
    finally:
        await _reset_pool()


async def test_transfer_telemetry_retry_429_and_failover() -> None:
    calls = 0

    async def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx2.Response(429, headers={"Retry-After": "0"}, request=request)
        return httpx2.Response(200, content=b"ok", request=request)

    transport = RetryAsyncTransport(httpx2.MockTransport(handler), attempts=3, wait_initial=0.0, wait_jitter=0.0)
    req = httpx2.Request("GET", "https://i1.nhentai.net/galleries/1/1.jpg")
    with capture_transfer_telemetry() as telemetry:
        resp = await transport.handle_async_request(req)
        assert resp.status_code == 200
        assert telemetry.rate_limit_hits == 1
        assert telemetry.retry_count == 1
    await transport.aclose()

    jpeg_bytes = b"\xff\xd8\xff\xe0" + b"imgdata"

    def stream_handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "i1.nhentai.net":
            return httpx2.Response(503, request=request)
        return httpx2.Response(200, content=jpeg_bytes, request=request)

    client = NhentaiClient()
    fake_http = httpx2.AsyncClient(transport=httpx2.MockTransport(stream_handler))
    try:
        with (
            patch.object(client, "_client", fake_http),
            patch.object(
                client,
                "get_cdn_config",
                new_callable=AsyncMock,
                return_value={"image_servers": ["i1.nhentai.net", "i2.nhentai.net"]},
            ),
            capture_transfer_telemetry() as stream_telemetry,
        ):
            chunks = [c async for c in client.get_page_image_stream("galleries/1/1.jpg")]
            assert b"".join(chunks) == jpeg_bytes
            assert stream_telemetry.failover_count == 1
    finally:
        await fake_http.aclose()

    progress_ctx = DownloadProgressWithLock(
        gallery_id=980030,
        gallery_title="Telemetry Item",
        total_images=10,
        downloaded_images=4,
        status=DownloadStatus.DOWNLOADING,
        started_at=time.time() - 2.0,
        bytes_downloaded=4096,
        retry_count=2,
        failover_count=1,
        rate_limit_hits=1,
    )
    async with progress_ctx.context_lock() as progress:
        dto = progress.to_queue_item(active=True)
    assert dto["bytesDownloaded"] == 4096
    assert dto.get("speedBps", 0.0) > 0.0
    assert dto.get("etaSeconds") is not None
    assert dto["retryCount"] == 2
    assert dto["failoverCount"] == 1
    assert dto["rateLimitHits"] == 1


async def test_admin_page_and_auth_status_expose_download_queue(client: TestClient) -> None:
    status_resp = client.get("/api/v1/admin/auth-status")
    assert status_resp.status_code == 200
    assert status_resp.json()["canDownload"] is True

    html_resp = client.get("/admin")
    assert html_resp.status_code == 200
    html = html_resp.text
    for marker in (
        'id="downloads-section"',
        'id="dl-pause-all-btn"',
        'id="dl-resume-all-btn"',
        'id="dl-retry-failed-btn"',
        'id="dl-cancel-all-btn"',
        'id="dl-clear-history-btn"',
        'id="downloads-table"',
    ):
        assert marker in html


async def test_resume_resets_bytes_and_rejects_while_globally_paused(client: TestClient) -> None:
    pool = await _reset_pool()
    gid = 980040
    gallery = make_test_gallery(gid, title="Bytes Reset Gallery")
    gallery_dir = None

    try:
        from src.manga import make_gallery_path  # noqa: PLC0415

        gallery_dir = await make_gallery_path(
            gallery_title={
                "main_title": "Bytes Reset Gallery",
                "chapter_number": 1,
                "chapter_title": "",
                "english_title": None,
            },
            gallery_language="english",
        )
        img_dir = gallery_dir / str(gid)
        img_dir.mkdir(parents=True, exist_ok=True)
        (img_dir / "1.webp").write_bytes(b"a" * 512)

        await pool._persist_job_snapshot(
            {
                "seriesId": str(gid),
                "title": "Bytes Reset Gallery",
                "status": "paused",
                "totalImages": 1,
                "downloadedImages": 1,
                "failedImages": 0,
                "progressPercentage": 100.0,
                "active": True,
                "error": None,
                "updatedAt": time.time(),
                "bytesDownloaded": 512,
            },
            payload=gallery,  # type: ignore[arg-type]
        )
        ra, _ = await pool.restore_from_db()
        assert ra == 1

        await pool.pause_all()
        assert await pool.resume(gid) is False
        assert client.post(f"/api/v1/downloads/{gid}/resume").status_code == 409
        await pool.resume_all()

        task = pool._tasks.get(gid)
        if task is not None:
            await asyncio.wait_for(task, timeout=5.0)
        done = await pool.get_latest_status(gid)
        assert done is not None
        assert done["status"] == "completed"
        assert done["bytesDownloaded"] == 512
    finally:
        await pool.resume_all()
        await _reset_pool()
        if gallery_dir is not None:
            shutil.rmtree(gallery_dir, ignore_errors=True)


async def test_restore_reconciles_interrupted_on_disk_and_cleans_cbz_tmp() -> None:
    pool = await _reset_pool()
    gid = 980041
    gallery = make_test_gallery(gid, title="Interrupted Gallery")
    gallery_dir = None

    try:
        from src.manga import make_gallery_path  # noqa: PLC0415

        gallery_dir = await make_gallery_path(
            gallery_title={
                "main_title": "Interrupted Gallery",
                "chapter_number": 1,
                "chapter_title": "",
                "english_title": None,
            },
            gallery_language="english",
        )
        img_dir = gallery_dir / str(gid)
        img_dir.mkdir(parents=True, exist_ok=True)
        (img_dir / "1.webp").write_bytes(b"x" * 256)
        cbz_tmp = gallery_dir / f"{gid}.cbz.tmp"
        cbz_tmp.write_bytes(b"partial-zip")

        await pool._persist_job_snapshot(
            {
                "seriesId": str(gid),
                "title": "Interrupted Gallery",
                "status": "downloading",
                "totalImages": 2,
                "downloadedImages": 0,
                "failedImages": 0,
                "progressPercentage": 0.0,
                "active": True,
                "error": None,
                "updatedAt": time.time(),
                "bytesDownloaded": 0,
            },
            payload=gallery,  # type: ignore[arg-type]
        )

        ra, _ = await pool.restore_from_db()
        assert ra == 1
        assert not cbz_tmp.exists()
        st = await pool.get_latest_status(gid)
        assert st is not None
        assert st["status"] == "paused"
        assert st["downloadedImages"] == 1
        assert st["bytesDownloaded"] == 256

        existing_cbz = gallery_dir / f"{gid}.cbz"
        existing_cbz.write_bytes(b"done")
        cbz_tmp.write_bytes(b"stray")
        pool._sync_save_cbz(gallery, gallery_dir)  # type: ignore[arg-type]
        assert not cbz_tmp.exists()
    finally:
        await _reset_pool()
        if gallery_dir is not None:
            shutil.rmtree(gallery_dir, ignore_errors=True)


async def test_debounced_progress_checkpoint_preserves_payload() -> None:
    pool = await _reset_pool()
    gid = 980042
    gallery = make_test_gallery(gid, title="Checkpoint Gallery")
    db = DatabaseManager()

    try:
        await pool._persist_job_snapshot(
            {
                "seriesId": str(gid),
                "title": "Checkpoint Gallery",
                "status": "downloading",
                "totalImages": 5,
                "downloadedImages": 0,
                "failedImages": 0,
                "progressPercentage": 0.0,
                "active": True,
                "error": None,
                "updatedAt": time.time(),
                "bytesDownloaded": 0,
            },
            payload=gallery,  # type: ignore[arg-type]
        )
        base_item = {
            "seriesId": str(gid),
            "title": "Checkpoint Gallery",
            "status": "downloading",
            "totalImages": 5,
            "downloadedImages": 1,
            "failedImages": 0,
            "progressPercentage": 20.0,
            "active": True,
            "error": None,
            "updatedAt": time.time(),
            "bytesDownloaded": 100,
        }
        await pool._persist_progress_checkpoint(base_item)  # type: ignore[arg-type]
        debounced_item = {**base_item, "downloadedImages": 2, "bytesDownloaded": 200}
        await pool._persist_progress_checkpoint(debounced_item)  # type: ignore[arg-type]

        async with db.session_scope(commit=False) as session:
            row = await session.get(DownloadJob, gid)
            assert row is not None
            assert row.downloaded_images == 1
            assert row.bytes_downloaded == 100
            assert row.payload_json is not None

        await pool._persist_progress_checkpoint(debounced_item, force=True)  # type: ignore[arg-type]
        async with db.session_scope(commit=False) as session:
            row = await session.get(DownloadJob, gid)
            assert row is not None
            assert row.downloaded_images == 2
            assert row.bytes_downloaded == 200
            assert row.payload_json is not None
    finally:
        await _reset_pool()


async def test_migrate_download_job_adds_stale_refresh_attempts_column() -> None:
    from sqlalchemy import text  # noqa: PLC0415

    from src.db import _migrate_download_job_columns, _table_columns  # noqa: PLC0415

    db = DatabaseManager()
    await db.ensure_initialized()
    assert db._engine is not None
    async with db._engine.begin() as conn:
        await conn.run_sync(lambda sc: sc.execute(text("DROP TABLE IF EXISTS download_job")))
        await conn.run_sync(
            lambda sc: sc.execute(
                text(
                    """
                    CREATE TABLE download_job (
                        gallery_id INTEGER PRIMARY KEY,
                        title VARCHAR NOT NULL DEFAULT '',
                        status VARCHAR NOT NULL,
                        active BOOLEAN NOT NULL DEFAULT 0,
                        total_images INTEGER NOT NULL DEFAULT 0,
                        downloaded_images INTEGER NOT NULL DEFAULT 0,
                        failed_images INTEGER NOT NULL DEFAULT 0,
                        error VARCHAR,
                        payload_json VARCHAR,
                        started_at FLOAT,
                        finished_at FLOAT,
                        updated_at FLOAT NOT NULL DEFAULT 0,
                        bytes_downloaded INTEGER NOT NULL DEFAULT 0,
                        retry_count INTEGER NOT NULL DEFAULT 0,
                        failover_count INTEGER NOT NULL DEFAULT 0,
                        rate_limit_hits INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
            )
        )
        await conn.run_sync(_migrate_download_job_columns)
        cols = await conn.run_sync(lambda sc: _table_columns(sc, "download_job"))
        assert "stale_refresh_attempts" in cols


async def test_stale_cdn_auto_refreshes_and_succeeds() -> None:
    from src.client.nhentai import CdnImageStreamError  # noqa: PLC0415

    pool = await _reset_pool()
    gid = 980050
    stale_gallery = make_test_gallery(gid, title="Stale CDN Gallery")
    fresh_gallery = make_test_gallery(
        gid,
        title="Stale CDN Gallery",
        pages=[{"number": 1, "path": f"galleries/fresh-{gid}/001.webp"}],
    )
    gallery_dir = None

    async def fake_stream(page_path: str):
        if "custom-" in page_path:
            raise CdnImageStreamError("not found", last_status=404, is_transient=False)
        yield b"fresh-bytes"

    try:
        with (
            patch(
                "src.downloader.check_file_status_gallery",
                new_callable=AsyncMock,
                return_value=FileStatus.NOT_FOUND,
            ),
            patch.object(
                NhentaiClientWithCache,
                "get_gallery",
                new_callable=AsyncMock,
                return_value=fresh_gallery,
            ) as mock_refresh,
            patch.object(NhentaiClientWithCache, "get_page_image_stream", side_effect=fake_stream),
            patch.object(pool, "save_cbz", new_callable=AsyncMock),
        ):
            assert await pool.add(stale_gallery) == "started"  # type: ignore[arg-type]
            task = pool._tasks.get(gid)
            assert task is not None
            await asyncio.wait_for(task, timeout=5.0)
            mock_refresh.assert_awaited_once_with(gid, bypass_cache=True)

        done = await pool.get_latest_status(gid)
        assert done is not None
        assert done["status"] == "completed"
        assert done["staleRefreshAttempts"] == 1
        assert done["bytesDownloaded"] == len(b"fresh-bytes")
    finally:
        await _reset_pool()
        if gallery_dir is not None:
            shutil.rmtree(gallery_dir, ignore_errors=True)


async def test_stale_cdn_exhausts_after_three_refreshes_and_asks_retry() -> None:
    from src.client.nhentai import CdnImageStreamError  # noqa: PLC0415

    pool = await _reset_pool()
    gid = 980051
    stale_gallery = make_test_gallery(gid, title="Always Stale")

    async def always_404(page_path: str):
        del page_path
        raise CdnImageStreamError("not found", last_status=404, is_transient=False)
        yield b""  # pragma: no cover

    try:
        with (
            patch(
                "src.downloader.check_file_status_gallery",
                new_callable=AsyncMock,
                return_value=FileStatus.NOT_FOUND,
            ),
            patch.object(
                NhentaiClientWithCache,
                "get_gallery",
                new_callable=AsyncMock,
                return_value=stale_gallery,
            ) as mock_refresh,
            patch.object(NhentaiClientWithCache, "get_page_image_stream", side_effect=always_404),
        ):
            assert await pool.add(stale_gallery) == "started"  # type: ignore[arg-type]
            task = pool._tasks.get(gid)
            assert task is not None
            await asyncio.wait_for(task, timeout=5.0)
            assert mock_refresh.await_count == 3

        failed = await pool.get_latest_status(gid)
        assert failed is not None
        assert failed["status"] == "failed"
        assert failed["active"] is False
        assert failed["staleRefreshAttempts"] == 3
        assert failed["error"] == "stale CDN metadata after 3 refresh attempts; press retry to try again"

        await pool._persist_job_snapshot(
            {**failed, "status": "paused", "active": True},
            payload=stale_gallery,  # type: ignore[arg-type]
        )
        ra, _ = await pool.restore_from_db()
        assert ra == 1
        with (
            patch.object(
                NhentaiClientWithCache,
                "get_gallery",
                new_callable=AsyncMock,
                return_value=stale_gallery,
            ) as mock_refresh_after,
            patch.object(NhentaiClientWithCache, "get_page_image_stream", side_effect=always_404),
        ):
            assert await pool.resume(gid) is True
            task = pool._tasks.get(gid)
            assert task is not None
            await asyncio.wait_for(task, timeout=5.0)
            assert mock_refresh_after.await_count == 0
    finally:
        await _reset_pool()
