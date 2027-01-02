# pyright: reportPrivateUsage=false
from __future__ import annotations

import asyncio
import shutil
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import src.downloader as downloader_module
from src.app import app
from src.client.nhentai import NhentaiClientWithCache
from src.config import Config
from src.downloader import (
    DownloadPool,
    DownloadProgressWithLock,
    _resolve_gallery_title,
)
from src.enums import DownloadStatus, FileStatus
from src.manga import (
    GalleryScanner,
    UnsupportedLanguageError,
    check_file_status_gallery,
    make_gallery_path,
    resolve_page_number,
)
from src.routes.readlists import _gallery_id_from_book_id
from src.routes.series import delete_series
from src.utils.xml import XMLWriter

from .conftest import make_test_gallery, write_off_test_cbz

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

    from src._types.downloads import DownloadQueueItemDto
    from src._types.nhentai import GalleryDetailResponse, ParsedMangaTitle


async def _wait_event(event: asyncio.Event, timeout: float = 5.0) -> None:
    await asyncio.wait_for(event.wait(), timeout=timeout)


def _parsed_title(main_title: str) -> ParsedMangaTitle:
    return {
        "main_title": main_title,
        "chapter_number": 1,
        "chapter_title": "",
        "english_title": None,
    }


def _as_gallery(data: dict[str, object]) -> GalleryDetailResponse:
    return cast("GalleryDetailResponse", data)


async def _reset_pool(pool: DownloadPool) -> None:
    pool._callbacks.clear()
    await pool.resume_all()
    pool._shutting_down = False
    pool._progress.clear()
    pool._tasks.clear()
    pool._save_tasks.clear()
    pool._reserved.clear()
    pool._cancelled_reserved.clear()
    pool._paused_events.clear()
    pool._gallery_paths.clear()
    pool.clear_history()


@pytest.fixture(autouse=True)
async def _isolate_controls_state() -> AsyncIterator[None]:
    pool = DownloadPool()
    await _reset_pool(pool)
    GalleryScanner.clear_gallery_dirs()
    try:
        yield
    finally:
        pool._callbacks.clear()
        await asyncio.wait_for(pool.shutdown(wait=True), timeout=5.0)
        await _reset_pool(pool)
        GalleryScanner.clear_gallery_dirs()


def _async_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _make_pages(gallery_id: int, numbers: list[int], ext: str = "jpg") -> list[dict[str, object]]:
    return [
        {
            "number": num,
            "path": f"galleries/ctrl-{gallery_id}/{num}.{ext}",
            "width": 800,
            "height": 1100,
            "thumbnail": f"galleries/ctrl-{gallery_id}/{num}t.{ext}",
            "thumbnail_width": 100,
            "thumbnail_height": 150,
        }
        for num in numbers
    ]


async def test_m2_l6_latest_status_and_routes_expose_history_and_rounded_progress() -> None:
    pool = DownloadPool()
    failed_gid = 970001
    cancelled_gid = 970002
    active_gid = 970003

    failed_ctx = DownloadProgressWithLock(
        gallery_id=failed_gid,
        gallery_title="Failed Gallery",
        total_images=3,
        downloaded_images=1,
        failed_images=2,
        status=DownloadStatus.FAILED,
        error="upstream 502",
        updated_at=1700000100.5,
    )
    cancelled_ctx = DownloadProgressWithLock(
        gallery_id=cancelled_gid,
        gallery_title="Cancelled Gallery",
        total_images=4,
        downloaded_images=1,
        status=DownloadStatus.CANCELLED,
        error=None,
        updated_at=1700000200.25,
    )
    active_ctx = DownloadProgressWithLock(
        gallery_id=active_gid,
        gallery_title="Active Gallery",
        total_images=3,
        downloaded_images=1,
        status=DownloadStatus.DOWNLOADING,
        error=None,
        updated_at=1700000300.75,
    )

    pool._progress[failed_gid] = failed_ctx
    await pool._remove_progress_and_task(failed_gid)
    pool._progress[cancelled_gid] = cancelled_ctx
    await pool._remove_progress_and_task(cancelled_gid)
    pool._progress[active_gid] = active_ctx

    failed_latest = await pool.get_latest_status(failed_gid)
    cancelled_latest = await pool.get_latest_status(cancelled_gid)
    active_latest = await pool.get_latest_status(active_gid)

    assert failed_latest is not None
    assert failed_latest["active"] is False
    assert failed_latest["status"] == "failed"
    assert failed_latest["error"] == "upstream 502"
    assert failed_latest["progressPercentage"] == 33.33

    assert cancelled_latest is not None
    assert cancelled_latest["active"] is False
    assert cancelled_latest["status"] == "cancelled"

    assert active_latest is not None
    assert active_latest["active"] is True
    assert active_latest["status"] == "downloading"
    assert active_latest["progressPercentage"] == 33.33

    async with _async_client() as ac:
        failed_resp = await ac.get(f"/api/v1/series/{failed_gid}/download-status")
        assert failed_resp.status_code == 200
        failed_body = failed_resp.json()
        assert failed_body["status"] == "failed"
        assert failed_body["error"] == "upstream 502"
        assert isinstance(failed_body["updatedAt"], float)
        assert failed_body["progress"] == 33.33

        cancelled_resp = await ac.get(f"/api/v1/series/{cancelled_gid}/download-status")
        assert cancelled_resp.status_code == 200
        cancelled_body = cancelled_resp.json()
        assert cancelled_body["status"] == "cancelled"
        assert cancelled_body["error"] is None
        assert isinstance(cancelled_body["updatedAt"], float)
        assert cancelled_body["progress"] == 25.0

        active_resp = await ac.get(f"/api/v1/series/{active_gid}/download-status")
        assert active_resp.status_code == 200
        assert active_resp.json()["progress"] == 33.33

        batch_resp = await ac.post(
            "/api/v1/series/status",
            json={
                "items": [
                    {"id": failed_gid, "title": "Failed Gallery", "language": "english"},
                    {"id": cancelled_gid, "title": "Cancelled Gallery", "language": "english"},
                    {"id": active_gid, "title": "Active Gallery", "language": "english"},
                ]
            },
        )
        assert batch_resp.status_code == 200
        statuses = batch_resp.json()["statuses"]

        assert statuses[str(failed_gid)]["downloadStatus"] == "failed"
        assert statuses[str(failed_gid)]["error"] == "upstream 502"
        assert isinstance(statuses[str(failed_gid)]["updatedAt"], float)

        assert statuses[str(cancelled_gid)]["downloadStatus"] == "cancelled"
        assert isinstance(statuses[str(cancelled_gid)]["updatedAt"], float)

        assert statuses[str(active_gid)]["downloadStatus"] == "downloading"
        assert statuses[str(active_gid)]["progress"] == 33.33
        assert isinstance(statuses[str(active_gid)]["updatedAt"], float)


