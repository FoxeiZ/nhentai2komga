# pyright: reportPrivateUsage=false
from __future__ import annotations

import asyncio
import shutil
import threading
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import httpx
import httpx2
import pytest

from src.app import app
from src.client.nhentai import CdnImageStreamError, NhentaiClient, NhentaiClientWithCache
from src.config import Config
from src.downloader import DownloadPool, DownloadProgressWithLock
from src.enums import DownloadStatus, FileStatus
from src.manga import GalleryScanner, check_file_status_gallery, make_gallery_path
from src.routes.series import delete_series, get_series_thumbnail
from src.utils.maintenance import refresh_stale_offline_metadata

from .conftest import make_test_gallery, write_off_test_cbz

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


async def _wait_event(event: asyncio.Event, timeout: float = 5.0) -> None:
    await asyncio.wait_for(event.wait(), timeout=timeout)


def _parsed_title(main_title: str) -> dict[str, Any]:
    return {
        "main_title": main_title,
        "chapter_number": 1,
        "chapter_title": "",
        "english_title": None,
    }


def _reset_download_pool_state(pool: DownloadPool) -> None:
    pool._shutting_down = False
    pool._progress.clear()
    pool._tasks.clear()
    pool._save_tasks.clear()
    pool._reserved.clear()
    pool._cancelled_reserved.clear()
    pool.clear_history()


@pytest.fixture(autouse=True)
async def _isolate_integrity_state() -> AsyncIterator[None]:
    pool = DownloadPool()
    _reset_download_pool_state(pool)
    GalleryScanner.clear_gallery_dirs()
    try:
        yield
    finally:
        await asyncio.wait_for(pool.shutdown(wait=True), timeout=5.0)
        _reset_download_pool_state(pool)
        GalleryScanner.clear_gallery_dirs()


async def _read_streaming_body(response: Any) -> bytes:
    chunks: list[bytes] = []
    async for chunk in response.body_iterator:
        if isinstance(chunk, str):
            chunks.append(chunk.encode("utf-8"))
        else:
            chunks.append(bytes(chunk))
    return b"".join(chunks)


async def test_new1_unloaded_cbz_truthy_delete_and_thumbnail() -> None:
    gid = 960001
    folder = Path(Config.gallery_path) / "english" / "new1-unloaded"
    cbz_path = folder / f"{gid}.cbz"
    cache_thumb_dir = Path(Config.cache_path) / "thumbnails"
    expected_bytes = b"a" * 120
    write_off_test_cbz(cbz_path, gid, title="New1 Unloaded", images=[("1.jpg", expected_bytes)])

    try:
        await GalleryScanner.scan_gallery_dir("english", "new1-unloaded")
        cbz_file = await GalleryScanner.get_chapter_file(gid)
        assert cbz_file is not None
        assert cbz_file._pages is None
        assert bool(cbz_file) is True

        with patch.object(
            NhentaiClientWithCache,
            "get_cover_path",
            new_callable=AsyncMock,
            side_effect=AssertionError("upstream cover path should not be called"),
        ):
            response = await get_series_thumbnail(str(gid))
            assert response.media_type == "image/jpeg"
            body = await _read_streaming_body(response)
            assert body == expected_bytes

        with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=None):
            result = await delete_series(str(gid))
            assert result == {"message": "deleted"}
        assert not cbz_path.exists()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        for thumb in cache_thumb_dir.glob(f"{gid}.*"):
            thumb.unlink(missing_ok=True)


class _FakeStreamContext:
    def __init__(
        self,
        url: str,
        *,
        fail_after_chunks: bool,
        chunks: list[bytes],
        headers: dict[str, str] | None = None,
    ) -> None:
        self.url = url
        self.status_code = 200
        self.headers = headers or {}
        self._fail_after_chunks = fail_after_chunks
        self._chunks = chunks

    async def __aenter__(self) -> _FakeStreamContext:
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        return None

    async def aiter_bytes(self, chunk_size: int = 8192) -> AsyncIterator[bytes]:
        del chunk_size
        for chunk in self._chunks:
            yield chunk
        if self._fail_after_chunks:
            raise httpx2.ReadError("stream interrupted", request=httpx2.Request("GET", self.url))


