# pyright: reportPrivateUsage=false
from __future__ import annotations

import asyncio
import shutil
import threading
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from src.client.nhentai import NhentaiClient, NhentaiClientWithCache
from src.config import Config
from src.downloader import DownloadPool, DownloadProgress, DownloadProgressWithLock
from src.enums import DownloadStatus, FileStatus
from src.manga import _GalleryScanner, check_file_status_gallery, make_gallery_path
from src.routes.series import delete_series

from .conftest import make_test_gallery

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


async def test_dl01_save_cbz_failure_cleanup() -> None:
    pool = DownloadPool()
    gallery = make_test_gallery(910001)
    progress_ctx = DownloadProgressWithLock(
        gallery_id=910001,
        gallery_title="DL01",
        total_images=1,
        status=DownloadStatus.COMPLETED,
    )
    pool._progress[910001] = progress_ctx
    pool._tasks[910001] = asyncio.current_task()  # type: ignore[assignment]

    with (
        patch.object(pool, "_download", new_callable=AsyncMock),
        patch.object(pool, "save_cbz", new_callable=AsyncMock, side_effect=RuntimeError("disk full")),
    ):
        await pool._download_task(progress_ctx, gallery)  # type: ignore[arg-type]

    assert 910001 not in pool._progress
    assert 910001 not in pool._tasks
    async with progress_ctx.context_lock() as progress:
        assert progress.status == DownloadStatus.FAILED


async def test_dl05_empty_pages_handling() -> None:
    assert not DownloadProgress(gallery_id=1, total_images=0).is_complete

    gallery = make_test_gallery(910005, title="Empty Pages Gallery", pages=[])
    gallery_dir = await make_gallery_path(
        gallery_title={
            "main_title": "Empty Pages Gallery",
            "chapter_number": 1,
            "chapter_title": "",
            "english_title": None,
        },
        gallery_language="english",
    )
    img_dir = gallery_dir / "910005"
    img_dir.mkdir(parents=True, exist_ok=True)

    status = await check_file_status_gallery(gallery)  # type: ignore[arg-type]
    assert status == FileStatus.MISSING

    pool = DownloadPool()
    with patch.object(pool, "save_cbz", new_callable=AsyncMock) as mock_save:
        add_result = await pool.add(gallery)  # type: ignore[arg-type]
        assert add_result == "no_pages"
        mock_save.assert_not_awaited()

    try:
        pool._sync_save_cbz(gallery, gallery_dir, remove_images=False)  # type: ignore[arg-type]
        raise AssertionError("expected empty CBZ save to raise ValueError")
    except ValueError:
        pass
    assert not (gallery_dir / "910005.cbz").exists()


async def test_dl05_distinguishes_no_images_from_language(client: TestClient) -> None:
    pool = DownloadPool()
    gallery = make_test_gallery(910006, title="No Images Archive")
    gallery_dir = await make_gallery_path(
        gallery_title={
            "main_title": "No Images Archive",
            "chapter_number": 1,
            "chapter_title": "",
            "english_title": None,
        },
        gallery_language="english",
    )
    img_dir = gallery_dir / "910006"
    img_dir.mkdir(parents=True, exist_ok=True)
    (img_dir / "readme.txt").write_text("not an image", encoding="utf-8")

    with patch("src.downloader.check_file_status_gallery", new_callable=AsyncMock, return_value=FileStatus.COMPLETED):
        add_result = await pool.add(gallery)  # type: ignore[arg-type]
        assert add_result == "converting", f"expected 'converting', got {add_result!r}"
        task = pool._tasks.get(910006)
        assert task is not None
        await asyncio.gather(task, return_exceptions=True)
        latest = await pool.get_latest_status(910006)
        assert latest is not None
        assert latest["status"] == "failed"
        assert latest["error"] is not None

    with (
        patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery),
        patch.object(DownloadPool, "add", new_callable=AsyncMock, return_value="no_images"),
    ):
        resp = client.post("/api/v1/series/910006/download")
        assert resp.status_code == 422