async def test_m5_non_ascii_superscript_digits_rejected() -> None:
    superscript = "\u00b2"
    assert _gallery_id_from_book_id(superscript) is None
    assert _gallery_id_from_book_id(f"{superscript}-1") is None

    async with _async_client() as ac:
        cases = [
            ("POST", f"/api/v1/downloads/{superscript}/cancel"),
            ("GET", f"/api/v1/series/{superscript}/download-status"),
            ("POST", f"/api/v1/series/{superscript}/download"),
            ("GET", f"/api/v1/books/{superscript}-1/pages/1"),
            ("GET", f"/api/v2/series/{superscript}/read-progress/tachiyomi"),
            ("GET", f"/api/v1/tags/book?series_id={superscript}"),
        ]
        for method, url in cases:
            resp = await ac.request(method, url)
            assert resp.status_code == 400, f"{method} {url} returned {resp.status_code}: {resp.text}"


async def test_m7_add_returns_converting_non_blocking_and_updates_progress() -> None:
    gid = 970010
    gallery = _as_gallery(make_test_gallery(gid, title="M7 Converting", pages=_make_pages(gid, [1, 2])))
    gallery_dir = Path(Config.gallery_path) / "english" / "m7 converting"
    img_dir = gallery_dir / str(gid)
    img_dir.mkdir(parents=True, exist_ok=True)
    (img_dir / "1.jpg").write_bytes(b"img1")
    (img_dir / "2.jpg").write_bytes(b"img2")

    pool = DownloadPool()
    entered_save = threading.Event()
    release_save = threading.Event()
    events: list[tuple[str, DownloadQueueItemDto]] = []

    async def _recorder(event: str, item: DownloadQueueItemDto) -> None:
        events.append((event, item))

    def _blocking_save(info: GalleryDetailResponse, gallery_path: Path, remove_images: bool = True) -> None:
        entered_save.set()
        assert release_save.wait(timeout=5.0), "save thread was not released"
        (gallery_path / f"{info['id']}.cbz").write_bytes(b"fake-cbz")

    pool.register_callback(_recorder)
    try:
        with patch.object(pool, "_sync_save_cbz", side_effect=_blocking_save):
            add_result = await asyncio.wait_for(pool.add(gallery), timeout=2.0)
            assert add_result == "converting"

            entered = await asyncio.to_thread(entered_save.wait, 5.0)
            assert entered is True
            assert await pool.is_active(gid) is True

            release_save.set()
            convert_task = pool._tasks.get(gid)
            assert convert_task is not None
            await asyncio.wait_for(convert_task, timeout=5.0)

        latest = await pool.get_latest_status(gid)
        assert latest is not None
        assert latest["status"] == "completed"
        assert latest["downloadedImages"] == 2
        assert latest["totalImages"] == 2
        assert latest["progressPercentage"] == 100.0
        assert any(name == "completed" for name, _ in events)
    finally:
        release_save.set()
        shutil.rmtree(gallery_dir, ignore_errors=True)


async def test_m7_start_and_retry_status_codes() -> None:
    gid = 970011
    gallery = make_test_gallery(gid, title="M7 Routes")

    async with _async_client() as ac:
        with (
            patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery),
            patch.object(DownloadPool, "add", new_callable=AsyncMock) as mock_add,
        ):
            for result, expected_code in (
                ("already_downloading", 409),
                ("cancelled", 409),
                ("converting", 200),
            ):
                mock_add.return_value = result
                start_resp = await ac.post(f"/api/v1/series/{gid}/download")
                assert start_resp.status_code == expected_code

                retry_resp = await ac.post(f"/api/v1/downloads/{gid}/retry")
                assert retry_resp.status_code == expected_code


async def test_m8_empty_sanitized_title_raises_and_resolve_title_fallback() -> None:
    with pytest.raises(ValueError, match="empty"):
        await make_gallery_path(gallery_title=_parsed_title(""), gallery_language="english")

    with pytest.raises(ValueError, match="empty"):
        await make_gallery_path(gallery_title=_parsed_title("!!!...///"), gallery_language="english")

    info = _as_gallery(make_test_gallery(970020, title="[Group] [English]"))
    parsed, used_fallback = _resolve_gallery_title(info)
    assert used_fallback is True
    assert parsed["main_title"] == "gallery_970020"