async def test_c1_stream_does_not_fail_over_after_yielding_chunks() -> None:
    nh_client = NhentaiClient()
    server1_chunks = [b"\xff\xd8\xff\xe0" + b"a" * 8188, b"b" * 1024]
    cdn_config = {
        "image_servers": ["i1.example.test", "i2.example.test"],
        "thumb_servers": ["t1.example.test", "t2.example.test"],
    }

    page_urls: list[str] = []

    def fake_page_stream(method: str, url: str, **kwargs: Any) -> _FakeStreamContext:
        del method, kwargs
        page_urls.append(url)
        is_first = "i1.example.test" in url
        return _FakeStreamContext(
            url,
            fail_after_chunks=is_first,
            chunks=server1_chunks if is_first else [b"from-server-2"],
        )

    received_page: list[bytes] = []
    with (
        patch.object(nh_client, "get_cdn_config", new_callable=AsyncMock, return_value=cdn_config),
        patch.object(nh_client._client, "stream", side_effect=fake_page_stream),
        pytest.raises(httpx2.ReadError),
    ):
        async for chunk in nh_client.get_page_image_stream("galleries/1/1.jpg"):
            received_page.extend([chunk])

    assert received_page == server1_chunks
    assert len(page_urls) == 1
    assert "i1.example.test" in page_urls[0]

    thumb_urls: list[str] = []

    def fake_thumb_stream(method: str, url: str, **kwargs: Any) -> _FakeStreamContext:
        del method, kwargs
        thumb_urls.append(url)
        is_first = "t1.example.test" in url
        return _FakeStreamContext(
            url,
            fail_after_chunks=is_first,
            chunks=server1_chunks if is_first else [b"from-thumb-server-2"],
        )

    received_thumb: list[bytes] = []
    with (
        patch.object(nh_client, "get_cdn_config", new_callable=AsyncMock, return_value=cdn_config),
        patch.object(nh_client._client, "stream", side_effect=fake_thumb_stream),
        pytest.raises(httpx2.ReadError),
    ):
        async for chunk in nh_client.get_thumbnail_image_stream("galleries/1/cover.jpg"):
            received_thumb.extend([chunk])

    assert received_thumb == server1_chunks
    assert len(thumb_urls) == 1
    assert "t1.example.test" in thumb_urls[0]


async def test_h1a_cancel_reserved_gallery_stops_add() -> None:
    pool = DownloadPool()
    gid = 960002
    gallery = make_test_gallery(gid, title="H1a Reserve Cancel")
    entered_check = asyncio.Event()
    release_check = asyncio.Event()

    async def slow_status(gallery_info: dict[str, object]) -> FileStatus:
        del gallery_info
        entered_check.set()
        await _wait_event(release_check)
        return FileStatus.NOT_FOUND

    with (
        patch("src.downloader.check_file_status_gallery", side_effect=slow_status),
        patch.object(pool, "_download", new_callable=AsyncMock) as mock_download,
    ):
        add_task = asyncio.create_task(pool.add(gallery))  # type: ignore[arg-type]
        await _wait_event(entered_check)
        assert gid in pool._reserved

        cancelled = await asyncio.wait_for(pool.cancel(gid), timeout=5.0)
        assert cancelled is True

        release_check.set()
        result = await asyncio.wait_for(add_task, timeout=5.0)
        assert result == "cancelled"
        mock_download.assert_not_awaited()

    assert gid not in pool._progress
    assert gid not in pool._tasks
    assert gid not in pool._reserved
    assert gid not in pool._cancelled_reserved


async def test_h1b_delete_series_holds_reservation() -> None:
    pool = DownloadPool()
    gid = 960003
    gallery = make_test_gallery(gid, title="H1b Delete Reserve")
    folder = Path(Config.gallery_path) / "english" / "h1b-delete"
    cbz_path = folder / f"{gid}.cbz"
    write_off_test_cbz(cbz_path, gid, title="H1b Delete Reserve")
    entered_fetch = asyncio.Event()
    release_fetch = asyncio.Event()

    async def slow_get_gallery(gallery_id: int, *, bypass_cache: bool = False) -> dict[str, object]:
        del bypass_cache
        assert gallery_id == gid
        entered_fetch.set()
        await _wait_event(release_fetch)
        return gallery

    try:
        await GalleryScanner.scan_gallery_dir("english", "h1b-delete")
        with patch.object(NhentaiClientWithCache, "get_gallery", side_effect=slow_get_gallery):
            delete_task = asyncio.create_task(delete_series(str(gid)))
            await _wait_event(entered_fetch)

            add_result = await asyncio.wait_for(pool.add(gallery), timeout=5.0)  # type: ignore[arg-type]
            assert add_result == "already_downloading"

            release_fetch.set()
            response = await asyncio.wait_for(delete_task, timeout=5.0)
            assert response == {"message": "deleted"}
        assert not cbz_path.exists()
    finally:
        shutil.rmtree(folder, ignore_errors=True)


async def test_h1c_redownload_series_holds_single_reservation() -> None:
    pool = DownloadPool()
    gid = 960004
    gallery = make_test_gallery(gid, title="H1c Redownload Reserve")
    folder = Path(Config.gallery_path) / "english" / "h1c-redownload"
    cbz_path = folder / f"{gid}.cbz"
    write_off_test_cbz(cbz_path, gid, title="H1c Redownload Reserve")
    entered_gap = asyncio.Event()
    release_gap = asyncio.Event()
    call_count = 0

    async def staged_get_gallery(gallery_id: int, *, bypass_cache: bool = False) -> dict[str, object]:
        nonlocal call_count
        del bypass_cache
        assert gallery_id == gid
        call_count += 1
        if call_count == 2:
            entered_gap.set()
            await _wait_event(release_gap)
        return gallery

    async def fake_download(progress_ctx: DownloadProgressWithLock, info: dict[str, object]) -> None:
        del info
        async with progress_ctx.context_lock() as progress:
            progress.status = DownloadStatus.CANCELLED

    try:
        await GalleryScanner.scan_gallery_dir("english", "h1c-redownload")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as async_client:
            with (
                patch.object(NhentaiClientWithCache, "get_gallery", side_effect=staged_get_gallery),
                patch.object(pool, "_download", side_effect=fake_download),
                patch(
                    "src.downloader.check_file_status_gallery",
                    new_callable=AsyncMock,
                    return_value=FileStatus.NOT_FOUND,
                ),
            ):
                req_task = asyncio.create_task(async_client.post(f"/api/v1/series/{gid}/redownload"))
                await _wait_event(entered_gap)

                concurrent_result = await asyncio.wait_for(pool.add(gallery), timeout=5.0)  # type: ignore[arg-type]
                assert concurrent_result == "already_downloading"

                release_gap.set()
                resp = await asyncio.wait_for(req_task, timeout=5.0)
                assert resp.status_code == 200
                payload = resp.json()
                assert payload["status"] == "started"
        await asyncio.wait_for(pool.cancel(gid, wait=True), timeout=5.0)
    finally:
        await asyncio.wait_for(pool.cancel(gid, wait=True), timeout=5.0)
        shutil.rmtree(folder, ignore_errors=True)