async def test_dl02_uses_page_info_path() -> None:
    pool = DownloadPool()
    expected_path = "galleries/real-path-999/page_one_hash.webp"
    gallery = make_test_gallery(
        910002,
        title="DL02 Path Test",
        pages=[
            {
                "number": 1,
                "path": expected_path,
                "width": 800,
                "height": 1100,
                "thumbnail": "t.webp",
                "thumbnail_width": 100,
                "thumbnail_height": 150,
            }
        ],
    )
    requested_paths: list[str] = []

    async def fake_stream(page_path: str):
        requested_paths.append(page_path)
        yield b"fake-image-bytes"

    progress_ctx = DownloadProgressWithLock(
        gallery_id=910002,
        gallery_title="DL02 Path Test",
        total_images=1,
        status=DownloadStatus.PENDING,
    )
    pool._progress[910002] = progress_ctx
    try:
        with patch.object(NhentaiClient, "get_page_image_stream", side_effect=fake_stream):
            await pool._download(progress_ctx, gallery)  # type: ignore[arg-type]
    finally:
        await pool._remove_progress_and_task(910002)

    assert requested_paths == [expected_path]


async def test_dl03_add_releases_lock_during_io() -> None:
    pool = DownloadPool()
    gallery_a = make_test_gallery(910003)
    gallery_b = make_test_gallery(910013)
    entered_a = asyncio.Event()
    release_a = asyncio.Event()

    async def fake_status(gallery_info: dict[str, object]) -> FileStatus:
        if gallery_info["id"] == 910003:
            entered_a.set()
            await release_a.wait()
            return FileStatus.CONVERTED
        return FileStatus.CONVERTED

    with patch("src.downloader.check_file_status_gallery", side_effect=fake_status):
        task_a = asyncio.create_task(pool.add(gallery_a))  # type: ignore[arg-type]
        await asyncio.wait_for(entered_a.wait(), timeout=2)
        dup_result = await asyncio.wait_for(pool.add(gallery_a), timeout=2)  # type: ignore[arg-type]
        assert dup_result == "already_downloading"
        other_result = await asyncio.wait_for(pool.add(gallery_b), timeout=2)  # type: ignore[arg-type]
        assert other_result == "already_downloaded"
        release_a.set()
        assert await asyncio.wait_for(task_a, timeout=2) == "already_downloaded"


async def test_api03_cancel_waits_and_delete_coordinates(client: TestClient) -> None:
    pool = DownloadPool()
    gallery = make_test_gallery(910030)
    started = asyncio.Event()
    finished = asyncio.Event()

    async def slow_download(progress_ctx: DownloadProgressWithLock, info: dict[str, object]) -> None:
        started.set()
        try:
            await asyncio.sleep(10)
        finally:
            await asyncio.sleep(0.05)
            finished.set()

    progress_ctx = DownloadProgressWithLock(
        gallery_id=910030,
        gallery_title="Cancel Wait",
        total_images=1,
        status=DownloadStatus.DOWNLOADING,
    )
    pool._progress[910030] = progress_ctx
    task = asyncio.create_task(pool._download_task(progress_ctx, gallery))  # type: ignore[arg-type]
    pool._tasks[910030] = task

    with patch.object(pool, "_download", side_effect=slow_download):
        await asyncio.wait_for(started.wait(), timeout=2)
        cancelled = await asyncio.wait_for(pool.cancel(910030, wait=True), timeout=2)
        assert cancelled is True
        assert finished.is_set()
        assert task.done()
        assert 910030 not in pool._progress

    with (
        patch.object(DownloadPool, "cancel", new_callable=AsyncMock, return_value=True) as mock_cancel,
        patch.object(_GalleryScanner, "get_chapter_file", new_callable=AsyncMock, return_value=None),
        patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery),
    ):
        resp = client.post("/api/v1/series/910030/delete")
        assert resp.status_code == 200
        mock_cancel.assert_awaited_once_with(910030, wait=True)