async def test_m10_l10_download_status_local_cbz_and_num_pages_fallback() -> None:
    cbz_gid = 970030
    remote_gid = 970031
    cbz_dir = Path(Config.gallery_path) / "english" / "m10-local"
    cbz_path = cbz_dir / f"{cbz_gid}.cbz"
    write_off_test_cbz(
        cbz_path,
        cbz_gid,
        title="M10 Local",
        images=[("1.jpg", b"a" * 32), ("2.jpg", b"b" * 32), ("3.jpg", b"c" * 32)],
    )

    try:
        await GalleryScanner.scan_gallery_dir("english", "m10-local")
        async with _async_client() as ac:
            with patch.object(
                NhentaiClientWithCache,
                "get_gallery",
                new_callable=AsyncMock,
                side_effect=AssertionError("get_gallery should not be called for local cbz"),
            ):
                resp = await ac.get(f"/api/v1/series/{cbz_gid}/download-status")
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "completed"
            assert body["downloaded"] == 3
            assert body["total"] == 3
            assert body["progress"] == 100.0

            empty_pages_gallery = make_test_gallery(remote_gid, title="L10 Empty Pages", pages=[])
            empty_pages_gallery["num_pages"] = 12
            with patch.object(
                NhentaiClientWithCache,
                "get_gallery",
                new_callable=AsyncMock,
                return_value=empty_pages_gallery,
            ):
                remote_resp = await ac.get(f"/api/v1/series/{remote_gid}/download-status")
            assert remote_resp.status_code == 200
            assert remote_resp.json()["status"] == "not_downloaded"
            assert remote_resp.json()["total"] == 12
    finally:
        shutil.rmtree(cbz_dir, ignore_errors=True)


async def test_m11_mid_loop_cancel_and_positive_page_numbers() -> None:
    assert resolve_page_number(5, 1) == 5
    assert resolve_page_number(9, 2) == 9
    assert resolve_page_number(0, 3) == 3
    assert resolve_page_number(True, 4) == 4
    assert resolve_page_number(None, 7) == 7

    gid = 970040
    pages = _make_pages(gid, [5, 9])
    gallery = _as_gallery(make_test_gallery(gid, title="M11 Sparse Pages", pages=pages))
    gallery_dir = Path(Config.gallery_path) / "english" / "m11 sparse pages"
    img_dir = gallery_dir / str(gid)

    pool = DownloadPool()
    first_page_started = asyncio.Event()
    first_page_cancelled = asyncio.Event()
    recorded_numbers: list[int] = []

    async def _fake_download_image(
        page_path: str,
        page_number: int,
        ext: str,
        path: Path,
        gallery_id: int,
    ) -> None:
        recorded_numbers.append(page_number)
        if page_number == 5:
            first_page_started.set()
            try:
                await asyncio.sleep(30.0)
            except asyncio.CancelledError:
                first_page_cancelled.set()
                raise

    progress_ctx = DownloadProgressWithLock(
        gallery_id=gid,
        gallery_title="M11 Sparse Pages",
        total_images=2,
        status=DownloadStatus.DOWNLOADING,
    )
    pool._progress[gid] = progress_ctx
    real_wait_if_paused = pool._wait_if_paused
    wait_calls = 0

    async def _wait_and_cancel_on_second(target_gid: int) -> None:
        nonlocal wait_calls
        wait_calls += 1
        if wait_calls == 2:
            await _wait_event(first_page_started)
            async with progress_ctx.context_lock() as progress:
                progress.status = DownloadStatus.CANCELLED
        await real_wait_if_paused(target_gid)

    try:
        with (
            patch.object(pool, "_download_image", side_effect=_fake_download_image),
            patch.object(pool, "_wait_if_paused", side_effect=_wait_and_cancel_on_second),
        ):
            await asyncio.wait_for(pool._download(progress_ctx, gallery), timeout=5.0)

        await _wait_event(first_page_cancelled)
        assert recorded_numbers == [5]

        img_dir.mkdir(parents=True, exist_ok=True)
        (img_dir / "5.jpg").write_bytes(b"page-5")
        (img_dir / "9.jpg").write_bytes(b"page-9")
        status = await check_file_status_gallery(gallery)
        assert status == FileStatus.COMPLETED
    finally:
        shutil.rmtree(gallery_dir, ignore_errors=True)


async def test_l1_clear_history_async_and_delete_endpoint() -> None:
    pool = DownloadPool()
    for gid in (970050, 970051):
        pool._progress[gid] = DownloadProgressWithLock(
            gallery_id=gid,
            gallery_title=f"History {gid}",
            total_images=1,
            status=DownloadStatus.FAILED,
            error="boom",
        )
        await pool._remove_progress_and_task(gid)

    cleared = await pool.clear_history_async()
    assert cleared == 2
    assert len(pool._history) == 0

    pool._progress[970052] = DownloadProgressWithLock(
        gallery_id=970052,
        gallery_title="History Endpoint",
        total_images=1,
        status=DownloadStatus.CANCELLED,
    )
    await pool._remove_progress_and_task(970052)

    async with _async_client() as ac:
        resp = await ac.delete("/api/v1/downloads/history")
    assert resp.status_code == 200
    assert resp.json() == {"clearedCount": 1}
    assert len(pool._history) == 0