async def test_h2_cancel_download_image_cleans_tmp_without_error_count() -> None:
    pool = DownloadPool()
    gid = 960005
    img_dir = Path(Config.gallery_path) / "english" / "h2-cancel-tmp" / str(gid)
    img_dir.mkdir(parents=True, exist_ok=True)
    target_path = img_dir / "1.jpg"
    tmp_path = target_path.with_suffix(".jpg.tmp")
    chunk_written = asyncio.Event()

    async def slow_stream(page_path: str) -> AsyncIterator[bytes]:
        del page_path
        yield b"partial-image-bytes"
        chunk_written.set()
        await asyncio.sleep(10)

    progress_ctx = DownloadProgressWithLock(
        gallery_id=gid,
        gallery_title="H2 Cancel Tmp",
        total_images=1,
        status=DownloadStatus.DOWNLOADING,
    )
    pool._progress[gid] = progress_ctx
    try:
        with patch.object(NhentaiClient, "get_page_image_stream", side_effect=slow_stream):
            dl_task = asyncio.create_task(pool._download_image("galleries/h2/1.jpg", 1, "jpg", target_path, gid))
            await _wait_event(chunk_written)
            assert tmp_path.exists()

            dl_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(dl_task, timeout=5.0)

        assert not tmp_path.exists()
        assert not target_path.exists()
        async with progress_ctx.context_lock() as progress:
            assert progress.failed_images == 0
            assert progress.downloaded_images == 0
    finally:
        await pool._remove_progress_and_task(gid)
        shutil.rmtree(img_dir.parent, ignore_errors=True)


async def test_h3_cancel_during_save_cbz_indexes_and_marks_completed() -> None:
    pool = DownloadPool()
    gid = 960006
    title = "H3 Cancel Save"
    gallery = make_test_gallery(gid, title=title)
    gallery_dir = await make_gallery_path(gallery_title=_parsed_title(title), gallery_language="english")  # type: ignore[arg-type]
    img_dir = gallery_dir / str(gid)
    img_dir.mkdir(parents=True, exist_ok=True)
    (img_dir / "1.jpg").write_bytes(b"real-page-bytes")

    save_started = threading.Event()
    release_save = threading.Event()
    original_sync_save = pool._sync_save_cbz

    def blocking_real_save(info: Any, target_gallery_path: Path, remove_images: bool = True) -> None:
        save_started.set()
        release_save.wait(timeout=5.0)
        original_sync_save(info, target_gallery_path, remove_images=remove_images)

    try:
        with (
            patch(
                "src.downloader.check_file_status_gallery",
                new_callable=AsyncMock,
                return_value=FileStatus.COMPLETED,
            ),
            patch.object(pool, "_sync_save_cbz", side_effect=blocking_real_save),
        ):
            add_task = asyncio.create_task(pool.add(gallery))  # type: ignore[arg-type]
            assert await asyncio.to_thread(save_started.wait, 5.0)

            cancel_task = asyncio.create_task(pool.cancel(gid, wait=True))
            await asyncio.sleep(0.05)
            assert not cancel_task.done()

            release_save.set()
            assert await asyncio.wait_for(cancel_task, timeout=5.0) is True
            add_result = await asyncio.wait_for(add_task, timeout=5.0)
            assert add_result == "converting"

        assert (gallery_dir / f"{gid}.cbz").exists()
        indexed = await GalleryScanner.get_chapter_file(gid)
        assert indexed is not None

        items, _, _ = await pool.list_progress(include_history=True)
        entry = next((item for item in items if item["seriesId"] == str(gid)), None)
        assert entry is not None
        assert entry["status"] == "completed"
    finally:
        shutil.rmtree(gallery_dir, ignore_errors=True)


