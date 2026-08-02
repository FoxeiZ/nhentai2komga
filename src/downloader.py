from __future__ import annotations

import asyncio
import shutil
import zipfile
from asyncio import Lock as AsyncLock
from asyncio import Semaphore
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import anyio

from .client.nhentai import NhentaiClient
from .config import Config
from .enums import DownloadStatus, FileStatus
from .manga import (
    SUPPORTED_IMAGE_TYPES,
    check_file_status_gallery,
    clean_and_parse_title,
    make_gallery_path,
)
from .utils.logger import get_logger
from .utils.singleton import Singleton
from .utils.xml import XMLIOWriter

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from typing import Any

    from ._types.nhentai import GalleryDetailResponse


logger = get_logger(__name__)


@dataclass
class DownloadProgress:
    gallery_id: int
    total_images: int
    gallery_title: str = ""
    downloaded_images: int = 0
    failed_images: int = 0
    status: DownloadStatus = DownloadStatus.PENDING

    @property
    def progress_percentage(self) -> float:
        if self.total_images == 0:
            return 0.0
        return (self.downloaded_images / self.total_images) * 100

    @property
    def is_complete(self) -> bool:
        return self.downloaded_images == self.total_images


class DownloadProgressWithLock:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._lock = AsyncLock()
        self._progress = DownloadProgress(*args, **kwargs)

    @asynccontextmanager
    async def context_lock(self):
        async with self._lock:
            yield self._progress

    # which one is better? both are fine i guess

    async def __aenter__(self):
        await self._lock.acquire()
        return self._progress

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._lock.release()