async def test_l4_failed_transitions_populate_error_message() -> None:
    pool = DownloadPool()

    invalid_ctx = DownloadProgressWithLock(gallery_id=0, gallery_title="", total_images=1)
    invalid_gallery = _as_gallery(make_test_gallery(0, title=""))
    await pool._download(invalid_ctx, invalid_gallery)
    async with invalid_ctx.context_lock() as progress:
        assert progress.status == DownloadStatus.FAILED
        assert progress.error

    no_pages_ctx = DownloadProgressWithLock(gallery_id=970060, gallery_title="No Pages", total_images=0)
    no_pages_gallery = _as_gallery(make_test_gallery(970060, title="No Pages", pages=[]))
    await pool._download(no_pages_ctx, no_pages_gallery)
    async with no_pages_ctx.context_lock() as progress:
        assert progress.status == DownloadStatus.FAILED
        assert progress.error

    bad_lang_ctx = DownloadProgressWithLock(gallery_id=970061, gallery_title="Bad Lang", total_images=1)
    bad_lang_gallery = _as_gallery(make_test_gallery(970061, title="Bad Lang", language="klingon"))
    await pool._download(bad_lang_ctx, bad_lang_gallery)
    async with bad_lang_ctx.context_lock() as progress:
        assert progress.status == DownloadStatus.FAILED
        assert progress.error

    missing_path_gid = 970062
    missing_path_gallery = _as_gallery(
        make_test_gallery(
            missing_path_gid,
            title="Missing Path",
            pages=[{"number": 1, "path": "", "width": 100, "height": 100}],
        )
    )
    missing_path_dir = Path(Config.gallery_path) / "english" / "missing path"
    missing_path_ctx = DownloadProgressWithLock(
        gallery_id=missing_path_gid,
        gallery_title="Missing Path",
        total_images=1,
    )
    pool._progress[missing_path_gid] = missing_path_ctx
    try:
        await pool._download(missing_path_ctx, missing_path_gallery)
        async with missing_path_ctx.context_lock() as progress:
            assert progress.status == DownloadStatus.FAILED
            assert progress.error
    finally:
        await pool._remove_progress_and_task(missing_path_gid)
        shutil.rmtree(missing_path_dir, ignore_errors=True)

    convert_cases: list[tuple[int, Exception, str]] = [
        (970063, UnsupportedLanguageError("bad language"), "unsupported_language"),
        (970064, ValueError("no images"), "no_images"),
    ]
    for gid, exc, expected in convert_cases:
        ctx = DownloadProgressWithLock(gallery_id=gid, gallery_title=f"Convert {gid}", total_images=1)
        pool._progress[gid] = ctx
        with patch.object(pool, "save_cbz", new_callable=AsyncMock, side_effect=exc):
            result = await pool._convert_task(ctx, _as_gallery(make_test_gallery(gid)))
        assert result == expected
        latest = await pool.get_latest_status(gid)
        assert latest is not None
        assert latest["status"] == "failed"
        assert latest["error"]

    save_fail_gid = 970065
    save_fail_gallery = _as_gallery(make_test_gallery(save_fail_gid, title="Save Fail"))
    save_fail_ctx = DownloadProgressWithLock(
        gallery_id=save_fail_gid,
        gallery_title="Save Fail",
        total_images=1,
        status=DownloadStatus.COMPLETED,
    )
    pool._progress[save_fail_gid] = save_fail_ctx
    with (
        patch.object(pool, "_download", new_callable=AsyncMock),
        patch.object(pool, "save_cbz", new_callable=AsyncMock, side_effect=RuntimeError("disk full")),
    ):
        await pool._download_task(save_fail_ctx, save_fail_gallery)
    latest_save = await pool.get_latest_status(save_fail_gid)
    assert latest_save is not None
    assert latest_save["status"] == "failed"
    assert latest_save["error"] == "disk full"


async def test_l5_delete_series_error_returns_500_and_preserves_unrelated_dirs() -> None:
    target_gid = 970070
    other_gid = 970071
    target_dir = Path(Config.gallery_path) / "english" / "l5-target"
    other_dir = Path(Config.gallery_path) / "english" / "l5-other"
    write_off_test_cbz(target_dir / f"{target_gid}.cbz", target_gid, title="L5 Target")
    write_off_test_cbz(other_dir / f"{other_gid}.cbz", other_gid, title="L5 Other")

    try:
        await GalleryScanner.scan_gallery_dir("english", "l5-target")
        await GalleryScanner.scan_gallery_dir("english", "l5-other")

        with (
            patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=None),
            patch("src.routes.series._remove_cbz_artifacts", side_effect=PermissionError("locked")),
        ):
            with pytest.raises(Exception) as exc_info:
                await delete_series(str(target_gid))
            assert getattr(exc_info.value, "status_code", None) == 500

        async with _async_client() as ac:
            with (
                patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=None),
                patch("src.routes.series._remove_cbz_artifacts", side_effect=PermissionError("locked")),
            ):
                resp = await ac.post(f"/api/v1/series/{target_gid}/delete")
            assert resp.status_code == 500

        assert await GalleryScanner.get_chapter_file(other_gid) is not None
        assert "l5-other" in GalleryScanner._gallery_dirs.get("english", {})
    finally:
        shutil.rmtree(target_dir, ignore_errors=True)
        shutil.rmtree(other_dir, ignore_errors=True)


def test_l8_xml_strips_illegal_control_chars_and_handles_missing_num_pages() -> None:
    writer = XMLWriter()
    writer.create_root("ComicInfo")
    writer.add_element("Title", "Bad\x00Title\x0bWith\x0cCtrl\x1fChars & <Tags>")
    xml_text = writer.to_string()
    root = ET.fromstring(xml_text)  # noqa: S314
    assert root.findtext("Title") == "BadTitleWithCtrlChars & <Tags>"

    gallery = make_test_gallery(970080, title="No Num Pages")
    gallery.pop("num_pages", None)
    info_writer = XMLWriter()
    info_writer.from_gallery_info(_as_gallery(gallery), folder="no-num-pages")
    parsed_root = ET.fromstring(info_writer.to_string())  # noqa: S314
    assert parsed_root.findtext("PageCount") == "0"


async def test_l9_retry_passes_bypass_cache_true() -> None:
    gid = 970090
    gallery = make_test_gallery(gid, title="L9 Bypass Cache")
    async with _async_client() as ac:
        with (
            patch.object(
                NhentaiClientWithCache,
                "get_gallery",
                new_callable=AsyncMock,
                return_value=gallery,
            ) as mock_get,
            patch.object(DownloadPool, "add", new_callable=AsyncMock, return_value="started"),
        ):
            resp = await ac.post(f"/api/v1/downloads/{gid}/retry", params={"bypass_cache": "true"})
    assert resp.status_code == 200
    mock_get.assert_awaited_once_with(gid, bypass_cache=True)