async def test_h7_refresh_stale_offline_metadata_reserves_and_skips_active() -> None:
    pool = DownloadPool()
    stale_gid = 960007
    active_gid = 960008
    folder = Path(Config.gallery_path) / "english" / "h7-refresh"
    stale_cbz = folder / f"{stale_gid}.cbz"
    active_cbz = folder / f"{active_gid}.cbz"
    write_off_test_cbz(stale_cbz, stale_gid, title="H7 Old Title")
    write_off_test_cbz(active_cbz, active_gid, title="H7 Active Title")

    fresh_gallery = make_test_gallery(stale_gid, title="H7 Fresh Title")
    entered_fetch = asyncio.Event()
    release_fetch = asyncio.Event()
    fetched_ids: list[int] = []

    async def fake_get_gallery(gallery_id: int, *, bypass_cache: bool = False) -> dict[str, object]:
        assert bypass_cache is True
        fetched_ids.append(gallery_id)
        if gallery_id == stale_gid:
            entered_fetch.set()
            await _wait_event(release_fetch)
            return fresh_gallery
        raise AssertionError(f"unexpected fetch for gallery {gallery_id}")

    try:
        await GalleryScanner.scan_gallery_dir("english", "h7-refresh")
        async with pool.reserve(active_gid) as active_reserved:
            assert active_reserved is True
            with patch.object(NhentaiClientWithCache, "get_gallery", side_effect=fake_get_gallery):
                refresh_task = asyncio.create_task(
                    refresh_stale_offline_metadata(max_age_seconds=0, limit=10, delay_seconds=0.0)
                )
                await _wait_event(entered_fetch)

                async with pool.reserve(stale_gid) as concurrent_reserved:
                    assert concurrent_reserved is False

                release_fetch.set()
                summary = await asyncio.wait_for(refresh_task, timeout=5.0)

        assert summary["refreshed"] == 1
        assert summary["skippedActive"] == 1
        assert summary["failed"] == 0
        assert summary["refreshedIds"] == [str(stale_gid)]
        assert fetched_ids == [stale_gid]

        cbz_file = await GalleryScanner.get_chapter_file(stale_gid)
        assert cbz_file is not None
        info = await cbz_file.get_info()
        assert info.get("title") == "H7 Fresh Title"
    finally:
        shutil.rmtree(folder, ignore_errors=True)


async def test_h8_gallery_scanner_lock_serialization_without_deadlock() -> None:
    gid = 960009
    folder = Path(Config.gallery_path) / "english" / "h8-scanner-lock"
    cbz_path = folder / f"{gid}.cbz"
    write_off_test_cbz(cbz_path, gid, title="H8 Lock Test")

    try:
        await GalleryScanner._scan_lock.acquire()
        try:
            scan_task = asyncio.create_task(GalleryScanner.scan_gallery_dir("english", "h8-scanner-lock"))
            await asyncio.sleep(0.05)
            assert not scan_task.done()

            await asyncio.wait_for(GalleryScanner._scan_unlocked(Path(Config.gallery_path)), timeout=5.0)
            assert not scan_task.done()
        finally:
            GalleryScanner._scan_lock.release()

        await asyncio.wait_for(scan_task, timeout=5.0)
        await asyncio.wait_for(GalleryScanner.refresh_cbz_dir(cbz_path), timeout=5.0)
        assert await GalleryScanner.get_chapter_file(gid) is not None
    finally:
        shutil.rmtree(folder, ignore_errors=True)


async def test_m1_sync_save_cbz_atomic_tmp_and_stray_subdir() -> None:
    pool = DownloadPool()
    gid = 960010
    gallery_dir = Path(Config.gallery_path) / "english" / "m1-atomic-cbz"
    img_dir = gallery_dir / str(gid)
    stray_dir = img_dir / "nested"
    stray_dir.mkdir(parents=True, exist_ok=True)
    (img_dir / "1.jpg").write_bytes(b"page-one")
    (stray_dir / "junk.txt").write_text("stray", encoding="utf-8")

    cbz_path = gallery_dir / f"{gid}.cbz"
    tmp_path = cbz_path.with_suffix(".cbz.tmp")
    replace_calls: list[tuple[Path, Path]] = []
    original_replace = Path.replace

    def spy_replace(self: Path, target: Path | str) -> Path:
        replace_calls.append((self, Path(target)))
        return original_replace(self, target)

    gallery = make_test_gallery(gid, title="M1 Atomic Save")
    try:
        with patch.object(Path, "replace", autospec=True, side_effect=spy_replace):
            pool._sync_save_cbz(gallery, gallery_dir, remove_images=True)  # type: ignore[arg-type]

        assert (tmp_path, cbz_path) in replace_calls
        assert cbz_path.exists()
        assert not tmp_path.exists()
        assert not (img_dir / "1.jpg").exists()
        assert (stray_dir / "junk.txt").exists()
        with zipfile.ZipFile(cbz_path, "r") as zf:
            assert zf.namelist() == ["1.jpg", "ComicInfo.xml"]
    finally:
        shutil.rmtree(gallery_dir, ignore_errors=True)


async def test_m3_shutdown_sets_flag_and_preserves_history() -> None:
    pool = DownloadPool()
    gid = 960011
    other_gid = 960012
    gallery = make_test_gallery(gid, title="M3 Shutdown Task")
    other_gallery = make_test_gallery(other_gid, title="M3 Rejected Task")
    started = asyncio.Event()

    async def slow_download(progress_ctx: DownloadProgressWithLock, info: dict[str, object]) -> None:
        del progress_ctx, info
        started.set()
        await asyncio.sleep(10)

    try:
        with (
            patch(
                "src.downloader.check_file_status_gallery",
                new_callable=AsyncMock,
                return_value=FileStatus.NOT_FOUND,
            ),
            patch.object(pool, "_download", side_effect=slow_download),
        ):
            assert await asyncio.wait_for(pool.add(gallery), timeout=5.0) == "started"  # type: ignore[arg-type]
            await _wait_event(started)

            await asyncio.wait_for(pool.shutdown(wait=True), timeout=5.0)
            assert pool._shutting_down is True

            rejected = await asyncio.wait_for(pool.add(other_gallery), timeout=5.0)  # type: ignore[arg-type]
            assert rejected == "cancelled"

            items, active_count, history_count = await pool.list_progress(include_history=True)
            assert active_count == 0
            assert history_count >= 1
            entry = next((item for item in items if item["seriesId"] == str(gid)), None)
            assert entry is not None
            assert entry["status"] == "cancelled"
            assert entry["active"] is False
    finally:
        pool._shutting_down = False