async def test_api03_cancel_waits_for_save_thread() -> None:
    pool = DownloadPool()
    gallery = make_test_gallery(910031, title="Blocked Save Direct")
    worker_started = threading.Event()
    release_worker = threading.Event()
    worker_finished = threading.Event()

    def blocking_save(info: dict[str, object], gallery_path: Path, remove_images: bool = True) -> None:
        worker_started.set()
        try:
            release_worker.wait(timeout=5)
        finally:
            worker_finished.set()

    async def mark_complete(progress_ctx: DownloadProgressWithLock, info: dict[str, object]) -> None:
        async with progress_ctx.context_lock() as progress:
            progress.status = DownloadStatus.COMPLETED

    progress_ctx = DownloadProgressWithLock(
        gallery_id=910031,
        gallery_title="Blocked Save Direct",
        total_images=1,
        status=DownloadStatus.PENDING,
    )
    with (
        patch.object(pool, "_download", side_effect=mark_complete),
        patch.object(pool, "_sync_save_cbz", side_effect=blocking_save),
    ):
        task = asyncio.create_task(pool._download_task(progress_ctx, gallery))  # type: ignore[arg-type]
        pool._progress[910031] = progress_ctx
        pool._tasks[910031] = task

        assert await asyncio.to_thread(worker_started.wait, 2)
        cancel_task = asyncio.create_task(pool.cancel(910031, wait=True))
        await asyncio.sleep(0.05)
        assert not cancel_task.done(), "cancel returned while _sync_save_cbz worker thread was still blocked"
        assert not worker_finished.is_set()

        release_worker.set()
        await asyncio.wait_for(cancel_task, timeout=2)
        assert worker_finished.is_set()
        assert 910031 not in pool._save_tasks

    conv_gallery = make_test_gallery(910032, title="Blocked Save Convert")
    conv_path = await make_gallery_path(
        gallery_title={
            "main_title": "Blocked Save Convert",
            "chapter_number": 1,
            "chapter_title": "",
            "english_title": None,
        },
        gallery_language="english",
    )
    sentinel_dir = conv_path / "910032"
    sentinel_dir.mkdir(parents=True, exist_ok=True)
    sentinel_file = sentinel_dir / "1.jpg"
    sentinel_file.write_bytes(b"img")

    conv_started = threading.Event()
    conv_release = threading.Event()
    conv_finished = threading.Event()

    def blocking_convert_save(info: dict[str, object], gallery_path: Path, remove_images: bool = True) -> None:
        conv_started.set()
        try:
            conv_release.wait(timeout=5)
        finally:
            conv_finished.set()

    with (
        patch("src.downloader.check_file_status_gallery", new_callable=AsyncMock, return_value=FileStatus.COMPLETED),
        patch.object(pool, "_sync_save_cbz", side_effect=blocking_convert_save),
        patch.object(_GalleryScanner, "get_chapter_file", new_callable=AsyncMock, return_value=None),
        patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=conv_gallery),
    ):
        add_task = asyncio.create_task(pool.add(conv_gallery))  # type: ignore[arg-type]
        assert await asyncio.to_thread(conv_started.wait, 2)

        delete_task = asyncio.create_task(delete_series("910032"))
        await asyncio.sleep(0.05)
        assert not delete_task.done(), "delete_series returned while conversion save thread was still blocked"
        assert sentinel_file.exists(), "delete_series deleted files while conversion save thread was still running"

        conv_release.set()
        await asyncio.wait_for(delete_task, timeout=2)
        add_result = await asyncio.wait_for(add_task, timeout=2)
        assert conv_finished.is_set()
        assert not sentinel_dir.exists()
        assert add_result == "converting"


async def test_dlbug01_error_finalizes_status() -> None:
    pool = DownloadPool()

    gid_partial = 990001
    progress_partial = DownloadProgressWithLock(
        gallery_id=gid_partial,
        gallery_title="DLBUG01 Partial",
        total_images=2,
        status=DownloadStatus.DOWNLOADING,
    )
    pool._progress[gid_partial] = progress_partial
    try:
        await pool._on_download_image_complete(gid_partial)
        await pool._on_download_image_error(gid_partial, RuntimeError("last page failed"))
        async with progress_partial.context_lock() as progress:
            assert progress.downloaded_images == 1
            assert progress.failed_images == 1
            assert progress.status == DownloadStatus.MISSING
    finally:
        await pool._remove_progress_and_task(gid_partial)

    gid_all_fail = 990002
    progress_all_fail = DownloadProgressWithLock(
        gallery_id=gid_all_fail,
        gallery_title="DLBUG01 All Fail",
        total_images=2,
        status=DownloadStatus.DOWNLOADING,
    )
    pool._progress[gid_all_fail] = progress_all_fail
    try:
        await pool._on_download_image_error(gid_all_fail, RuntimeError("page 1 failed"))
        await pool._on_download_image_error(gid_all_fail, RuntimeError("page 2 failed"))
        async with progress_all_fail.context_lock() as progress:
            assert progress.downloaded_images == 0
            assert progress.failed_images == 2
            assert progress.status == DownloadStatus.FAILED
    finally:
        await pool._remove_progress_and_task(gid_all_fail)