async def test_pause_resume_and_cancel_paused_job() -> None:
    gid = 970100
    pages = _make_pages(gid, [1, 2])
    gallery = _as_gallery(make_test_gallery(gid, title="Pause Resume", pages=pages))
    gallery_dir = Path(Config.gallery_path) / "english" / "pause resume"

    pool = DownloadPool()
    original_image_semaphore = pool._image_semaphore
    pool._image_semaphore = asyncio.Semaphore(1)
    first_page_started = asyncio.Event()
    allow_first_page = asyncio.Event()
    second_page_started = asyncio.Event()
    allow_second_page = asyncio.Event()

    async def _fake_stream(self: NhentaiClientWithCache, page_path: str) -> AsyncGenerator[bytes, None]:
        if page_path.endswith("/1.jpg"):
            first_page_started.set()
            await _wait_event(allow_first_page)
            yield b"page-1"
            return
        second_page_started.set()
        await _wait_event(allow_second_page)
        yield b"page-2"

    try:
        with (
            patch.object(NhentaiClientWithCache, "get_page_image_stream", new=_fake_stream),
            patch.object(pool, "save_cbz", new_callable=AsyncMock),
        ):
            assert await pool.add(gallery) == "started"
            await _wait_event(first_page_started)

            async with _async_client() as ac:
                pause_resp = await ac.post(f"/api/v1/downloads/{gid}/pause")
                assert pause_resp.status_code == 200
                assert pause_resp.json() == {"seriesId": str(gid), "paused": True}

                paused_list = await ac.get("/api/v1/downloads", params={"status": "paused"})
                assert paused_list.status_code == 200
                assert [item["seriesId"] for item in paused_list.json()["items"]] == [str(gid)]

                allow_first_page.set()
                await asyncio.sleep(0.05)
                assert second_page_started.is_set() is False

                resume_resp = await ac.post(f"/api/v1/downloads/{gid}/resume")
                assert resume_resp.status_code == 200
                assert resume_resp.json() == {"seriesId": str(gid), "resumed": True}

            await _wait_event(second_page_started)

            async with _async_client() as ac:
                pause_again = await ac.post(f"/api/v1/downloads/{gid}/pause")
                assert pause_again.status_code == 200
                assert pause_again.json()["paused"] is True

            allow_second_page.set()
            cancelled = await asyncio.wait_for(pool.cancel(gid, wait=True), timeout=5.0)
            assert cancelled is True
            latest = await pool.get_latest_status(gid)
            assert latest is not None
            assert latest["status"] == "cancelled"
    finally:
        allow_first_page.set()
        allow_second_page.set()
        pool._image_semaphore = original_image_semaphore
        shutil.rmtree(gallery_dir, ignore_errors=True)


async def test_pause_all_resume_all_and_cancel_all_delete_artifacts() -> None:
    gid = 970110
    pages = _make_pages(gid, [1, 2])
    gallery = _as_gallery(make_test_gallery(gid, title="Global Controls", pages=pages))
    gallery_dir = Path(Config.gallery_path) / "english" / "global controls"
    img_dir = gallery_dir / str(gid)

    pool = DownloadPool()
    started = asyncio.Event()

    async def _blocking_stream(self: NhentaiClientWithCache, page_path: str) -> AsyncGenerator[bytes, None]:
        started.set()
        await asyncio.sleep(30.0)
        yield b"never"

    try:
        with patch.object(NhentaiClientWithCache, "get_page_image_stream", new=_blocking_stream):
            assert await pool.add(gallery) == "started"
            await _wait_event(started)
            assert img_dir.is_dir()
            (img_dir / "partial.jpg").write_bytes(b"partial")

            async with _async_client() as ac:
                pause_all_resp = await ac.post("/api/v1/downloads/pause-all")
                assert pause_all_resp.status_code == 200
                assert pause_all_resp.json()["queuePaused"] is True
                assert pause_all_resp.json()["pausedCount"] == 1

                queue_resp = await ac.get("/api/v1/downloads", params={"status": "paused"})
                assert queue_resp.status_code == 200
                queue_body = queue_resp.json()
                assert queue_body["queuePaused"] is True
                assert [item["seriesId"] for item in queue_body["items"]] == [str(gid)]

                resume_all_resp = await ac.post("/api/v1/downloads/resume-all")
                assert resume_all_resp.status_code == 200
                assert resume_all_resp.json()["queuePaused"] is False
                assert resume_all_resp.json()["resumedCount"] == 1

                cancel_all_resp = await asyncio.wait_for(
                    ac.post("/api/v1/downloads/cancel-all", params={"delete_artifacts": "true"}),
                    timeout=5.0,
                )
                assert cancel_all_resp.status_code == 200
                assert cancel_all_resp.json() == {"cancelledIds": [str(gid)]}

            assert not img_dir.exists()
    finally:
        shutil.rmtree(gallery_dir, ignore_errors=True)