async def test_m4_remove_progress_and_task_atomic_with_list_progress() -> None:
    pool = DownloadPool()
    gid = 960013
    progress_ctx = DownloadProgressWithLock(
        gallery_id=gid,
        gallery_title="M4 Atomic History",
        total_images=1,
        status=DownloadStatus.DOWNLOADING,
    )
    pool._progress[gid] = progress_ctx
    entered_context_lock = asyncio.Event()
    release_context_lock = asyncio.Event()
    original_context_lock = progress_ctx.context_lock

    @asynccontextmanager
    async def blocking_context_lock() -> AsyncIterator[Any]:
        entered_context_lock.set()
        await _wait_event(release_context_lock)
        async with original_context_lock() as progress:
            yield progress

    remove_task: asyncio.Task[None] | None = None
    list_task: asyncio.Task[tuple[list[Any], int, int]] | None = None
    with patch.object(progress_ctx, "context_lock", side_effect=blocking_context_lock):
        try:
            remove_task = asyncio.create_task(pool._remove_progress_and_task(gid))
            await _wait_event(entered_context_lock)

            list_task = asyncio.create_task(pool.list_progress(include_history=True))
            await asyncio.sleep(0.05)
            assert not list_task.done()
        finally:
            release_context_lock.set()

        await asyncio.wait_for(remove_task, timeout=5.0)
        items, active_count, history_count = await asyncio.wait_for(list_task, timeout=5.0)
    assert active_count == 0
    assert history_count >= 1
    entry = next((item for item in items if item["seriesId"] == str(gid)), None)
    assert entry is not None
    assert entry["active"] is False


async def test_m6_zero_byte_files_rejected_and_cache_copy_atomic() -> None:
    pool = DownloadPool()
    gid = 960014
    title = "M6 Zero Byte"
    gallery = make_test_gallery(
        gid,
        title=title,
        pages=[
            {
                "number": 1,
                "path": f"galleries/m6-{gid}/1.jpg",
                "width": 800,
                "height": 1100,
                "thumbnail": f"galleries/m6-{gid}/1t.jpg",
                "thumbnail_width": 100,
                "thumbnail_height": 150,
            }
        ],
    )
    gallery_dir = await make_gallery_path(gallery_title=_parsed_title(title), gallery_language="english")  # type: ignore[arg-type]
    img_dir = gallery_dir / str(gid)
    img_dir.mkdir(parents=True, exist_ok=True)
    target_path = img_dir / "1.jpg"
    target_path.write_bytes(b"")

    cache_dir = Path(Config.cache_path) / "galleries" / str(gid)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / "1.jpg"
    cache_file.write_bytes(b"")

    progress_ctx = DownloadProgressWithLock(
        gallery_id=gid,
        gallery_title=title,
        total_images=1,
        status=DownloadStatus.DOWNLOADING,
    )
    pool._progress[gid] = progress_ctx
    stream_calls = 0

    async def fake_stream(page_path: str) -> AsyncIterator[bytes]:
        nonlocal stream_calls
        del page_path
        stream_calls += 1
        yield b"fresh-bytes"

    try:
        assert await check_file_status_gallery(gallery) == FileStatus.MISSING  # type: ignore[arg-type]

        with patch.object(NhentaiClient, "get_page_image_stream", side_effect=fake_stream):
            await pool._download_image(f"galleries/m6-{gid}/1.jpg", 1, "jpg", target_path, gid)

        assert stream_calls == 1
        assert target_path.read_bytes() == b"fresh-bytes"
        async with progress_ctx.context_lock() as progress:
            assert progress.downloaded_images == 1
            assert progress.failed_images == 0

        cache_file.write_bytes(b"cached-valid-bytes")
        target_path.unlink(missing_ok=True)
        replace_calls: list[tuple[Path, Path]] = []
        original_replace = Path.replace

        def spy_replace(self: Path, target: Path | str) -> Path:
            replace_calls.append((self, Path(target)))
            return original_replace(self, target)

        with (
            patch.object(
                NhentaiClient,
                "get_page_image_stream",
                side_effect=AssertionError("stream should not run when valid cache exists"),
            ),
            patch.object(Path, "replace", autospec=True, side_effect=spy_replace),
        ):
            await pool._download_image(f"galleries/m6-{gid}/1.jpg", 1, "jpg", target_path, gid)

        assert target_path.read_bytes() == b"cached-valid-bytes"
        assert (target_path.with_suffix(".jpg.tmp"), target_path) in replace_calls
    finally:
        await pool._remove_progress_and_task(gid)
        shutil.rmtree(gallery_dir, ignore_errors=True)
        shutil.rmtree(cache_dir, ignore_errors=True)