class DownloadPool(Singleton):
    """A pool for managing download tasks."""

    def __init__(self, max_workers: int = 5, max_image_workers: int = 10) -> None:
        super().__init__()
        self._semaphore = Semaphore(max_workers)
        self._image_semaphore = Semaphore(max_image_workers)
        self._progress: dict[int, DownloadProgressWithLock] = {}
        self._lock = AsyncLock()
        self._tasks: dict[int, asyncio.Task[None]] = {}

    async def _download(self, progress_ctx: DownloadProgressWithLock, info: GalleryDetailResponse) -> None:
        """Download images for the given gallery information."""
        async with self._semaphore:
            title_dict = info.get("title", {})
            raw_title = title_dict.get("english") or title_dict.get("japanese") or title_dict.get("pretty") or ""
            gallery_title_parsed = clean_and_parse_title(raw_title)
            gallery_title = gallery_title_parsed["main_title"]
            gallery_id = info["id"]

            tags_list = info.get("tags", [])
            languages = [t["name"] for t in tags_list if t.get("type") == "language" and t.get("name") != "translated"]
            gallery_language = languages[0] if languages else "english"

            if not gallery_title or not gallery_id or not gallery_language:
                logger.error(
                    "invalid gallery information: title=%s, id=%s, language=%s",
                    gallery_title,
                    gallery_id,
                    gallery_language,
                )
                return

            logger.info("downloading images for gallery '%s' ID: %d", gallery_title, gallery_id)
            async with progress_ctx.context_lock() as progress:
                progress.status = DownloadStatus.DOWNLOADING

            gallery_path, _ = await make_gallery_path(
                gallery_title=gallery_title_parsed,
                gallery_language=gallery_language,
                cache=True,
            )
            gallery_path = gallery_path / str(gallery_id)
            await asyncio.to_thread(gallery_path.mkdir, exist_ok=True, parents=True)

            download_tasks: list[asyncio.Task[None]] = []
            try:
                for img_idx, image in enumerate(info.get("pages", []), start=1):
                    async with progress_ctx.context_lock() as progress:
                        if progress.status == DownloadStatus.CANCELLED:
                            break

                    ext = image["path"].split(".")[-1].lower() if image.get("path") else "jpg"
                    path = gallery_path / f"{img_idx}.{ext}"

                    task = asyncio.create_task(self._download_image(info["media_id"], img_idx, ext, path, gallery_id))
                    download_tasks.append(task)

                if not download_tasks:
                    async with progress_ctx.context_lock() as progress:
                        progress.status = DownloadStatus.COMPLETED
                else:
                    results = await asyncio.gather(*download_tasks, return_exceptions=True)
                    for result in results:
                        if isinstance(result, Exception):
                            logger.error("download task failed: %s", result)
            except asyncio.CancelledError:
                async with progress_ctx.context_lock() as progress:
                    progress.status = DownloadStatus.CANCELLED
                    logger.warning(
                        "download interrupted for gallery ID %d, cancelling subtasks",
                        progress.gallery_id,
                    )
                for task in download_tasks:
                    if not task.done():
                        task.cancel()
                if download_tasks:
                    await asyncio.gather(*download_tasks, return_exceptions=True)
                raise

    async def _on_download_image_error(self, gallery_id: int, error: Exception):
        """Handle errors during image download."""
        async with self._lock:
            progress_ctx = self._progress.get(gallery_id)

        if not progress_ctx:
            return

        async with progress_ctx.context_lock() as progress:
            progress.failed_images += 1
            logger.error(
                "error downloading image for gallery ID %d: %s",
                progress.gallery_id,
                error,
            )

    async def _on_download_image_complete(self, gallery_id: int):
        """Callback for when a download task is completed."""
        async with self._lock:
            progress_ctx = self._progress.get(gallery_id)

        if not progress_ctx:
            return

        async with progress_ctx.context_lock() as progress:
            progress.downloaded_images += 1
            if progress.downloaded_images + progress.failed_images >= progress.total_images:
                if progress.failed_images == 0:
                    logger.info("all images downloaded for gallery ID %d", gallery_id)
                    progress.status = DownloadStatus.COMPLETED
                else:
                    progress.status = DownloadStatus.MISSING

    async def _download_image(self, media_id: str, page_number: int, ext: str, path: Path, gallery_id: int):
        async with self._image_semaphore:
            if await asyncio.to_thread(path.exists):
                logger.debug("image already exists: %s", path)
                await self._on_download_image_complete(gallery_id)
                return

            cache_file = Path(Config.cache_path) / "galleries" / str(gallery_id) / f"{page_number}.{ext}"
            if await asyncio.to_thread(cache_file.exists):
                try:
                    logger.info("utilizing cached image for gallery %d page %d", gallery_id, page_number)
                    await asyncio.to_thread(shutil.copy2, cache_file, path)
                    await self._on_download_image_complete(gallery_id)
                    return
                except Exception as e:
                    logger.error("failed to copy image from cache: %s", e)

            tmp_path = path.with_suffix(path.suffix + ".tmp")
            try:
                client = NhentaiClient()
                page_path = f"galleries/{media_id}/{page_number}.{ext}"
                written_bytes = 0

                async with await anyio.open_file(tmp_path, "wb") as f:
                    async for chunk in client.get_page_image_stream(page_path):
                        await f.write(chunk)
                        written_bytes += len(chunk)

                if written_bytes > 0:
                    await anyio.Path(tmp_path).rename(path)
                    logger.debug("successfully downloaded page %d for gallery %d", page_number, gallery_id)
                    await self._on_download_image_complete(gallery_id)
                    return
                else:
                    if await anyio.Path(tmp_path).exists():
                        await anyio.Path(tmp_path).unlink()
                    raise Exception("received empty image stream")
            except Exception as e:
                if await anyio.Path(tmp_path).exists():
                    with suppress(Exception):
                        await anyio.Path(tmp_path).unlink()
                await self._on_download_image_error(gallery_id, e)

    async def _update_progress_and_task(
        self,
        gallery_id: int,
        progress_ctx: DownloadProgressWithLock,
        task: asyncio.Task[None],
    ):
        async with self._lock:
            self._progress[gallery_id] = progress_ctx
            self._tasks[gallery_id] = task

    async def _remove_progress_and_task(self, gallery_id: int):
        async with self._lock:
            self._progress.pop(gallery_id, None)
            self._tasks.pop(gallery_id, None)

    async def shutdown(self, wait: bool = True):
        """Shutdown the download pool and cancel all running tasks."""
        logger.info("shutting down download pool...")

        async with self._lock:
            active_tasks = [task for task in self._tasks.values() if not task.done()]
            for task in active_tasks:
                task.cancel()
            self._tasks.clear()

        if wait and active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)

        logger.info("download pool shutdown complete")

    def _sync_save_cbz(self, info: GalleryDetailResponse, gallery_path: Path, remove_images: bool = True):
        if not gallery_path.exists():
            logger.error("gallery path does not exist: %s", gallery_path)
            return

        file_path = gallery_path / f"{info['id']}.cbz"
        if file_path.exists():
            logger.info("cbz file already exists: %s", file_path)
            return

        img_dir = gallery_path / str(info["id"])
        try:
            with zipfile.ZipFile(file_path, "w") as cbz_zip:
                total_images = 0
                for img_file in img_dir.iterdir():
                    if img_file.is_file() and img_file.suffix.lower().lstrip(".") in SUPPORTED_IMAGE_TYPES:
                        cbz_zip.write(img_file, img_file.name)
                        total_images += 1

                with cbz_zip.open("ComicInfo.xml", "w") as f:
                    xml_writer = XMLIOWriter()
                    xml_writer.from_gallery_info(info, folder=img_dir.parent.name)
                    xml_writer.write_to_file(f)
        except Exception:
            if file_path.exists():
                file_path.unlink()
            raise

        if remove_images:
            logger.info("removing images after conversion to cbz")
            for img_file in img_dir.iterdir():
                if img_file.is_file():
                    img_file.unlink()
            img_dir.rmdir()

    async def save_cbz(self, info: GalleryDetailResponse, remove_images: bool = True):
        title_dict = info.get("title", {})
        raw_title = title_dict.get("english") or title_dict.get("japanese") or title_dict.get("pretty") or ""
        gallery_title_parsed = clean_and_parse_title(raw_title)

        tags_list = info.get("tags", [])
        languages = [t["name"] for t in tags_list if t.get("type") == "language" and t.get("name") != "translated"]
        gallery_language = languages[0] if languages else "english"

        gallery_path, scan_callback = await make_gallery_path(
            gallery_title=gallery_title_parsed, gallery_language=gallery_language, cache=True
        )
        await asyncio.to_thread(
            self._sync_save_cbz,
            info,
            gallery_path,
            remove_images,
        )
        await scan_callback()

    async def add(self, info: GalleryDetailResponse):
        """submit a download task for the given gallery information"""
        gallery_id = info["id"]

        async with self._lock:
            if gallery_id in self._progress:
                logger.info(
                    "gallery ID %d is already being downloaded, skipping submission",
                    gallery_id,
                )
                return

            file_status = await check_file_status_gallery(gallery_info=info)
            if file_status == FileStatus.CONVERTED:
                logger.info(
                    "gallery ID %d is already converted to CBZ, skipping download",
                    gallery_id,
                )
                return

            if file_status == FileStatus.COMPLETED:
                logger.info("gallery ID %d is already downloaded, converting to CBZ", gallery_id)
                await self.save_cbz(info)
                return

            title_dict = info.get("title", {})
            raw_title = title_dict.get("english") or title_dict.get("japanese") or title_dict.get("pretty") or ""

            total_images = len(info.get("pages", []))
            progress_ctx = DownloadProgressWithLock(
                gallery_id=gallery_id,
                gallery_title=raw_title,
                total_images=total_images,
                status=DownloadStatus.PENDING,
            )

            task = asyncio.create_task(self._download_task(progress_ctx, info))
            self._progress[gallery_id] = progress_ctx
            self._tasks[gallery_id] = task

    async def _download_task(self, progress_ctx: DownloadProgressWithLock, info: GalleryDetailResponse):
        try:
            await self._download(progress_ctx, info)
        finally:
            is_completed = False
            async with progress_ctx.context_lock() as progress:
                if progress.status == DownloadStatus.COMPLETED:
                    is_completed = True

            if is_completed:
                await self.save_cbz(info)
            await self._remove_progress_and_task(info["id"])

    async def cancel(self, gallery_id: int) -> bool:
        async with self._lock:
            progress_ctx = self._progress.get(gallery_id, None)
            task = self._tasks.get(gallery_id, None)
            if not progress_ctx:
                return False

        async with progress_ctx.context_lock() as progress:
            if progress.status in (DownloadStatus.PENDING, DownloadStatus.DOWNLOADING):
                progress.status = DownloadStatus.CANCELLED
                if task:
                    task.cancel()

                logger.info("cancelled download for gallery ID %d", gallery_id)
                return True

            return False

    async def get_progress(self, gallery_id: int) -> DownloadProgressWithLock | None:
        """Get download progress for a specific gallery."""
        async with self._lock:
            return self._progress.get(gallery_id)

    async def get_paginate_progress(self, page: int = 1, limit: int = 10) -> AsyncGenerator[DownloadProgress]:
        """Get paginated download progress."""
        async with self._lock:
            all_progress = list(self._progress.values())

        if not all_progress:
            return

        start = (page - 1) * limit
        if start >= len(all_progress):
            return
        end = start + limit

        for progress_ctx in all_progress[start:end]:
            async with progress_ctx.context_lock() as progress:
                yield progress

    async def is_downloading(self, gallery_id: int) -> bool:
        """Check if a gallery is currently being downloaded."""
        async with self._lock:
            progress_ctx = self._progress.get(gallery_id)

        if not progress_ctx:
            return False

        async with progress_ctx.context_lock() as progress:
            return progress.status in [
                DownloadStatus.PENDING,
                DownloadStatus.DOWNLOADING,
            ]