async def test_lifecycle_callbacks_order_resilience_and_unregister() -> None:
    pool = DownloadPool()
    events: list[tuple[str, str]] = []
    started_event = asyncio.Event()

    async def _good_callback(event: str, item: DownloadQueueItemDto) -> None:
        events.append((event, item["seriesId"]))

    async def _failing_callback(event: str, item: DownloadQueueItemDto) -> None:
        raise RuntimeError(f"callback failure on {event}")

    async def _slow_callback(event: str, item: DownloadQueueItemDto) -> None:
        await asyncio.sleep(1.0)

    async def _fast_stream(self: NhentaiClientWithCache, page_path: str) -> AsyncGenerator[bytes, None]:
        started_event.set()
        yield b"ok"

    original_timeout = downloader_module._CALLBACK_TIMEOUT_SECONDS
    downloader_module._CALLBACK_TIMEOUT_SECONDS = 0.05
    pool.register_callback(_failing_callback)
    pool.register_callback(_slow_callback)
    pool.register_callback(_good_callback)

    completed_gid = 970120
    completed_gallery = _as_gallery(make_test_gallery(completed_gid, title="Callback Completed"))
    completed_dir = Path(Config.gallery_path) / "english" / "callback completed"

    cancelled_gid = 970121
    cancelled_gallery = _as_gallery(make_test_gallery(cancelled_gid, title="Callback Cancelled"))
    cancelled_dir = Path(Config.gallery_path) / "english" / "callback cancelled"

    failed_gid = 970122
    failed_gallery = _as_gallery(make_test_gallery(failed_gid, title="Callback Failed"))
    failed_dir = Path(Config.gallery_path) / "english" / "callback failed"

    try:
        with (
            patch.object(NhentaiClientWithCache, "get_page_image_stream", new=_fast_stream),
            patch.object(pool, "save_cbz", new_callable=AsyncMock),
        ):
            assert await pool.add(completed_gallery) == "started"
            task = pool._tasks.get(completed_gid)
            assert task is not None
            await asyncio.wait_for(task, timeout=5.0)

        completed_events = [ev for ev, sid in events if sid == str(completed_gid)]
        assert completed_events == ["queued", "started", "completed"]

        async def _blocking_stream(self: NhentaiClientWithCache, page_path: str) -> AsyncGenerator[bytes, None]:
            started_event.set()
            await asyncio.sleep(30.0)
            yield b"never"

        started_event.clear()
        with patch.object(NhentaiClientWithCache, "get_page_image_stream", new=_blocking_stream):
            assert await pool.add(cancelled_gallery) == "started"
            await _wait_event(started_event)
            assert await pool.pause(cancelled_gid) is True
            assert await pool.resume(cancelled_gid) is True
            assert await asyncio.wait_for(pool.cancel(cancelled_gid, wait=True), timeout=5.0) is True

        cancelled_events = [ev for ev, sid in events if sid == str(cancelled_gid)]
        assert cancelled_events == ["queued", "started", "paused", "resumed", "cancelled"]

        with (
            patch.object(NhentaiClientWithCache, "get_page_image_stream", new=_fast_stream),
            patch.object(pool, "save_cbz", new_callable=AsyncMock, side_effect=RuntimeError("save boom")),
        ):
            assert await pool.add(failed_gallery) == "started"
            fail_task = pool._tasks.get(failed_gid)
            assert fail_task is not None
            await asyncio.wait_for(fail_task, timeout=5.0)

        failed_events = [ev for ev, sid in events if sid == str(failed_gid)]
        assert failed_events == ["queued", "started", "failed"]

        pool.unregister_callback(_good_callback)
        before_count = len(events)
        with (
            patch.object(NhentaiClientWithCache, "get_page_image_stream", new=_fast_stream),
            patch.object(pool, "save_cbz", new_callable=AsyncMock),
        ):
            unreg_gid = 970123
            unreg_dir = Path(Config.gallery_path) / "english" / "callback unregistered"
            try:
                assert await pool.add(_as_gallery(make_test_gallery(unreg_gid, title="Callback Unregistered"))) == (
                    "started"
                )
                unreg_task = pool._tasks.get(unreg_gid)
                assert unreg_task is not None
                await asyncio.wait_for(unreg_task, timeout=5.0)
            finally:
                shutil.rmtree(unreg_dir, ignore_errors=True)
        assert len(events) == before_count
    finally:
        downloader_module._CALLBACK_TIMEOUT_SECONDS = original_timeout
        shutil.rmtree(completed_dir, ignore_errors=True)
        shutil.rmtree(cancelled_dir, ignore_errors=True)
        shutil.rmtree(failed_dir, ignore_errors=True)


async def test_b01_add_while_globally_paused_enqueues_paused_without_semaphore() -> None:
    pool = DownloadPool()
    gid = 970201
    gallery = _as_gallery(make_test_gallery(gid, title="B01 Paused Enqueue"))
    events: list[tuple[str, str]] = []

    async def _recorder(event: str, item: DownloadQueueItemDto) -> None:
        events.append((event, item["status"]))

    pool.register_callback(_recorder)
    original_sem = pool._semaphore
    pool._semaphore = asyncio.Semaphore(1)
    await pool._semaphore.acquire()
    try:
        with patch(
            "src.downloader.check_file_status_gallery",
            new_callable=AsyncMock,
            return_value=FileStatus.NOT_FOUND,
        ):
            await pool.pause_all()
            result = await asyncio.wait_for(pool.add(gallery), timeout=2.0)

        assert result == "paused"
        assert pool._semaphore._value == 0
        latest = await pool.get_latest_status(gid)
        assert latest is not None
        assert latest["active"] is True
        assert latest["status"] == "paused"
        assert gid not in pool._tasks
        assert not any(ev == "started" for ev, _ in events)
        assert ("queued", "paused") in events
    finally:
        pool._semaphore.release()
        pool._semaphore = original_sem