async def test_b06_stream_rejects_html_200_and_checks_magic_bytes() -> None:
    nh_client = NhentaiClient()
    cdn_config = {"image_servers": ["i1.example.test"], "thumb_servers": ["t1.example.test"]}
    valid_jpeg = b"\xff\xd8\xff\xe0" + b"x" * 20
    valid_png = b"\x89PNG\r\n\x1a\n" + b"x" * 20
    valid_gif = b"GIF89a" + b"x" * 20
    valid_webp = b"RIFF\x24\x00\x00\x00WEBP" + b"x" * 20
    valid_avif = b"\x00\x00\x00\x1cftypavif" + b"x" * 20

    def make_client(status: int, content: bytes, headers: dict[str, str] | None = None) -> httpx2.AsyncClient:
        def handler(request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(status, content=content, headers=headers or {}, request=request)

        return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))

    with patch.object(nh_client, "get_cdn_config", new_callable=AsyncMock, return_value=cdn_config):
        for headers, body in (
            ({"Content-Type": "text/html; charset=utf-8"}, b"<!DOCTYPE html><html>blocked</html>"),
            ({"Content-Type": "application/json"}, b'{"error":"denied"}'),
            ({}, b"<!DOCTYPE html><html>no header</html>"),
            ({"Content-Type": "image/jpeg"}, b"not-actually-a-jpeg-payload"),
        ):
            fake_http = make_client(200, body, headers)
            try:
                with (
                    patch.object(nh_client, "_client", fake_http),
                    pytest.raises(CdnImageStreamError) as exc_info,
                ):
                    async for _ in nh_client.get_page_image_stream("galleries/1/1.jpg"):
                        pass
                assert exc_info.value.is_transient is True
            finally:
                await fake_http.aclose()

        fake_thumb_html = make_client(200, b"<html>challenge</html>", {"Content-Type": "text/html"})
        try:
            with (
                patch.object(nh_client, "_client", fake_thumb_html),
                pytest.raises(CdnImageStreamError),
            ):
                async for _ in nh_client.get_thumbnail_image_stream("galleries/1/cover.jpg"):
                    pass
        finally:
            await fake_thumb_html.aclose()

        for headers, body in (
            ({"Content-Type": "application/octet-stream"}, valid_jpeg),
            ({}, valid_png),
            ({"Content-Type": "image/gif"}, valid_gif),
            ({"Content-Type": "image/webp"}, valid_webp),
            ({"Content-Type": "image/avif"}, valid_avif),
        ):
            fake_ok = make_client(200, body, headers)
            try:
                with patch.object(nh_client, "_client", fake_ok):
                    received = b"".join([c async for c in nh_client.get_page_image_stream("galleries/1/1.jpg")])
                assert received == body
            finally:
                await fake_ok.aclose()


async def test_b17_page_and_thumb_cache_use_unique_tmp_paths() -> None:
    client = NhentaiClientWithCache()
    gid = 961017
    valid_jpeg = b"\xff\xd8\xff\xe0" + b"a" * 32
    valid_jpeg_two = b"\xff\xd8\xff\xe0" + b"b" * 32
    first_chunk_sent = asyncio.Event()
    release_first = asyncio.Event()
    call_idx = 0

    async def slow_page_stream(self: NhentaiClient, page_path: str) -> AsyncIterator[bytes]:
        nonlocal call_idx
        del self, page_path
        call_idx += 1
        my_idx = call_idx
        if my_idx == 1:
            yield valid_jpeg[:16]
            first_chunk_sent.set()
            await _wait_event(release_first)
            yield valid_jpeg[16:]
            return
        yield valid_jpeg_two

    cache_dir = Path(Config.cache_path) / "galleries" / str(gid)
    try:
        await client._kv.remove(f"image_{gid}_page_1", type="image")
        await client._kv.remove(str(gid), type="thumbnail")

        with patch.object(NhentaiClient, "get_page_image_stream", new=slow_page_stream):
            task_one = asyncio.create_task(
                _collect_bytes(client.get_page_image_cache(1, str(gid), f"galleries/{gid}/1.jpg"))
            )
            await _wait_event(first_chunk_sent)
            task_two = asyncio.create_task(
                _collect_bytes(client.get_page_image_cache(1, str(gid), f"galleries/{gid}/1.jpg"))
            )
            data_two = await asyncio.wait_for(task_two, timeout=5.0)
            release_first.set()
            data_one = await asyncio.wait_for(task_one, timeout=5.0)

        assert data_one == valid_jpeg
        assert data_two == valid_jpeg_two
        assert (cache_dir / "1.jpg").read_bytes() in (valid_jpeg, valid_jpeg_two)
        assert list(cache_dir.glob("*.tmp")) == []

        call_idx = 0
        first_chunk_sent.clear()
        release_first.clear()
        with patch.object(NhentaiClient, "get_thumbnail_image_stream", new=slow_page_stream):
            t_one = asyncio.create_task(
                _collect_bytes(client.get_thumbnail_image_cache(str(gid), f"galleries/{gid}/cover.jpg"))
            )
            await _wait_event(first_chunk_sent)
            t_two = asyncio.create_task(
                _collect_bytes(client.get_thumbnail_image_cache(str(gid), f"galleries/{gid}/cover.jpg"))
            )
            thumb_two = await asyncio.wait_for(t_two, timeout=5.0)
            release_first.set()
            thumb_one = await asyncio.wait_for(t_one, timeout=5.0)

        assert thumb_one == valid_jpeg
        assert thumb_two == valid_jpeg_two
        assert list(cache_dir.glob("*.tmp")) == []
    finally:
        release_first.set()
        await client._kv.remove(f"image_{gid}_page_1", type="image")
        await client._kv.remove(str(gid), type="thumbnail")
        shutil.rmtree(cache_dir, ignore_errors=True)