async def test_dlbug02_invalid_metadata_marks_failed() -> None:
    pool = DownloadPool()
    gid = 990003
    invalid_gallery = {
        "id": gid,
        "media_id": "m-990003",
        "title": {"english": "", "japanese": None, "pretty": ""},
        "tags": [],
        "pages": [],
    }
    progress_ctx = DownloadProgressWithLock(
        gallery_id=gid,
        gallery_title="",
        total_images=1,
        status=DownloadStatus.PENDING,
    )
    pool._progress[gid] = progress_ctx
    try:
        await pool._download(progress_ctx, invalid_gallery)  # type: ignore[arg-type]
        async with progress_ctx.context_lock() as progress:
            assert progress.status == DownloadStatus.FAILED
    finally:
        await pool._remove_progress_and_task(gid)


async def test_dlbug03_replace_overwrites_existing() -> None:
    pool = DownloadPool()
    gid = 990004
    img_dir = Path(Config.gallery_path) / "english" / "dlbug03" / str(gid)
    img_dir.mkdir(parents=True, exist_ok=True)
    target_path = img_dir / "1.jpg"
    if target_path.exists():
        target_path.unlink()

    async def racing_stream(page_path: str):
        target_path.write_bytes(b"existing-bytes")
        yield b"new-bytes"

    progress_ctx = DownloadProgressWithLock(
        gallery_id=gid,
        gallery_title="DLBUG03 Replace",
        total_images=1,
        status=DownloadStatus.DOWNLOADING,
    )
    pool._progress[gid] = progress_ctx
    try:
        with patch.object(NhentaiClient, "get_page_image_stream", side_effect=racing_stream):
            await pool._download_image("galleries/m/1.jpg", 1, "jpg", target_path, gid)
        async with progress_ctx.context_lock() as progress:
            assert progress.downloaded_images == 1
            assert progress.failed_images == 0
            assert progress.status == DownloadStatus.COMPLETED
        assert target_path.read_bytes() == b"new-bytes"
    finally:
        await pool._remove_progress_and_task(gid)
        shutil.rmtree(img_dir.parent, ignore_errors=True)


async def test_dlbug04_cbz_numeric_entry_order() -> None:
    pool = DownloadPool()
    gid = 990005
    gallery_dir = Path(Config.gallery_path) / "english" / "dlbug04"
    img_dir = gallery_dir / str(gid)
    img_dir.mkdir(parents=True, exist_ok=True)
    for name in ("1.jpg", "2.jpg", "10.jpg"):
        (img_dir / name).write_bytes(f"img-{name}".encode())

    gallery = make_test_gallery(gid)
    try:
        pool._sync_save_cbz(gallery, gallery_dir, remove_images=True)  # type: ignore[arg-type]
        cbz_path = gallery_dir / f"{gid}.cbz"
        with zipfile.ZipFile(cbz_path, "r") as zf:
            names = zf.namelist()
        assert names == ["1.jpg", "2.jpg", "10.jpg", "ComicInfo.xml"]
    finally:
        shutil.rmtree(gallery_dir, ignore_errors=True)


async def test_dlbug05_downloader_uses_cached_client() -> None:
    pool = DownloadPool()
    gid = 990006
    img_dir = Path(Config.gallery_path) / "english" / "dlbug05" / str(gid)
    img_dir.mkdir(parents=True, exist_ok=True)
    target_path = img_dir / "1.jpg"
    captured_self: list[object] = []

    async def spy_stream(self: object, page_path: str):
        captured_self.append(self)
        yield b"streamed-bytes"

    progress_ctx = DownloadProgressWithLock(
        gallery_id=gid,
        gallery_title="DLBUG05 Client",
        total_images=1,
        status=DownloadStatus.DOWNLOADING,
    )
    pool._progress[gid] = progress_ctx
    try:
        with patch.object(NhentaiClient, "get_page_image_stream", autospec=True, side_effect=spy_stream):
            await pool._download_image("galleries/m/1.jpg", 1, "jpg", target_path, gid)
        assert captured_self
        assert isinstance(captured_self[0], NhentaiClientWithCache)
    finally:
        await pool._remove_progress_and_task(gid)
        shutil.rmtree(img_dir.parent, ignore_errors=True)