async def test_b02_paused_job_releases_semaphores_for_queued_job() -> None:
    pool = DownloadPool()
    gid_a = 970202
    gid_b = 970203
    gallery_a = _as_gallery(make_test_gallery(gid_a, title="B02 Paused A", pages=_make_pages(gid_a, [1, 2])))
    gallery_b = _as_gallery(make_test_gallery(gid_b, title="B02 Running B", pages=_make_pages(gid_b, [1])))
    dir_a = Path(Config.gallery_path) / "english" / "b02 paused a"
    dir_b = Path(Config.gallery_path) / "english" / "b02 running b"

    original_sem = pool._semaphore
    original_img_sem = pool._image_semaphore
    pool._semaphore = asyncio.Semaphore(1)
    pool._image_semaphore = asyncio.Semaphore(1)

    a_page1_started = asyncio.Event()
    a_page1_release = asyncio.Event()
    b_completed = asyncio.Event()

    async def _fake_stream(self: NhentaiClientWithCache, page_path: str) -> AsyncGenerator[bytes, None]:
        if f"ctrl-{gid_a}/1.jpg" in page_path:
            a_page1_started.set()
            await _wait_event(a_page1_release)
            yield b"a1"
            return
        if f"ctrl-{gid_b}/" in page_path:
            b_completed.set()
            yield b"b1"
            return
        yield b"a2"

    try:
        with (
            patch(
                "src.downloader.check_file_status_gallery",
                new_callable=AsyncMock,
                return_value=FileStatus.NOT_FOUND,
            ),
            patch.object(NhentaiClientWithCache, "get_page_image_stream", new=_fake_stream),
            patch.object(pool, "save_cbz", new_callable=AsyncMock),
        ):
            assert await pool.add(gallery_a) == "started"
            await _wait_event(a_page1_started)
            assert await pool.pause(gid_a) is True
            a_page1_release.set()
            await asyncio.sleep(0.05)

            assert await pool.add(gallery_b) == "started"
            task_b = pool._tasks.get(gid_b)
            assert task_b is not None
            await asyncio.wait_for(task_b, timeout=3.0)
            assert b_completed.is_set() is True

            latest_a = await pool.get_latest_status(gid_a)
            assert latest_a is not None
            assert latest_a["status"] == "paused"
            assert latest_a["active"] is True
    finally:
        a_page1_release.set()
        pool._semaphore = original_sem
        pool._image_semaphore = original_img_sem
        shutil.rmtree(dir_a, ignore_errors=True)
        shutil.rmtree(dir_b, ignore_errors=True)


async def test_b07_shutdown_emits_paused_and_does_not_pollute_history() -> None:
    pool = DownloadPool()
    gid = 970204
    gallery = _as_gallery(make_test_gallery(gid, title="B07 Shutdown"))
    started = asyncio.Event()
    events: list[tuple[str, str]] = []

    async def _recorder(event: str, item: DownloadQueueItemDto) -> None:
        if item["seriesId"] == str(gid):
            events.append((event, item["status"]))

    async def _blocking_download(progress_ctx: DownloadProgressWithLock, info: GalleryDetailResponse) -> None:
        del progress_ctx, info
        started.set()
        await asyncio.sleep(30.0)

    pool.register_callback(_recorder)
    try:
        with (
            patch(
                "src.downloader.check_file_status_gallery",
                new_callable=AsyncMock,
                return_value=FileStatus.NOT_FOUND,
            ),
            patch.object(pool, "_download", side_effect=_blocking_download),
        ):
            assert await pool.add(gallery) == "started"
            await _wait_event(started)
            await asyncio.wait_for(pool.shutdown(wait=True), timeout=3.0)

        assert ("paused", "paused") in events
        assert not any(ev == "cancelled" for ev, _ in events)
        assert gid not in pool._history
    finally:
        pool._shutting_down = False


async def test_b09_pause_all_during_queued_callback_pauses_new_job() -> None:
    pool = DownloadPool()
    gid = 970205
    gallery = _as_gallery(make_test_gallery(gid, title="B09 Pause During Queued"))
    download_entered = asyncio.Event()

    async def _pause_on_queued(event: str, item: DownloadQueueItemDto) -> None:
        if event == "queued" and item["seriesId"] == str(gid):
            await pool.pause_all()

    async def _track_download(progress_ctx: DownloadProgressWithLock, info: GalleryDetailResponse) -> None:
        del progress_ctx, info
        download_entered.set()

    pool.register_callback(_pause_on_queued)
    with (
        patch(
            "src.downloader.check_file_status_gallery",
            new_callable=AsyncMock,
            return_value=FileStatus.NOT_FOUND,
        ),
        patch.object(pool, "_download", side_effect=_track_download),
    ):
        result = await asyncio.wait_for(pool.add(gallery), timeout=2.0)

    assert result == "paused"
    latest = await pool.get_latest_status(gid)
    assert latest is not None
    assert latest["active"] is True
    assert latest["status"] == "paused"
    await asyncio.sleep(0.05)
    assert download_entered.is_set() is False


async def test_b10_cancel_during_queued_callback_emits_event_and_records_history() -> None:
    pool = DownloadPool()
    gid = 970206
    gallery = _as_gallery(make_test_gallery(gid, title="B10 Cancel During Queued"))
    events: list[str] = []

    async def _cancel_on_queued(event: str, item: DownloadQueueItemDto) -> None:
        if item["seriesId"] != str(gid):
            return
        events.append(event)
        if event == "queued":
            assert await pool.cancel(gid, wait=True) is True

    pool.register_callback(_cancel_on_queued)
    with (
        patch(
            "src.downloader.check_file_status_gallery",
            new_callable=AsyncMock,
            return_value=FileStatus.NOT_FOUND,
        ),
        patch.object(pool, "_download", new_callable=AsyncMock),
    ):
        result = await asyncio.wait_for(pool.add(gallery), timeout=2.0)

    assert result == "cancelled"
    assert "cancelled" in events
    latest = await pool.get_latest_status(gid)
    assert latest is not None
    assert latest["active"] is False
    assert latest["status"] == "cancelled"


async def test_b20_callback_mutation_does_not_corrupt_history_or_other_callbacks() -> None:
    pool = DownloadPool()
    gid = 970207
    seen_statuses: list[str] = []

    async def _mutating_callback(event: str, item: DownloadQueueItemDto) -> None:
        del event
        item["status"] = "corrupted"
        item["error"] = "mutated"

    async def _observer_callback(event: str, item: DownloadQueueItemDto) -> None:
        del event
        seen_statuses.append(item["status"])

    pool.register_callback(_mutating_callback)
    pool.register_callback(_observer_callback)

    pool._progress[gid] = DownloadProgressWithLock(
        gallery_id=gid,
        gallery_title="B20 Copy Check",
        total_images=1,
        downloaded_images=1,
        status=DownloadStatus.COMPLETED,
    )
    await pool._remove_progress_and_task(gid)

    assert seen_statuses == ["completed"]
    latest = await pool.get_latest_status(gid)
    assert latest is not None
    assert latest["status"] == "completed"
    assert latest["error"] is None