async def _collect_bytes(stream: AsyncIterator[bytes]) -> bytes:
    return b"".join([chunk async for chunk in stream])


def test_b12_sync_save_cbz_missing_gallery_path_raises() -> None:
    pool = DownloadPool()
    gid = 961012
    info = make_test_gallery(gid, title="B12 Missing Path")
    missing_path = Path(Config.gallery_path) / "english" / f"nonexistent-{gid}"
    with pytest.raises(FileNotFoundError):
        pool._sync_save_cbz(info, missing_path, remove_images=True)


def test_b13_sync_save_cbz_cleans_img_dir_when_cbz_exists() -> None:
    pool = DownloadPool()
    gid = 961013
    info = make_test_gallery(gid, title="B13 Orphan Dir")
    gallery_dir = Path(Config.gallery_path) / "english" / f"b13-orphan-{gid}"
    img_dir = gallery_dir / str(gid)
    cbz_path = gallery_dir / f"{gid}.cbz"
    img_dir.mkdir(parents=True, exist_ok=True)
    (img_dir / "1.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"x" * 16)
    cbz_path.write_bytes(b"existing-cbz")
    try:
        pool._sync_save_cbz(info, gallery_dir, remove_images=True)
        assert not img_dir.exists()
        assert cbz_path.exists()

        img_dir.mkdir(parents=True, exist_ok=True)
        (img_dir / "1.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"x" * 16)
        pool._sync_save_cbz(info, gallery_dir, remove_images=False)
        assert img_dir.exists()
    finally:
        shutil.rmtree(gallery_dir, ignore_errors=True)


async def test_b15_add_empty_title_returns_invalid_title() -> None:
    pool = DownloadPool()
    _reset_download_pool_state(pool)
    gid = 961015
    info = make_test_gallery(gid, title="!!!???")
    info["title"] = {"english": "!!!???", "japanese": "!!!???", "pretty": "!!!???"}
    with patch("src.downloader._resolve_gallery_title", return_value=(_parsed_title("!!!???"), False)):
        result = await pool.add(info)
    assert result == "invalid_title"


async def test_b16_duplicate_page_numbers_do_not_collide() -> None:
    pool = DownloadPool()
    _reset_download_pool_state(pool)
    gid = 961016
    info = make_test_gallery(gid, title=f"B16 Dup Pages {gid}")
    info["num_pages"] = 2
    info["pages"] = [
        {"number": 1, "path": f"galleries/{gid}/1a.jpg", "width": 100, "height": 100},
        {"number": 1, "path": f"galleries/{gid}/1b.jpg", "width": 100, "height": 100},
    ]

    async def fake_stream(page_path: str) -> AsyncIterator[bytes]:
        marker = b"A" if "1a" in page_path else b"B"
        yield b"\xff\xd8\xff\xe0" + marker * 16

    gallery_dir = Path(Config.gallery_path) / "english" / "b16 dup pages"
    try:
        with patch.object(NhentaiClientWithCache, "get_page_image_stream", side_effect=fake_stream):
            status = await pool.add(info)
            assert status == "started"
            task = pool._tasks.get(gid)
            assert task is not None
            await asyncio.wait_for(task, timeout=10.0)

        cbz_path = gallery_dir / f"{gid}.cbz"
        assert cbz_path.is_file()
        with zipfile.ZipFile(cbz_path, "r") as zf:
            img_names = sorted(name for name in zf.namelist() if name != "ComicInfo.xml")
        assert len(img_names) == 2
    finally:
        await pool._remove_progress_and_task(gid)
        pool.clear_history()
        shutil.rmtree(gallery_dir, ignore_errors=True)


async def test_b18_query_string_stripped_before_extension() -> None:
    pool = DownloadPool()
    _reset_download_pool_state(pool)
    gid = 961018
    info = make_test_gallery(gid, title=f"B18 Query Ext {gid}")
    info["num_pages"] = 1
    info["pages"] = [{"number": 1, "path": f"galleries/{gid}/1.jpg?token=abc&v=1", "width": 100, "height": 100}]
    valid_jpeg = b"\xff\xd8\xff\xe0" + b"q" * 20

    async def fake_stream(page_path: str) -> AsyncIterator[bytes]:
        del page_path
        yield valid_jpeg

    gallery_dir = Path(Config.gallery_path) / "english" / "b18 query ext"
    cache_dir = Path(Config.cache_path) / "galleries" / str(gid)
    client = NhentaiClientWithCache()
    try:
        with patch.object(NhentaiClientWithCache, "get_page_image_stream", side_effect=fake_stream):
            assert await pool.add(info) == "started"
            task = pool._tasks.get(gid)
            assert task is not None
            await asyncio.wait_for(task, timeout=10.0)

        cbz_path = gallery_dir / f"{gid}.cbz"
        assert cbz_path.is_file()
        with zipfile.ZipFile(cbz_path, "r") as zf:
            assert "1.jpg" in zf.namelist()

        await client._kv.remove(f"image_{gid}_page_1", type="image")
        await client._kv.remove(str(gid), type="thumbnail")
        with (
            patch.object(NhentaiClient, "get_page_image_stream", side_effect=fake_stream),
            patch.object(NhentaiClient, "get_thumbnail_image_stream", side_effect=fake_stream),
        ):
            assert await _collect_bytes(client.get_page_image_cache(1, str(gid), f"galleries/{gid}/1.jpg?token=abc"))
            assert await _collect_bytes(client.get_thumbnail_image_cache(str(gid), f"galleries/{gid}/cover.webp?v=2"))
        assert (cache_dir / "1.jpg").is_file()
        assert (cache_dir / "cover.webp").is_file()
    finally:
        await pool._remove_progress_and_task(gid)
        pool.clear_history()
        await client._kv.remove(f"image_{gid}_page_1", type="image")
        await client._kv.remove(str(gid), type="thumbnail")
        shutil.rmtree(gallery_dir, ignore_errors=True)
        shutil.rmtree(cache_dir, ignore_errors=True)


async def test_b31_windows_reserved_name_and_long_title_sanitized() -> None:
    for reserved in ("CON", "aux", "nul", "COM1", "lpt9"):
        path = await make_gallery_path(gallery_title=_parsed_title(reserved), gallery_language="english")
        assert path.name.lower() != reserved.lower()

    long_ascii = "a" * 300
    long_path = await make_gallery_path(gallery_title=_parsed_title(long_ascii), gallery_language="english")
    assert len(long_path.name.encode("utf-8")) <= 240

    long_cjk = "漢" * 120
    cjk_path = await make_gallery_path(gallery_title=_parsed_title(long_cjk), gallery_language="english")
    assert len(cjk_path.name.encode("utf-8")) <= 240


def test_b32_sync_save_cbz_skips_zero_byte_and_non_numeric_images() -> None:
    pool = DownloadPool()
    gid = 961032
    info = make_test_gallery(gid, title="B32 Filter Images")
    gallery_dir = Path(Config.gallery_path) / "english" / f"b32-filter-{gid}"
    img_dir = gallery_dir / str(gid)
    img_dir.mkdir(parents=True, exist_ok=True)
    (img_dir / "1.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"x" * 16)
    (img_dir / "2.jpg").write_bytes(b"")
    (img_dir / "cover.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"y" * 16)
    try:
        pool._sync_save_cbz(info, gallery_dir, remove_images=True)
        cbz_path = gallery_dir / f"{gid}.cbz"
        with zipfile.ZipFile(cbz_path, "r") as zf:
            names = sorted(name for name in zf.namelist() if name != "ComicInfo.xml")
        assert names == ["1.jpg"]
    finally:
        shutil.rmtree(gallery_dir, ignore_errors=True)


async def test_b33_stale_refresh_extension_change_prunes_old_pages() -> None:
    pool = DownloadPool()
    _reset_download_pool_state(pool)
    gid = 961033
    old_info = make_test_gallery(gid, title=f"B33 Refresh Ext {gid}")
    old_info["num_pages"] = 2
    old_info["pages"] = [
        {"number": 1, "path": f"galleries/{gid}/1.jpg", "width": 100, "height": 100},
        {"number": 2, "path": f"galleries/{gid}/2.jpg", "width": 100, "height": 100},
    ]
    new_info = make_test_gallery(gid, title=f"B33 Refresh Ext {gid}")
    new_info["num_pages"] = 2
    new_info["pages"] = [
        {"number": 1, "path": f"galleries/{gid}/1.png", "width": 100, "height": 100},
        {"number": 2, "path": f"galleries/{gid}/2.png", "width": 100, "height": 100},
    ]
    valid_jpeg = b"\xff\xd8\xff\xe0" + b"j" * 16
    valid_png = b"\x89PNG\r\n\x1a\n" + b"p" * 16

    async def fake_stream(page_path: str) -> AsyncIterator[bytes]:
        if page_path.endswith("2.jpg"):
            raise CdnImageStreamError("stale path", last_status=404, is_transient=False)
        yield valid_png if page_path.endswith(".png") else valid_jpeg

    gallery_dir = Path(Config.gallery_path) / "english" / "b33 refresh ext"
    try:
        with (
            patch.object(NhentaiClientWithCache, "get_page_image_stream", side_effect=fake_stream),
            patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=new_info),
        ):
            assert await pool.add(old_info) == "started"
            task = pool._tasks.get(gid)
            assert task is not None
            await asyncio.wait_for(task, timeout=10.0)

        cbz_path = gallery_dir / f"{gid}.cbz"
        assert cbz_path.is_file()
        with zipfile.ZipFile(cbz_path, "r") as zf:
            names = sorted(name for name in zf.namelist() if name != "ComicInfo.xml")
        assert names == ["1.png", "2.png"]
    finally:
        await pool._remove_progress_and_task(gid)
        pool.clear_history()
        shutil.rmtree(gallery_dir, ignore_errors=True)