async def test_b21_callbacks_execute_concurrently() -> None:
    pool = DownloadPool()
    both_entered = asyncio.Event()
    entered_count = 0

    async def _barrier_callback(event: str, item: DownloadQueueItemDto) -> None:
        nonlocal entered_count
        del event, item
        entered_count += 1
        if entered_count >= 2:
            both_entered.set()
        await _wait_event(both_entered, timeout=1.0)

    async def _second_barrier_callback(event: str, item: DownloadQueueItemDto) -> None:
        nonlocal entered_count
        del event, item
        entered_count += 1
        if entered_count >= 2:
            both_entered.set()
        await _wait_event(both_entered, timeout=1.0)

    pool.register_callback(_barrier_callback)
    pool.register_callback(_second_barrier_callback)

    item: DownloadQueueItemDto = {
        "seriesId": "970208",
        "title": "B21 Concurrent",
        "status": "completed",
        "totalImages": 1,
        "downloadedImages": 1,
        "failedImages": 0,
        "progressPercentage": 100.0,
        "active": False,
        "error": None,
        "updatedAt": time.time(),
    }
    original_timeout = downloader_module._CALLBACK_TIMEOUT_SECONDS
    downloader_module._CALLBACK_TIMEOUT_SECONDS = 0.5
    try:
        start = time.monotonic()
        await pool._emit_event("completed", item)
        elapsed = time.monotonic() - start
    finally:
        downloader_module._CALLBACK_TIMEOUT_SECONDS = original_timeout

    assert both_entered.is_set() is True
    assert elapsed < 0.4


async def test_b26_speed_bps_freezes_while_paused_and_uses_monotonic_clock() -> None:
    pool = DownloadPool()
    gid = 970209
    progress_ctx = DownloadProgressWithLock(
        gallery_id=gid,
        gallery_title="B26 Speed Freeze",
        total_images=4,
        downloaded_images=2,
        status=DownloadStatus.DOWNLOADING,
        bytes_downloaded=4096,
    )
    mono_now = 100.0
    wall_now = 1700000000.0

    def _fake_mono() -> float:
        return mono_now

    def _fake_wall() -> float:
        return wall_now

    with (
        patch("src.downloader.time.monotonic", side_effect=_fake_mono),
        patch("src.downloader.time.time", side_effect=_fake_wall),
    ):
        async with progress_ctx.context_lock() as progress:
            progress.started_at = wall_now
            progress._started_monotonic = mono_now
        pool._progress[gid] = progress_ctx

        mono_now = 102.0
        wall_now = 1700000002.0
        async with progress_ctx.context_lock() as progress:
            running_speed = progress.speed_bps
        assert running_speed == 2048.0

        assert await pool.pause(gid) is True

        mono_now = 202.0
        wall_now = 1700005000.0
        async with progress_ctx.context_lock() as progress:
            paused_speed = progress.speed_bps
        assert paused_speed == 2048.0

        assert await pool.resume(gid) is True
        mono_now = 204.0
        wall_now = 1700005002.0
        async with progress_ctx.context_lock() as progress:
            resumed_speed = progress.speed_bps
        assert resumed_speed == 1024.0


async def test_b30_stale_refresh_respects_pause_and_backs_off_on_empty() -> None:
    pool = DownloadPool()
    gid = 970210
    progress_ctx = DownloadProgressWithLock(
        gallery_id=gid,
        gallery_title="B30 Stale Pause",
        total_images=1,
        status=DownloadStatus.DOWNLOADING,
    )
    pool._progress[gid] = progress_ctx
    pause_event = asyncio.Event()
    pause_event.set()
    pool._paused_events[gid] = pause_event

    fetch_started = asyncio.Event()
    release_fetch = asyncio.Event()
    refreshed_gallery = _as_gallery(make_test_gallery(gid, title="B30 Stale Pause"))

    async def _slow_get_gallery(target_gid: int, *, bypass_cache: bool = False) -> GalleryDetailResponse | None:
        del target_gid, bypass_cache
        fetch_started.set()
        await _wait_event(release_fetch)
        return refreshed_gallery

    with patch.object(NhentaiClientWithCache, "get_gallery", side_effect=_slow_get_gallery):
        refresh_task = asyncio.create_task(pool._try_refresh_stale_metadata(progress_ctx, gid))
        await _wait_event(fetch_started)
        assert await pool.pause(gid) is True
        release_fetch.set()
        await asyncio.sleep(0.05)

        assert refresh_task.done() is False
        latest = await pool.get_latest_status(gid)
        assert latest is not None
        assert latest["status"] == "paused"

        assert await pool.resume(gid) is True
        result = await asyncio.wait_for(refresh_task, timeout=2.0)
        assert result is not None

    empty_gid = 970211
    empty_ctx = DownloadProgressWithLock(
        gallery_id=empty_gid,
        gallery_title="B30 Empty Backoff",
        total_images=1,
        status=DownloadStatus.DOWNLOADING,
    )
    pool._progress[empty_gid] = empty_ctx
    sleeps: list[float] = []

    async def _record_sleep(delay: float) -> None:
        sleeps.append(delay)

    with (
        patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=None),
        patch("src.downloader.asyncio.sleep", side_effect=_record_sleep),
    ):
        empty_result = await pool._try_refresh_stale_metadata(empty_ctx, empty_gid)

    assert empty_result is None
    assert len(sleeps) >= 2
    assert all(d > 0 for d in sleeps)
