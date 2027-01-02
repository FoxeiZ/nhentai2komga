from __future__ import annotations

import asyncio
import json
import shutil
import time
import zipfile
from asyncio import Lock as AsyncLock
from asyncio import Semaphore
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

import anyio
from sqlalchemy import update
from sqlmodel import delete, select

from .client.nhentai import (
    CdnImageStreamError,
    NhentaiClientWithCache,
    TransferTelemetry,
    capture_transfer_telemetry,
)
from .config import Config
from .db import DatabaseManager
from .enums import DownloadStatus, FileStatus
from .manga import (
    SUPPORTED_IMAGE_TYPES,
    UnsupportedLanguageError,
    check_file_status_gallery,
    clean_and_parse_title,
    image_sort_key,
    make_gallery_path,
    remove_special_characters,
    resolve_page_number,
)
from .models.download_job import DownloadJob
from .utils.logger import get_logger
from .utils.singleton import Singleton
from .utils.xml import XMLIOWriter

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable
    from typing import Any

    from ._types.downloads import DownloadQueueItemDto
    from ._types.nhentai import GalleryDetailResponse, ParsedMangaTitle

    DownloadEventCallback = Callable[[str, DownloadQueueItemDto], Awaitable[None]]


logger = get_logger(__name__)

_MAX_HISTORY_SIZE = 100
_CALLBACK_TIMEOUT_SECONDS = 5.0
_CHECKPOINT_INTERVAL_SECONDS = 2.0
_MAX_STALE_REFRESH_ATTEMPTS = 3
_STALE_REFRESH_BACKOFF_SECONDS = 0.5
_STALE_CDN_EXHAUSTED_ERROR = "stale CDN metadata after 3 refresh attempts; press retry to try again"


def _is_stale_cdn_error(exc: Exception) -> bool:
    return isinstance(exc, CdnImageStreamError) and not exc.is_transient and exc.last_status in (403, 404, 410)


_STATUS_LABELS: dict[DownloadStatus, str] = {
    DownloadStatus.PENDING: "pending",
    DownloadStatus.DOWNLOADING: "downloading",
    DownloadStatus.PAUSED: "paused",
    DownloadStatus.COMPLETED: "completed",
    DownloadStatus.MISSING: "partial",
    DownloadStatus.FAILED: "failed",
    DownloadStatus.CANCELLED: "cancelled",
}


_STATUS_TO_ENUM: dict[str, DownloadStatus] = {label: status for status, label in _STATUS_LABELS.items()}


def _status_label(status: DownloadStatus) -> str:
    return _STATUS_LABELS.get(status, status.value)


def _status_from_label(label: str) -> DownloadStatus:
    return _STATUS_TO_ENUM.get(label.strip().lower(), DownloadStatus.FAILED)


@dataclass
class DownloadProgress:
    gallery_id: int
    total_images: int
    gallery_title: str = ""
    downloaded_images: int = 0
    failed_images: int = 0
    status: DownloadStatus = DownloadStatus.PENDING
    error: str | None = None
    updated_at: float = 0.0
    started_at: float | None = None
    finished_at: float | None = None
    bytes_downloaded: int = 0
    retry_count: int = 0
    failover_count: int = 0
    rate_limit_hits: int = 0
    stale_refresh_attempts: int = 0
    _started_monotonic: float | None = field(default=None, repr=False)
    _elapsed_active_seconds: float = field(default=0.0, repr=False)
    _paused_at_monotonic: float | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.updated_at <= 0.0:
            self.updated_at = time.time()

    def mark_started(self) -> None:
        now_wall = time.time()
        now_mono = time.monotonic()
        if self.started_at is None:
            self.started_at = now_wall
        if self._started_monotonic is None:
            self._started_monotonic = now_mono
        self._paused_at_monotonic = None

    def mark_paused(self) -> None:
        if self._started_monotonic is not None and self._paused_at_monotonic is None:
            now_mono = time.monotonic()
            self._elapsed_active_seconds += max(0.0, now_mono - self._started_monotonic)
            self._started_monotonic = None
            self._paused_at_monotonic = now_mono

    def mark_resumed(self, *, reset_counters: bool = False) -> None:
        now_wall = time.time()
        now_mono = time.monotonic()
        if reset_counters:
            self.downloaded_images = 0
            self.failed_images = 0
            self.bytes_downloaded = 0
            self.started_at = now_wall
            self._elapsed_active_seconds = 0.0
        elif self.started_at is None:
            self.started_at = now_wall
        self._started_monotonic = now_mono
        self._paused_at_monotonic = None

    def mark_finished(self) -> None:
        if self.finished_at is None:
            self.finished_at = time.time()
        if self._started_monotonic is not None:
            self._elapsed_active_seconds += max(0.0, time.monotonic() - self._started_monotonic)
            self._started_monotonic = None
        self._paused_at_monotonic = None

    def active_elapsed_seconds(self) -> float:
        if self._started_monotonic is not None:
            if self.status == DownloadStatus.PAUSED:
                return self._elapsed_active_seconds
            return self._elapsed_active_seconds + max(0.0, time.monotonic() - self._started_monotonic)
        if self._elapsed_active_seconds > 0.0:
            return self._elapsed_active_seconds
        if self.started_at is None or self.status == DownloadStatus.PAUSED:
            return 0.0
        end = self.finished_at if self.finished_at is not None else time.time()
        return max(0.0, end - self.started_at)

    @property
    def progress_percentage(self) -> float:
        if self.total_images == 0:
            return 0.0
        return (self.downloaded_images / self.total_images) * 100

    @property
    def is_complete(self) -> bool:
        return self.total_images > 0 and self.downloaded_images == self.total_images

    @property
    def speed_bps(self) -> float:
        if self.bytes_downloaded <= 0:
            return 0.0
        elapsed = self.active_elapsed_seconds()
        if elapsed <= 0.0:
            return 0.0
        return round(self.bytes_downloaded / max(0.001, elapsed), 2)

    @property
    def eta_seconds(self) -> float | None:
        if self.finished_at is not None or self.status != DownloadStatus.DOWNLOADING:
            return None
        remaining = self.total_images - self.downloaded_images - self.failed_images
        if remaining <= 0 or self.downloaded_images <= 0:
            return None
        elapsed = self.active_elapsed_seconds()
        if elapsed <= 0.0:
            return None
        return round(remaining * (max(0.001, elapsed) / self.downloaded_images), 1)

    def apply_telemetry(self, telemetry: TransferTelemetry | None, *, bytes_added: int = 0) -> None:
        if bytes_added > 0:
            self.bytes_downloaded += bytes_added
        if telemetry is not None:
            self.retry_count += telemetry.retry_count
            self.failover_count += telemetry.failover_count
            self.rate_limit_hits += telemetry.rate_limit_hits

    def to_queue_item(self, *, active: bool) -> DownloadQueueItemDto:
        return {
            "seriesId": str(self.gallery_id),
            "title": self.gallery_title,
            "status": _status_label(self.status),
            "totalImages": self.total_images,
            "downloadedImages": self.downloaded_images,
            "failedImages": self.failed_images,
            "progressPercentage": round(self.progress_percentage, 2),
            "active": active,
            "error": self.error,
            "updatedAt": self.updated_at,
            "startedAt": self.started_at,
            "finishedAt": self.finished_at,
            "bytesDownloaded": self.bytes_downloaded,
            "speedBps": self.speed_bps,
            "etaSeconds": self.eta_seconds,
            "retryCount": self.retry_count,
            "failoverCount": self.failover_count,
            "rateLimitHits": self.rate_limit_hits,
            "staleRefreshAttempts": self.stale_refresh_attempts,
        }


class DownloadProgressWithLock:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._lock = AsyncLock()
        self._progress = DownloadProgress(*args, **kwargs)

    @asynccontextmanager
    async def context_lock(self):
        async with self._lock:
            yield self._progress

    async def __aenter__(self):
        await self._lock.acquire()
        return self._progress

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._lock.release()


def _resolve_gallery_title(info: GalleryDetailResponse) -> tuple[ParsedMangaTitle, bool]:
    title_dict = info.get("title", {})
    raw_title = title_dict.get("english") or title_dict.get("japanese") or title_dict.get("pretty") or ""
    parsed = clean_and_parse_title(raw_title)
    gallery_id = info.get("id", 0)
    if raw_title.strip() and gallery_id and not remove_special_characters(parsed["main_title"]):
        return {**parsed, "main_title": f"gallery_{gallery_id}"}, True
    return parsed, False


def _finalize_progress_status(progress: DownloadProgress) -> None:
    if progress.status == DownloadStatus.CANCELLED:
        return
    if progress.downloaded_images + progress.failed_images < progress.total_images:
        return
    if progress.failed_images == 0:
        logger.info("all images downloaded for gallery ID %d", progress.gallery_id)
        progress.status = DownloadStatus.COMPLETED
    elif progress.downloaded_images == 0:
        logger.error("all images failed for gallery ID %d", progress.gallery_id)
        progress.status = DownloadStatus.FAILED
        if not progress.error:
            progress.error = "all images failed to download"
    else:
        progress.status = DownloadStatus.MISSING


class DownloadPool(Singleton):
    """A pool for managing download tasks."""

    def __init__(self, max_workers: int | None = None, max_image_workers: int | None = None) -> None:
        super().__init__()
        resolved_max_workers = Config.download_max_workers if max_workers is None else max_workers
        resolved_max_image_workers = (
            Config.download_max_image_workers if max_image_workers is None else max_image_workers
        )
        self._semaphore = Semaphore(resolved_max_workers)
        self._image_semaphore = Semaphore(resolved_max_image_workers)
        self._progress: dict[int, DownloadProgressWithLock] = {}
        self._history: OrderedDict[int, DownloadQueueItemDto] = OrderedDict()
        self._lock = AsyncLock()
        self._tasks: dict[int, asyncio.Task[Any]] = {}
        self._save_tasks: dict[int, asyncio.Task[None]] = {}
        self._reserved: set[int] = set()
        self._cancelled_reserved: set[int] = set()
        self._paused_events: dict[int, asyncio.Event] = {}
        self._pause_signals: dict[int, asyncio.Event] = {}
        self._queue_paused = asyncio.Event()
        self._queue_paused.set()
        self._gallery_paths: dict[int, Path] = {}
        self._payloads: dict[int, GalleryDetailResponse] = {}
        self._callbacks: list[DownloadEventCallback] = []
        self._shutting_down: bool = False
        self._shutdown_persisted_ids: set[int] = set()
        self._last_checkpoint_monotonic: dict[int, float] = {}
        self._saw_stale_cdn_error: dict[int, bool] = {}
        self._prune_stale_pending: set[int] = set()

    async def _persist_progress_checkpoint(self, item: DownloadQueueItemDto, *, force: bool = False) -> None:
        gallery_id = int(item["seriesId"])
        now_mono = time.monotonic()
        if not force:
            last = self._last_checkpoint_monotonic.get(gallery_id)
            if last is not None and now_mono - last < _CHECKPOINT_INTERVAL_SECONDS:
                return
        self._last_checkpoint_monotonic[gallery_id] = now_mono
        try:
            db = DatabaseManager()
            if db._engine is None:
                return
            stmt = (
                update(DownloadJob)
                .where(DownloadJob.gallery_id == gallery_id)  # type: ignore[arg-type]
                .values(
                    downloaded_images=item["downloadedImages"],
                    failed_images=item["failedImages"],
                    bytes_downloaded=item.get("bytesDownloaded", 0),
                    retry_count=item.get("retryCount", 0),
                    failover_count=item.get("failoverCount", 0),
                    rate_limit_hits=item.get("rateLimitHits", 0),
                    stale_refresh_attempts=item.get("staleRefreshAttempts", 0),
                    error=item["error"],
                    updated_at=item["updatedAt"],
                )
            )
            async with db.session_scope() as session:
                await session.exec(stmt)
        except Exception as e:
            logger.warning("failed to checkpoint download job %d: %s", gallery_id, e)

    async def _reconcile_interrupted_on_disk(
        self,
        gallery_id: int,
        payload: GalleryDetailResponse,
    ) -> tuple[int, int] | None:
        try:
            gallery_title_parsed, _ = _resolve_gallery_title(payload)
            tags_list = payload.get("tags", [])
            languages = [t["name"] for t in tags_list if t.get("type") == "language" and t.get("name") != "translated"]
            gallery_language = languages[0] if languages else "english"
            gallery_path = await make_gallery_path(
                gallery_title=gallery_title_parsed,
                gallery_language=gallery_language,
            )
        except Exception:
            return None

        def _scan() -> tuple[int, int]:
            cbz_tmp = gallery_path / f"{gallery_id}.cbz.tmp"
            with suppress(OSError):
                cbz_tmp.unlink(missing_ok=True)
            img_dir = gallery_path / str(gallery_id)
            if not img_dir.is_dir():
                return 0, 0
            count = 0
            total_bytes = 0
            for img_idx, image in enumerate(payload.get("pages", []), start=1):
                page_path = image.get("path")
                if not page_path:
                    continue
                page_num = resolve_page_number(image.get("number"), img_idx)
                ext = Path(page_path).suffix.lstrip(".").lower() or "jpg"
                candidate = img_dir / f"{page_num}.{ext}"
                try:
                    if candidate.is_file():
                        size = candidate.stat().st_size
                        if size > 0:
                            count += 1
                            total_bytes += size
                except OSError:
                    continue
            return count, total_bytes

        return await asyncio.to_thread(_scan)

    async def _persist_job_snapshot(
        self,
        item: DownloadQueueItemDto,
        *,
        payload: GalleryDetailResponse | None = None,
    ) -> None:
        try:
            db = DatabaseManager()
            if db._engine is None:
                return
            gallery_id = int(item["seriesId"])
            payload_json = json.dumps(payload) if payload is not None and item["active"] else None
            async with db.session_scope() as session:
                row = await session.get(DownloadJob, gallery_id)
                if row is None:
                    row = DownloadJob(
                        gallery_id=gallery_id,
                        title=item["title"],
                        status=item["status"],
                        active=item["active"],
                        total_images=item["totalImages"],
                        downloaded_images=item["downloadedImages"],
                        failed_images=item["failedImages"],
                        error=item["error"],
                        payload_json=payload_json,
                        started_at=item.get("startedAt"),
                        finished_at=item.get("finishedAt"),
                        updated_at=item["updatedAt"],
                        bytes_downloaded=item.get("bytesDownloaded", 0),
                        retry_count=item.get("retryCount", 0),
                        failover_count=item.get("failoverCount", 0),
                        rate_limit_hits=item.get("rateLimitHits", 0),
                        stale_refresh_attempts=item.get("staleRefreshAttempts", 0),
                    )
                else:
                    row.title = item["title"]
                    row.status = item["status"]
                    row.active = item["active"]
                    row.total_images = item["totalImages"]
                    row.downloaded_images = item["downloadedImages"]
                    row.failed_images = item["failedImages"]
                    row.error = item["error"]
                    if payload_json is not None:
                        row.payload_json = payload_json
                    elif not item["active"]:
                        row.payload_json = None
                    row.started_at = item.get("startedAt")
                    row.finished_at = item.get("finishedAt")
                    row.updated_at = item["updatedAt"]
                    row.bytes_downloaded = item.get("bytesDownloaded", 0)
                    row.retry_count = item.get("retryCount", 0)
                    row.failover_count = item.get("failoverCount", 0)
                    row.rate_limit_hits = item.get("rateLimitHits", 0)
                    row.stale_refresh_attempts = item.get("staleRefreshAttempts", 0)
                session.add(row)
        except Exception as e:
            logger.warning("failed to persist download job %s: %s", item["seriesId"], e)

    async def _delete_persisted_history(self) -> None:
        try:
            db = DatabaseManager()
            if db._engine is None:
                return
            async with db.session_scope() as session:
                await session.exec(delete(DownloadJob).where(DownloadJob.active == False))  # type: ignore[arg-type]  # noqa: E712
        except Exception as e:
            logger.warning("failed to clear persisted download history: %s", e)

    def _row_to_queue_item(self, row: DownloadJob, *, active: bool) -> DownloadQueueItemDto:
        pct = round((row.downloaded_images / row.total_images) * 100, 2) if row.total_images > 0 else 0.0
        speed_bps = 0.0
        if row.started_at is not None and row.bytes_downloaded > 0:
            end = row.finished_at if row.finished_at is not None else time.time()
            speed_bps = round(row.bytes_downloaded / max(0.001, end - row.started_at), 2)
        return {
            "seriesId": str(row.gallery_id),
            "title": row.title,
            "status": row.status,
            "totalImages": row.total_images,
            "downloadedImages": row.downloaded_images,
            "failedImages": row.failed_images,
            "progressPercentage": pct,
            "active": active,
            "error": row.error,
            "updatedAt": row.updated_at,
            "startedAt": row.started_at,
            "finishedAt": row.finished_at,
            "bytesDownloaded": row.bytes_downloaded,
            "speedBps": speed_bps,
            "etaSeconds": None,
            "retryCount": row.retry_count,
            "failoverCount": row.failover_count,
            "rateLimitHits": row.rate_limit_hits,
            "staleRefreshAttempts": row.stale_refresh_attempts,
        }

    async def restore_from_db(self) -> tuple[int, int]:
        try:
            db = DatabaseManager()
            if db._engine is None:
                return 0, 0
            async with db.session_scope(commit=False) as session:
                rows = list((await session.exec(select(DownloadJob).order_by(DownloadJob.updated_at))).all())  # type: ignore[arg-type]
        except Exception as e:
            logger.warning("failed to load persisted download jobs: %s", e)
            return 0, 0

        restored_active = 0
        restored_history = 0
        to_persist: list[tuple[DownloadQueueItemDto, GalleryDetailResponse | None]] = []
        interrupted_to_reconcile: list[tuple[int, DownloadProgressWithLock, GalleryDetailResponse]] = []

        async with self._lock:
            self._shutting_down = False
            self._shutdown_persisted_ids.clear()
            for row in rows:
                is_resumable = row.active or row.status in ("pending", "downloading", "paused")
                if is_resumable:
                    payload: GalleryDetailResponse | None = None
                    if row.payload_json:
                        try:
                            parsed = json.loads(row.payload_json)
                            if isinstance(parsed, dict) and parsed.get("id") and parsed.get("pages"):
                                payload = cast("GalleryDetailResponse", parsed)
                        except ValueError:
                            payload = None
                    if payload is None:
                        failed_item = self._row_to_queue_item(row, active=False)
                        failed_item["status"] = "failed"
                        failed_item["error"] = failed_item["error"] or "missing persisted metadata for restart resume"
                        failed_item["finishedAt"] = time.time()
                        self._history.pop(row.gallery_id, None)
                        self._history[row.gallery_id] = failed_item
                        restored_history += 1
                        to_persist.append((failed_item, None))
                        continue
                    if row.gallery_id in self._progress:
                        continue
                    progress_ctx = DownloadProgressWithLock(
                        gallery_id=row.gallery_id,
                        gallery_title=row.title,
                        total_images=row.total_images,
                        downloaded_images=row.downloaded_images,
                        failed_images=row.failed_images,
                        status=DownloadStatus.PAUSED,
                        error=row.error,
                        updated_at=time.time(),
                        started_at=row.started_at,
                        finished_at=None,
                        bytes_downloaded=row.bytes_downloaded,
                        retry_count=row.retry_count,
                        failover_count=row.failover_count,
                        rate_limit_hits=row.rate_limit_hits,
                        stale_refresh_attempts=row.stale_refresh_attempts,
                    )
                    pause_event = asyncio.Event()
                    pause_event.clear()
                    self._progress[row.gallery_id] = progress_ctx
                    self._paused_events[row.gallery_id] = pause_event
                    self._payloads[row.gallery_id] = payload
                    if row.status in ("pending", "downloading"):
                        interrupted_to_reconcile.append((row.gallery_id, progress_ctx, payload))
                    else:
                        async with progress_ctx.context_lock() as progress:
                            to_persist.append((progress.to_queue_item(active=True), payload))
                    restored_active += 1
                else:
                    if row.gallery_id in self._progress:
                        continue
                    self._history.pop(row.gallery_id, None)
                    self._history[row.gallery_id] = self._row_to_queue_item(row, active=False)
                    restored_history += 1

            while len(self._history) > _MAX_HISTORY_SIZE:
                self._history.popitem(last=False)

        for gallery_id, progress_ctx, payload in interrupted_to_reconcile:
            reconciled = await self._reconcile_interrupted_on_disk(gallery_id, payload)
            async with progress_ctx.context_lock() as progress:
                if reconciled is not None:
                    progress.downloaded_images, progress.bytes_downloaded = reconciled
                    progress.failed_images = 0
                to_persist.append((progress.to_queue_item(active=True), payload))

        for item, payload in to_persist:
            await self._persist_job_snapshot(item, payload=payload)

        if restored_active or restored_history:
            logger.info(
                "restored %d paused jobs and %d history entries from database",
                restored_active,
                restored_history,
            )
        return restored_active, restored_history

    def register_callback(self, callback: DownloadEventCallback) -> None:
        if callback not in self._callbacks:
            self._callbacks.append(callback)

    def unregister_callback(self, callback: DownloadEventCallback) -> None:
        with suppress(ValueError):
            self._callbacks.remove(callback)

    async def _invoke_callback(
        self,
        callback: DownloadEventCallback,
        event: str,
        item: DownloadQueueItemDto,
    ) -> None:
        try:
            copied_item = cast("DownloadQueueItemDto", dict(item))
            await asyncio.wait_for(callback(event, copied_item), timeout=_CALLBACK_TIMEOUT_SECONDS)
        except Exception as e:
            logger.warning(
                "download event callback failed for event %s gallery %s: %s",
                event,
                item["seriesId"],
                e,
            )

    async def _emit_event(self, event: str, item: DownloadQueueItemDto) -> None:
        async with self._lock:
            callbacks = list(self._callbacks)
        if not callbacks:
            return
        await asyncio.gather(
            *(self._invoke_callback(callback, event, item) for callback in callbacks),
            return_exceptions=True,
        )

    def is_queue_paused(self) -> bool:
        return not self._queue_paused.is_set()

    def _is_paused_unlocked(self, gallery_id: int) -> bool:
        if not self._queue_paused.is_set():
            return True
        job_event = self._paused_events.get(gallery_id)
        return job_event is not None and not job_event.is_set()

    def _notify_paused_unlocked(self, gallery_id: int) -> None:
        signal = self._pause_signals.get(gallery_id)
        if signal is not None:
            signal.set()

    @asynccontextmanager
    async def _acquire_when_unpaused(self, semaphore: Semaphore, gallery_id: int) -> AsyncGenerator[None]:
        while True:
            await self._wait_if_paused(gallery_id)
            await semaphore.acquire()
            async with self._lock:
                paused = self._is_paused_unlocked(gallery_id)
            if paused:
                semaphore.release()
                continue
            break
        try:
            yield
        finally:
            semaphore.release()

    async def _wait_if_paused(self, gallery_id: int) -> None:
        while True:
            if not self._queue_paused.is_set():
                await self._queue_paused.wait()
                continue
            async with self._lock:
                job_event = self._paused_events.get(gallery_id)
            if job_event is not None and not job_event.is_set():
                await job_event.wait()
                continue
            return

    async def pause(self, gallery_id: int) -> bool:
        item: DownloadQueueItemDto | None = None
        payload: GalleryDetailResponse | None = None
        async with self._lock:
            progress_ctx = self._progress.get(gallery_id)
            if progress_ctx is None:
                return False
            async with progress_ctx.context_lock() as progress:
                if progress.status not in (DownloadStatus.PENDING, DownloadStatus.DOWNLOADING):
                    return False
                event = self._paused_events.get(gallery_id)
                if event is None:
                    event = asyncio.Event()
                    self._paused_events[gallery_id] = event
                event.clear()
                progress.status = DownloadStatus.PAUSED
                progress.mark_paused()
                progress.updated_at = time.time()
                item = progress.to_queue_item(active=True)
                payload = self._payloads.get(gallery_id)
            self._notify_paused_unlocked(gallery_id)
        await self._persist_job_snapshot(item, payload=payload)
        await self._emit_event("paused", item)
        logger.info("paused download for gallery ID %d", gallery_id)
        return True

    async def resume(self, gallery_id: int) -> bool:
        if self.is_queue_paused():
            return False
        item: DownloadQueueItemDto | None = None
        payload: GalleryDetailResponse | None = None
        async with self._lock:
            progress_ctx = self._progress.get(gallery_id)
            if progress_ctx is None:
                return False
            async with progress_ctx.context_lock() as progress:
                if progress.status != DownloadStatus.PAUSED:
                    return False
                task = self._tasks.get(gallery_id)
                payload = self._payloads.get(gallery_id)
                if (task is None or task.done()) and payload is not None and not self._shutting_down:
                    progress.status = DownloadStatus.PENDING
                    progress.mark_resumed(reset_counters=True)
                    progress.updated_at = time.time()
                    new_task = asyncio.create_task(self._download_task(progress_ctx, payload))
                    self._tasks[gallery_id] = new_task
                else:
                    progress.status = DownloadStatus.DOWNLOADING
                    progress.mark_resumed(reset_counters=False)
                    progress.updated_at = time.time()
                event = self._paused_events.get(gallery_id)
                if event is not None:
                    event.set()
                item = progress.to_queue_item(active=True)
        await self._persist_job_snapshot(item, payload=payload)
        await self._emit_event("resumed", item)
        logger.info("resumed download for gallery ID %d", gallery_id)
        return True

    async def pause_all(self) -> int:
        entries: list[tuple[DownloadQueueItemDto, GalleryDetailResponse | None]] = []
        async with self._lock:
            self._queue_paused.clear()
            for gallery_id, progress_ctx in self._progress.items():
                async with progress_ctx.context_lock() as progress:
                    if progress.status in (DownloadStatus.PENDING, DownloadStatus.DOWNLOADING):
                        event = self._paused_events.get(gallery_id)
                        if event is None:
                            event = asyncio.Event()
                            self._paused_events[gallery_id] = event
                        event.clear()
                        progress.status = DownloadStatus.PAUSED
                        progress.mark_paused()
                        progress.updated_at = time.time()
                        entries.append((progress.to_queue_item(active=True), self._payloads.get(gallery_id)))
                self._notify_paused_unlocked(gallery_id)
        for item, payload in entries:
            await self._persist_job_snapshot(item, payload=payload)
            await self._emit_event("paused", item)
        logger.info("paused download queue with %d active jobs", len(entries))
        return len(entries)

    async def resume_all(self) -> int:
        entries: list[tuple[DownloadQueueItemDto, GalleryDetailResponse | None]] = []
        async with self._lock:
            self._queue_paused.set()
            for gallery_id, progress_ctx in self._progress.items():
                event = self._paused_events.get(gallery_id)
                if event is not None:
                    event.set()
                async with progress_ctx.context_lock() as progress:
                    if progress.status == DownloadStatus.PAUSED:
                        task = self._tasks.get(gallery_id)
                        payload = self._payloads.get(gallery_id)
                        if (task is None or task.done()) and payload is not None and not self._shutting_down:
                            progress.status = DownloadStatus.PENDING
                            progress.mark_resumed(reset_counters=True)
                            self._tasks[gallery_id] = asyncio.create_task(self._download_task(progress_ctx, payload))
                        else:
                            progress.status = DownloadStatus.DOWNLOADING
                            progress.mark_resumed(reset_counters=False)
                        progress.updated_at = time.time()
                        entries.append((progress.to_queue_item(active=True), payload))
        for item, payload in entries:
            await self._persist_job_snapshot(item, payload=payload)
            await self._emit_event("resumed", item)
        logger.info("resumed download queue with %d jobs", len(entries))
        return len(entries)

    @staticmethod
    def _remove_image_dir(img_dir: Path) -> None:
        if not img_dir.is_dir():
            return
        for img_file in img_dir.iterdir():
            if img_file.is_file():
                img_file.unlink()
        try:
            img_dir.rmdir()
        except OSError as e:
            logger.warning("could not remove image directory %s: %s", img_dir, e)

    @staticmethod
    def _prune_stale_page_files(img_dir: Path, expected_names: set[str]) -> None:
        if not img_dir.is_dir():
            return
        for entry in img_dir.iterdir():
            if not entry.is_file():
                continue
            if entry.name.endswith(".tmp"):
                with suppress(OSError):
                    entry.unlink(missing_ok=True)
                continue
            if (
                entry.stem.isascii()
                and entry.stem.isdigit()
                and entry.suffix.lower().lstrip(".") in SUPPORTED_IMAGE_TYPES
                and entry.name not in expected_names
            ):
                with suppress(OSError):
                    entry.unlink(missing_ok=True)

    async def _acquire_gallery_semaphore_unpaused(
        self,
        gallery_id: int,
        progress_ctx: DownloadProgressWithLock,
        ensure_sem: Callable[[], Awaitable[None]],
        release_sem: Callable[[], None],
    ) -> bool:
        while True:
            async with self._lock:
                paused = self._is_paused_unlocked(gallery_id)
            if paused:
                await self._wait_if_paused(gallery_id)
            async with progress_ctx.context_lock() as progress:
                if progress.status == DownloadStatus.CANCELLED:
                    return True
            await ensure_sem()
            async with self._lock:
                still_paused = self._is_paused_unlocked(gallery_id)
            if still_paused:
                release_sem()
                continue
            return False

    async def _wait_download_tasks(
        self,
        gallery_id: int,
        download_tasks: list[asyncio.Task[None]],
        progress_ctx: DownloadProgressWithLock,
        ensure_sem: Callable[[], Awaitable[None]],
        release_sem: Callable[[], None],
    ) -> bool:
        pending: set[asyncio.Task[None]] = {task for task in download_tasks if not task.done()}
        async with self._lock:
            pause_signal = self._pause_signals.setdefault(gallery_id, asyncio.Event())
        while pending:
            async with self._lock:
                paused = self._is_paused_unlocked(gallery_id)
            if paused:
                release_sem()
                cancelled = await self._acquire_gallery_semaphore_unpaused(
                    gallery_id,
                    progress_ctx,
                    ensure_sem,
                    release_sem,
                )
                if cancelled:
                    return True
                continue
            pause_signal.clear()
            signal_task = asyncio.create_task(pause_signal.wait())
            try:
                done, _ = await asyncio.wait({*pending, signal_task}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                if not signal_task.done():
                    signal_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await signal_task
            pending.difference_update(done)
        return False

    async def _download(self, progress_ctx: DownloadProgressWithLock, info: GalleryDetailResponse) -> None:
        """download images for the given gallery information"""
        gallery_id = info["id"]
        holds_semaphore = False

        async def _ensure_semaphore() -> None:
            nonlocal holds_semaphore
            if holds_semaphore:
                return
            await self._semaphore.acquire()
            holds_semaphore = True

        def _release_semaphore() -> None:
            nonlocal holds_semaphore
            if not holds_semaphore:
                return
            holds_semaphore = False
            self._semaphore.release()

        try:
            cancelled = await self._acquire_gallery_semaphore_unpaused(
                gallery_id,
                progress_ctx,
                _ensure_semaphore,
                _release_semaphore,
            )
            if cancelled:
                return

            gallery_title_parsed, _ = _resolve_gallery_title(info)
            gallery_title = gallery_title_parsed["main_title"]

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
                async with progress_ctx.context_lock() as progress:
                    progress.status = DownloadStatus.FAILED
                    progress.error = (
                        f"invalid gallery metadata: title={gallery_title!r}, id={gallery_id!r}, "
                        f"language={gallery_language!r}"
                    )
                    progress.updated_at = time.time()
                return

            pages = info.get("pages", [])
            if not pages:
                logger.error("gallery ID %d has no pages metadata", gallery_id)
                async with progress_ctx.context_lock() as progress:
                    progress.status = DownloadStatus.FAILED
                    progress.error = f"gallery {gallery_id} has no pages metadata"
                    progress.updated_at = time.time()
                return

            logger.info("downloading images for gallery '%s' ID: %d", gallery_title, gallery_id)
            started_item: DownloadQueueItemDto | None = None
            async with progress_ctx.context_lock() as progress:
                if progress.status == DownloadStatus.CANCELLED:
                    return
                if progress.status == DownloadStatus.PENDING:
                    progress.status = DownloadStatus.DOWNLOADING
                    progress.mark_started()
                    progress.updated_at = time.time()
                    started_item = progress.to_queue_item(active=True)
            if started_item is not None:
                await self._emit_event("started", started_item)

            try:
                gallery_path, _ = await make_gallery_path(
                    gallery_title=gallery_title_parsed,
                    gallery_language=gallery_language,
                    cache=True,
                )
            except ValueError as e:
                logger.error("unsupported gallery path for ID %d: %s", gallery_id, e)
                async with progress_ctx.context_lock() as progress:
                    progress.status = DownloadStatus.FAILED
                    progress.error = str(e)
                    progress.updated_at = time.time()
                return

            gallery_path = gallery_path / str(gallery_id)
            async with self._lock:
                self._gallery_paths[gallery_id] = gallery_path
            await asyncio.to_thread(gallery_path.mkdir, exist_ok=True, parents=True)

            download_tasks: list[asyncio.Task[None]] = []
            cancelled_mid_loop = False
            planned_pages: list[tuple[str, int, str, Path]] = []
            seen_page_numbers: set[int] = set()
            expected_names: set[str] = set()
            for img_idx, image in enumerate(pages, start=1):
                page_num = resolve_page_number(image.get("number"), img_idx)
                if page_num in seen_page_numbers:
                    original_num = page_num
                    while page_num in seen_page_numbers:
                        page_num += 1
                    logger.warning(
                        "duplicate page number %d for gallery %d reassigned to %d",
                        original_num,
                        gallery_id,
                        page_num,
                    )
                seen_page_numbers.add(page_num)
                page_path = image.get("path")
                if not page_path:
                    await self._on_download_image_error(
                        gallery_id,
                        ValueError(f"missing CDN path for gallery {gallery_id} page {page_num}"),
                    )
                    continue
                ext = Path(urlsplit(page_path).path).suffix.lstrip(".").lower() or "jpg"
                path = gallery_path / f"{page_num}.{ext}"
                expected_names.add(path.name)
                planned_pages.append((page_path, page_num, ext, path))

            async with self._lock:
                prune_stale_pages = gallery_id in self._prune_stale_pending
                self._prune_stale_pending.discard(gallery_id)
            if prune_stale_pages:
                await asyncio.to_thread(self._prune_stale_page_files, gallery_path, expected_names)

            try:
                for page_path, page_num, ext, path in planned_pages:
                    async with self._lock:
                        is_paused = self._is_paused_unlocked(gallery_id)
                    if is_paused:
                        _release_semaphore()
                    await self._wait_if_paused(gallery_id)
                    cancelled_mid_loop = await self._acquire_gallery_semaphore_unpaused(
                        gallery_id,
                        progress_ctx,
                        _ensure_semaphore,
                        _release_semaphore,
                    )
                    if cancelled_mid_loop:
                        break
                    async with progress_ctx.context_lock() as progress:
                        if progress.status == DownloadStatus.CANCELLED:
                            cancelled_mid_loop = True
                            break

                    task = asyncio.create_task(self._download_image(page_path, page_num, ext, path, gallery_id))
                    download_tasks.append(task)

                if cancelled_mid_loop:
                    for task in download_tasks:
                        if not task.done():
                            task.cancel()
                    if download_tasks:
                        await asyncio.gather(*download_tasks, return_exceptions=True)
                    return

                if not download_tasks:
                    async with progress_ctx.context_lock() as progress:
                        if progress.status != DownloadStatus.CANCELLED:
                            progress.status = DownloadStatus.FAILED
                            if not progress.error:
                                progress.error = f"no downloadable pages for gallery {gallery_id}"
                            progress.updated_at = time.time()
                else:
                    cancelled_while_waiting = await self._wait_download_tasks(
                        gallery_id,
                        download_tasks,
                        progress_ctx,
                        _ensure_semaphore,
                        _release_semaphore,
                    )
                    if cancelled_while_waiting:
                        for task in download_tasks:
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(*download_tasks, return_exceptions=True)
                        return
                    results = await asyncio.gather(*download_tasks, return_exceptions=True)
                    for result in results:
                        if isinstance(result, Exception):
                            logger.error("download task failed: %s", result)
            except asyncio.CancelledError:
                async with progress_ctx.context_lock() as progress:
                    progress.status = DownloadStatus.CANCELLED
                    progress.updated_at = time.time()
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
        finally:
            async with self._lock:
                self._pause_signals.pop(gallery_id, None)
            _release_semaphore()

    async def _on_download_image_error(
        self,
        gallery_id: int,
        error: Exception,
        *,
        telemetry: TransferTelemetry | None = None,
        bytes_added: int = 0,
    ):
        """Handle errors during image download."""
        async with self._lock:
            progress_ctx = self._progress.get(gallery_id)

        if not progress_ctx:
            return

        if _is_stale_cdn_error(error):
            async with self._lock:
                self._saw_stale_cdn_error[gallery_id] = True

        checkpoint_item: DownloadQueueItemDto | None = None
        async with progress_ctx.context_lock() as progress:
            progress.failed_images += 1
            progress.error = str(error)
            progress.apply_telemetry(telemetry, bytes_added=bytes_added)
            progress.updated_at = time.time()
            logger.error(
                "error downloading image for gallery ID %d: %s",
                progress.gallery_id,
                error,
            )
            _finalize_progress_status(progress)
            if progress.status in (DownloadStatus.PENDING, DownloadStatus.DOWNLOADING, DownloadStatus.PAUSED):
                checkpoint_item = progress.to_queue_item(active=True)
        if checkpoint_item is not None:
            await self._persist_progress_checkpoint(checkpoint_item)

    async def _on_download_image_complete(
        self,
        gallery_id: int,
        *,
        telemetry: TransferTelemetry | None = None,
        bytes_added: int = 0,
    ):
        """Callback for when a download task is completed."""
        async with self._lock:
            progress_ctx = self._progress.get(gallery_id)

        if not progress_ctx:
            return

        checkpoint_item: DownloadQueueItemDto | None = None
        async with progress_ctx.context_lock() as progress:
            progress.downloaded_images += 1
            progress.apply_telemetry(telemetry, bytes_added=bytes_added)
            progress.updated_at = time.time()
            _finalize_progress_status(progress)
            if progress.status in (DownloadStatus.PENDING, DownloadStatus.DOWNLOADING, DownloadStatus.PAUSED):
                checkpoint_item = progress.to_queue_item(active=True)
        if checkpoint_item is not None:
            await self._persist_progress_checkpoint(checkpoint_item)

    def _is_nonempty_file(self, file_path: Path) -> bool:
        try:
            return file_path.is_file() and file_path.stat().st_size > 0
        except OSError:
            return False

    def _copy_cache_file_atomic(self, cache_file: Path, dest_path: Path, tmp_path: Path) -> bool:
        try:
            shutil.copy2(cache_file, tmp_path)
            if not self._is_nonempty_file(tmp_path):
                tmp_path.unlink(missing_ok=True)
                return False
            tmp_path.replace(dest_path)
            return True
        except Exception:
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            raise

    async def _download_image(self, page_path: str, page_number: int, ext: str, path: Path, gallery_id: int) -> None:
        async with self._acquire_when_unpaused(self._image_semaphore, gallery_id):
            if await asyncio.to_thread(self._is_nonempty_file, path):
                logger.debug("image already exists: %s", path)
                existing_size = 0
                with suppress(OSError):
                    existing_size = (await asyncio.to_thread(path.stat)).st_size
                await self._on_download_image_complete(gallery_id, bytes_added=existing_size)
                return

            with suppress(OSError):
                if await asyncio.to_thread(path.is_file):
                    logger.warning("removing empty image file before redownload: %s", path)
                    await anyio.Path(path).unlink(missing_ok=True)

            tmp_path = path.with_suffix(path.suffix + ".tmp")
            cache_file = Path(Config.cache_path) / "galleries" / str(gallery_id) / f"{page_number}.{ext}"
            if await asyncio.to_thread(self._is_nonempty_file, cache_file):
                try:
                    logger.info("utilizing cached image for gallery %d page %d", gallery_id, page_number)
                    copied = await asyncio.to_thread(self._copy_cache_file_atomic, cache_file, path, tmp_path)
                    if copied:
                        copied_size = 0
                        with suppress(OSError):
                            copied_size = (await asyncio.to_thread(path.stat)).st_size
                        await self._on_download_image_complete(gallery_id, bytes_added=copied_size)
                        return
                    logger.warning("cached image copy was empty for gallery %d page %d", gallery_id, page_number)
                except Exception as e:
                    logger.error("failed to copy image from cache: %s", e)

            written_bytes = 0
            telemetry = TransferTelemetry()
            try:
                client = NhentaiClientWithCache()

                with capture_transfer_telemetry() as telemetry:
                    async with await anyio.open_file(tmp_path, "wb") as f:
                        async for chunk in client.get_page_image_stream(page_path):
                            await f.write(chunk)
                            written_bytes += len(chunk)

                if written_bytes > 0:
                    await anyio.Path(tmp_path).replace(path)
                    logger.debug("successfully downloaded page %d for gallery %d", page_number, gallery_id)
                    await self._on_download_image_complete(
                        gallery_id,
                        telemetry=telemetry,
                        bytes_added=written_bytes,
                    )
                    return
                with suppress(Exception):
                    await anyio.Path(tmp_path).unlink(missing_ok=True)
                raise ValueError("received empty image stream")
            except asyncio.CancelledError:
                with suppress(Exception):
                    await anyio.Path(tmp_path).unlink(missing_ok=True)
                raise
            except Exception as e:
                with suppress(Exception):
                    await anyio.Path(tmp_path).unlink(missing_ok=True)
                await self._on_download_image_error(
                    gallery_id,
                    e,
                    telemetry=telemetry,
                    bytes_added=written_bytes,
                )

    async def _remove_progress_and_task(self, gallery_id: int) -> None:
        snapshot: DownloadQueueItemDto | None = None
        preserve_paused_row = False
        async with self._lock:
            is_shutdown_entry = self._shutting_down and gallery_id in self._shutdown_persisted_ids
            progress_ctx = self._progress.get(gallery_id)
            if progress_ctx is not None:
                async with progress_ctx.context_lock() as progress:
                    progress.updated_at = time.time()
                    preserve_paused_row = is_shutdown_entry and progress.status != DownloadStatus.COMPLETED
                    if not preserve_paused_row:
                        progress.mark_finished()
                        snapshot = progress.to_queue_item(active=False)
                if not preserve_paused_row and snapshot is not None:
                    self._history.pop(gallery_id, None)
                    self._history[gallery_id] = snapshot
                    while len(self._history) > _MAX_HISTORY_SIZE:
                        self._history.popitem(last=False)
            self._progress.pop(gallery_id, None)
            self._tasks.pop(gallery_id, None)
            self._paused_events.pop(gallery_id, None)
            self._pause_signals.pop(gallery_id, None)
            self._gallery_paths.pop(gallery_id, None)
            self._payloads.pop(gallery_id, None)
            self._last_checkpoint_monotonic.pop(gallery_id, None)
            self._saw_stale_cdn_error.pop(gallery_id, None)
        if snapshot is not None and not preserve_paused_row:
            await self._persist_job_snapshot(snapshot)
            if snapshot["status"] in ("completed", "partial", "failed", "cancelled"):
                await self._emit_event(snapshot["status"], snapshot)

    async def shutdown(self, wait: bool = True) -> None:
        """shutdown the download pool and cancel all running tasks"""
        logger.info("shutting down download pool...")

        to_persist: list[tuple[DownloadQueueItemDto, GalleryDetailResponse]] = []
        async with self._lock:
            self._shutting_down = True
            self._shutdown_persisted_ids.clear()
            for gallery_id, progress_ctx in self._progress.items():
                payload = self._payloads.get(gallery_id)
                if payload is not None:
                    async with progress_ctx.context_lock() as progress:
                        if progress.status in (
                            DownloadStatus.PENDING,
                            DownloadStatus.DOWNLOADING,
                            DownloadStatus.PAUSED,
                        ):
                            progress.mark_paused()
                            paused_item = progress.to_queue_item(active=True)
                            paused_item["status"] = "paused"
                            paused_item["updatedAt"] = time.time()
                            to_persist.append((paused_item, payload))
                            self._shutdown_persisted_ids.add(gallery_id)

        for item, payload in to_persist:
            await self._persist_job_snapshot(item, payload=payload)
            await self._emit_event("paused", item)

        async with self._lock:
            self._queue_paused.set()
            for event in self._paused_events.values():
                event.set()
            for signal in self._pause_signals.values():
                signal.set()
            active_tasks = [task for task in self._tasks.values() if not task.done()]
            active_save_tasks = [task for task in self._save_tasks.values() if not task.done()]
            for task in active_tasks:
                task.cancel()

        if wait and active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)

        if wait:
            async with self._lock:
                remaining_saves = [task for task in self._save_tasks.values() if not task.done()]
            all_saves = list({*active_save_tasks, *remaining_saves})
            if all_saves:
                await asyncio.gather(*all_saves, return_exceptions=True)
            async with self._lock:
                self._tasks.clear()
                self._progress.clear()
                self._reserved.clear()
                self._cancelled_reserved.clear()
                self._paused_events.clear()
                self._pause_signals.clear()
                self._gallery_paths.clear()
                self._payloads.clear()
                self._shutdown_persisted_ids.clear()
                self._last_checkpoint_monotonic.clear()
                self._saw_stale_cdn_error.clear()
                self._prune_stale_pending.clear()

        logger.info("download pool shutdown complete")

    def _sync_save_cbz(self, info: GalleryDetailResponse, gallery_path: Path, remove_images: bool = True) -> None:
        if not gallery_path.exists():
            raise FileNotFoundError(f"gallery path does not exist: {gallery_path}")

        file_path = gallery_path / f"{info['id']}.cbz"
        tmp_path = file_path.with_suffix(".cbz.tmp")
        img_dir = gallery_path / str(info["id"])
        if file_path.exists():
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            if remove_images:
                self._remove_image_dir(img_dir)
            logger.info("cbz file already exists: %s", file_path)
            return

        if not img_dir.is_dir():
            raise FileNotFoundError(f"image directory does not exist for gallery {info['id']}: {img_dir}")
        try:
            with zipfile.ZipFile(tmp_path, "w") as cbz_zip:
                total_images = 0
                for img_file in sorted(img_dir.iterdir(), key=lambda p: image_sort_key(p.name)):
                    if (
                        img_file.is_file()
                        and img_file.stem.isascii()
                        and img_file.stem.isdigit()
                        and img_file.suffix.lower().lstrip(".") in SUPPORTED_IMAGE_TYPES
                        and img_file.stat().st_size > 0
                    ):
                        cbz_zip.write(img_file, img_file.name)
                        total_images += 1

                if total_images == 0:
                    raise ValueError(f"no supported image files found for gallery {info['id']}")

                with cbz_zip.open("ComicInfo.xml", "w") as f:
                    xml_writer = XMLIOWriter()
                    xml_writer.from_gallery_info(info, folder=img_dir.parent.name, page_count=total_images)
                    xml_writer.write_to_file(f)
            tmp_path.replace(file_path)
        except Exception:
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            raise

        if remove_images:
            logger.info("removing images after conversion to cbz")
            self._remove_image_dir(img_dir)

    async def _mark_saved_completed_unlocked(
        self,
        gallery_id: int,
        expected_ctx: DownloadProgressWithLock | None,
    ) -> None:
        if expected_ctx is not None and self._progress.get(gallery_id) is expected_ctx:
            async with expected_ctx.context_lock() as progress:
                progress.status = DownloadStatus.COMPLETED
                progress.updated_at = time.time()
            return
        if expected_ctx is None and gallery_id in self._progress:
            return
        existing = self._history.get(gallery_id)
        if existing is not None and existing["status"] == _status_label(DownloadStatus.CANCELLED):
            self._history[gallery_id] = {
                **existing,
                "status": _status_label(DownloadStatus.COMPLETED),
                "updatedAt": time.time(),
            }

    def _log_detached_save_exception(self, gallery_id: int, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("background CBZ save failed for gallery ID %d: %s", gallery_id, exc)

    async def save_cbz(
        self,
        info: GalleryDetailResponse,
        remove_images: bool = True,
        *,
        progress_ctx: DownloadProgressWithLock | None = None,
        save_outcome: dict[str, bool] | None = None,
    ) -> None:
        gallery_id = info["id"]
        gallery_title_parsed, _ = _resolve_gallery_title(info)

        tags_list = info.get("tags", [])
        languages = [t["name"] for t in tags_list if t.get("type") == "language" and t.get("name") != "translated"]
        gallery_language = languages[0] if languages else "english"

        gallery_path, scan_callback = await make_gallery_path(
            gallery_title=gallery_title_parsed, gallery_language=gallery_language, cache=True
        )

        # keep the worker task uncancelled under shield so cancel and shutdown await real thread exit
        save_task: asyncio.Task[None] | None = None
        cancelled_during_save = False

        async def _run_save() -> None:
            try:
                await asyncio.to_thread(
                    self._sync_save_cbz,
                    info,
                    gallery_path,
                    remove_images,
                )
                await scan_callback()
                async with self._lock:
                    if save_outcome is not None:
                        save_outcome["succeeded"] = True
                    if cancelled_during_save:
                        await self._mark_saved_completed_unlocked(gallery_id, progress_ctx)
            finally:
                async with self._lock:
                    if self._save_tasks.get(gallery_id) is save_task:
                        self._save_tasks.pop(gallery_id, None)

        save_task = asyncio.create_task(_run_save())
        save_task.add_done_callback(lambda t, gid=gallery_id: self._log_detached_save_exception(gid, t))
        async with self._lock:
            self._save_tasks[gallery_id] = save_task

        try:
            await asyncio.shield(save_task)
        except asyncio.CancelledError:
            cancelled_during_save = True
            raise

    async def _convert_task(self, progress_ctx: DownloadProgressWithLock, info: GalleryDetailResponse) -> str:
        gallery_id = info["id"]
        save_outcome: dict[str, bool] = {"succeeded": False}
        try:
            started_item: DownloadQueueItemDto | None = None
            async with progress_ctx.context_lock() as progress:
                if progress.status == DownloadStatus.CANCELLED:
                    return "cancelled"
                if progress.status == DownloadStatus.PENDING:
                    progress.status = DownloadStatus.DOWNLOADING
                    progress.mark_started()
                    progress.updated_at = time.time()
                    started_item = progress.to_queue_item(active=True)
            if started_item is not None:
                await self._emit_event("started", started_item)
            await self.save_cbz(info, progress_ctx=progress_ctx, save_outcome=save_outcome)
            async with progress_ctx.context_lock() as progress:
                progress.downloaded_images = progress.total_images
                progress.status = DownloadStatus.COMPLETED
                progress.updated_at = time.time()
            return "converted"
        except UnsupportedLanguageError as e:
            logger.error("unsupported gallery language for ID %d: %s", gallery_id, e)
            async with progress_ctx.context_lock() as progress:
                progress.status = DownloadStatus.FAILED
                progress.error = str(e)
                progress.updated_at = time.time()
            return "unsupported_language"
        except ValueError as e:
            logger.error("invalid archive content for gallery ID %d: %s", gallery_id, e)
            async with progress_ctx.context_lock() as progress:
                progress.status = DownloadStatus.FAILED
                progress.error = str(e)
                progress.updated_at = time.time()
            return "no_images"
        except asyncio.CancelledError:
            async with progress_ctx.context_lock() as progress:
                if save_outcome["succeeded"]:
                    progress.downloaded_images = progress.total_images
                    progress.status = DownloadStatus.COMPLETED
                else:
                    progress.status = DownloadStatus.CANCELLED
                progress.updated_at = time.time()
            raise
        except Exception as e:
            logger.error("failed to convert gallery ID %d to CBZ: %s", gallery_id, e)
            async with progress_ctx.context_lock() as progress:
                progress.status = DownloadStatus.FAILED
                progress.error = str(e)
                progress.updated_at = time.time()
            raise
        finally:
            await self._remove_progress_and_task(gallery_id)

    async def _acquire_add_reservation(self, gallery_id: int, *, reservation_held: bool) -> tuple[str | None, bool]:
        async with self._lock:
            if self._shutting_down:
                logger.info("download pool is shutting down, skipping gallery ID %d", gallery_id)
                return "cancelled", False
            if gallery_id in self._progress or (not reservation_held and gallery_id in self._reserved):
                logger.info(
                    "gallery ID %d is already being downloaded, skipping submission",
                    gallery_id,
                )
                return "already_downloading", False
            max_queue = Config.download_max_queue_size
            if max_queue > 0:
                occupied = len(self._progress) + len(self._reserved) - (1 if gallery_id in self._reserved else 0)
                if occupied >= max_queue:
                    logger.warning(
                        "download queue is full (%d/%d), rejecting gallery ID %d",
                        occupied,
                        max_queue,
                        gallery_id,
                    )
                    return "queue_full", False
            if gallery_id not in self._reserved:
                # reserve gallery id so concurrent add calls skip without holding global lock across I/O
                self._reserved.add(gallery_id)
                return None, True
            return None, False

    def _can_start_unlocked(self, gallery_id: int) -> str | None:
        if self._shutting_down or gallery_id in self._cancelled_reserved:
            self._cancelled_reserved.discard(gallery_id)
            return "cancelled"
        if gallery_id in self._progress:
            logger.info(
                "gallery ID %d is already being downloaded, skipping submission",
                gallery_id,
            )
            return "already_downloading"
        return None

    async def _check_gallery_status(
        self,
        gallery_id: int,
        status_info: GalleryDetailResponse,
    ) -> tuple[FileStatus | None, str | None]:
        try:
            return await check_file_status_gallery(gallery_info=status_info), None
        except UnsupportedLanguageError as e:
            logger.error("unsupported gallery language for ID %d: %s", gallery_id, e)
            return None, "unsupported_language"
        except ValueError as e:
            logger.error("invalid gallery path for ID %d: %s", gallery_id, e)
            return None, "invalid_title"

    async def _enqueue_job(
        self,
        gallery_id: int,
        progress_ctx: DownloadProgressWithLock,
        info: GalleryDetailResponse,
        *,
        convert_only: bool,
    ) -> str:
        async with self._lock:
            blocked = self._can_start_unlocked(gallery_id)
            if blocked is not None:
                return blocked
            async with progress_ctx.context_lock() as progress:
                if not self._queue_paused.is_set():
                    pause_event = self._paused_events.get(gallery_id)
                    if pause_event is None:
                        pause_event = asyncio.Event()
                        self._paused_events[gallery_id] = pause_event
                    pause_event.clear()
                    progress.status = DownloadStatus.PAUSED
                    progress.mark_paused()
                queued_item = progress.to_queue_item(active=True)
            # publish progress before queued callbacks so pause_all and cancel see the job
            self._progress[gallery_id] = progress_ctx
            self._payloads[gallery_id] = info

        await self._persist_job_snapshot(queued_item, payload=info)
        async with self._lock:
            if self._progress.get(gallery_id) is not progress_ctx:
                return "cancelled"
        await self._emit_event("queued", queued_item)

        paused_to_emit: DownloadQueueItemDto | None = None
        async with self._lock:
            if self._progress.get(gallery_id) is not progress_ctx or self._shutting_down:
                return "cancelled"
            if gallery_id in self._cancelled_reserved:
                self._cancelled_reserved.discard(gallery_id)
                return "cancelled"
            if gallery_id in self._tasks:
                return "converting" if convert_only else "started"
            async with progress_ctx.context_lock() as progress:
                if progress.status == DownloadStatus.CANCELLED:
                    return "cancelled"
                if progress.status == DownloadStatus.PAUSED or not self._queue_paused.is_set():
                    if progress.status != DownloadStatus.PAUSED:
                        pause_event = self._paused_events.get(gallery_id)
                        if pause_event is None:
                            pause_event = asyncio.Event()
                            self._paused_events[gallery_id] = pause_event
                        pause_event.clear()
                        progress.status = DownloadStatus.PAUSED
                        progress.mark_paused()
                        progress.updated_at = time.time()
                        paused_to_emit = progress.to_queue_item(active=True)
                    result_status = "paused"
                else:
                    coro = (
                        self._convert_task(progress_ctx, info)
                        if convert_only
                        else self._download_task(progress_ctx, info)
                    )
                    self._tasks[gallery_id] = asyncio.create_task(coro)
                    result_status = "converting" if convert_only else "started"

        if paused_to_emit is not None:
            await self._persist_job_snapshot(paused_to_emit, payload=info)
            await self._emit_event("paused", paused_to_emit)
        return result_status

    async def add(self, info: GalleryDetailResponse, *, reservation_held: bool = False) -> str:
        """submit a download task for the given gallery information"""
        gallery_id = info["id"]
        early_result, owns_reservation = await self._acquire_add_reservation(
            gallery_id,
            reservation_held=reservation_held,
        )
        if early_result is not None:
            return early_result

        try:
            pages = info.get("pages", [])
            if not pages:
                logger.error("gallery ID %d has no pages metadata, skipping download", gallery_id)
                return "no_pages"

            title_dict = info.get("title", {})
            raw_title = title_dict.get("english") or title_dict.get("japanese") or title_dict.get("pretty") or ""
            resolved_title, used_fallback = _resolve_gallery_title(info)
            status_info: GalleryDetailResponse = info
            if used_fallback:
                status_info = cast(
                    "GalleryDetailResponse",
                    {
                        **info,
                        "title": {**title_dict, "english": resolved_title["main_title"]},
                    },
                )

            file_status, status_error = await self._check_gallery_status(gallery_id, status_info)
            if status_error is not None:
                return status_error

            if file_status == FileStatus.CONVERTED:
                logger.info(
                    "gallery ID %d is already converted to CBZ, skipping download",
                    gallery_id,
                )
                return "already_downloaded"

            progress_ctx = DownloadProgressWithLock(
                gallery_id=gallery_id,
                gallery_title=raw_title or resolved_title["main_title"],
                total_images=len(pages),
                status=DownloadStatus.PENDING,
            )

            convert_only = file_status == FileStatus.COMPLETED
            if convert_only:
                logger.info("gallery ID %d is already downloaded, converting to CBZ", gallery_id)
            return await self._enqueue_job(gallery_id, progress_ctx, info, convert_only=convert_only)
        finally:
            async with self._lock:
                self._cancelled_reserved.discard(gallery_id)
                if owns_reservation:
                    self._reserved.discard(gallery_id)

    async def _try_refresh_stale_metadata(
        self,
        progress_ctx: DownloadProgressWithLock,
        gallery_id: int,
    ) -> GalleryDetailResponse | None:
        client = NhentaiClientWithCache()
        while True:
            await self._wait_if_paused(gallery_id)
            async with progress_ctx.context_lock() as progress:
                if progress.status == DownloadStatus.CANCELLED:
                    return None
                if progress.stale_refresh_attempts >= _MAX_STALE_REFRESH_ATTEMPTS:
                    progress.status = DownloadStatus.FAILED
                    progress.error = _STALE_CDN_EXHAUSTED_ERROR
                    progress.updated_at = time.time()
                    return None
                progress.stale_refresh_attempts += 1
                attempt = progress.stale_refresh_attempts
                progress.status = DownloadStatus.DOWNLOADING
                progress.error = f"stale CDN metadata; refreshing gallery ({attempt}/{_MAX_STALE_REFRESH_ATTEMPTS})"
                progress.updated_at = time.time()
                snapshot = progress.to_queue_item(active=True)

            await self._persist_job_snapshot(snapshot)
            refreshed = await client.get_gallery(gallery_id, bypass_cache=True)
            refreshed_pages = refreshed.get("pages") if refreshed is not None else None
            if refreshed is not None and refreshed_pages:
                async with self._lock:
                    self._payloads[gallery_id] = refreshed
                    async with progress_ctx.context_lock() as progress:
                        if progress.status == DownloadStatus.CANCELLED:
                            return None
                        progress.total_images = len(refreshed_pages)
                        progress.downloaded_images = 0
                        progress.failed_images = 0
                        progress.bytes_downloaded = 0
                        progress.error = None
                        progress.updated_at = time.time()
                        refreshed_snapshot = progress.to_queue_item(active=True)
                await self._persist_job_snapshot(refreshed_snapshot, payload=refreshed)
                logger.info(
                    "refreshed stale metadata for gallery ID %d (attempt %d/%d)",
                    gallery_id,
                    attempt,
                    _MAX_STALE_REFRESH_ATTEMPTS,
                )
                await self._wait_if_paused(gallery_id)
                async with progress_ctx.context_lock() as progress:
                    if progress.status == DownloadStatus.CANCELLED:
                        return None
                return refreshed
            logger.warning(
                "stale metadata refresh returned no pages for gallery ID %d (attempt %d/%d)",
                gallery_id,
                attempt,
                _MAX_STALE_REFRESH_ATTEMPTS,
            )
            if attempt < _MAX_STALE_REFRESH_ATTEMPTS:
                delay = _STALE_REFRESH_BACKOFF_SECONDS * (2 ** (attempt - 1))
                if delay > 0:
                    await asyncio.sleep(delay)

    async def _download_task(self, progress_ctx: DownloadProgressWithLock, info: GalleryDetailResponse) -> None:
        gallery_id = info["id"]
        current_info = info
        save_outcome: dict[str, bool] = {"succeeded": False}
        try:
            while True:
                async with self._lock:
                    self._saw_stale_cdn_error.pop(gallery_id, None)
                await self._download(progress_ctx, current_info)
                async with self._lock:
                    saw_stale = self._saw_stale_cdn_error.pop(gallery_id, False)
                async with progress_ctx.context_lock() as progress:
                    status = progress.status

                if saw_stale and status in (DownloadStatus.FAILED, DownloadStatus.MISSING):
                    refreshed = await self._try_refresh_stale_metadata(progress_ctx, gallery_id)
                    if refreshed is None:
                        return
                    current_info = refreshed
                    async with self._lock:
                        self._prune_stale_pending.add(gallery_id)
                    continue

                if status == DownloadStatus.COMPLETED:
                    try:
                        await self.save_cbz(current_info, progress_ctx=progress_ctx, save_outcome=save_outcome)
                    except Exception as e:
                        logger.error("failed to save CBZ for gallery ID %d: %s", gallery_id, e)
                        async with progress_ctx.context_lock() as progress:
                            progress.status = DownloadStatus.FAILED
                            progress.error = str(e)
                            progress.updated_at = time.time()
                return
        except asyncio.CancelledError:
            async with progress_ctx.context_lock() as progress:
                progress.status = DownloadStatus.COMPLETED if save_outcome["succeeded"] else DownloadStatus.CANCELLED
                progress.updated_at = time.time()
            raise
        except Exception as e:
            logger.error("download task crashed for gallery ID %d: %s", gallery_id, e)
            async with progress_ctx.context_lock() as progress:
                progress.status = DownloadStatus.FAILED
                progress.error = str(e)
                progress.updated_at = time.time()
        finally:
            await self._remove_progress_and_task(gallery_id)

    async def cancel(self, gallery_id: int, wait: bool = True, *, delete_artifacts: bool = False) -> bool:
        async with self._lock:
            progress_ctx = self._progress.get(gallery_id)
            task = self._tasks.get(gallery_id)
            save_task = self._save_tasks.get(gallery_id)
            recorded_img_dir = self._gallery_paths.get(gallery_id)
            pause_event = self._paused_events.get(gallery_id)
            if pause_event is not None:
                pause_event.set()
            if not progress_ctx and not task and not save_task:
                if gallery_id in self._reserved:
                    self._cancelled_reserved.add(gallery_id)
                    logger.info("marked reserved gallery ID %d as cancelled", gallery_id)
                    return True
                return False

        cancelled = False
        if progress_ctx:
            async with progress_ctx.context_lock() as progress:
                if progress.status in (DownloadStatus.PENDING, DownloadStatus.DOWNLOADING, DownloadStatus.PAUSED):
                    progress.status = DownloadStatus.CANCELLED
                    progress.updated_at = time.time()
                    cancelled = True

        if task and not task.done():
            task.cancel()
            cancelled = True

        if wait and task is not None:
            await asyncio.gather(task, return_exceptions=True)
        elif cancelled and progress_ctx is not None and (task is None or task.done()):
            await self._remove_progress_and_task(gallery_id)

        pending_saves: list[asyncio.Task[None]] = []
        if wait:
            async with self._lock:
                latest_save_task = self._save_tasks.get(gallery_id)
            pending_saves = [t for t in {save_task, latest_save_task} if t is not None and not t.done()]
            if pending_saves:
                await asyncio.gather(*pending_saves, return_exceptions=True)

        if cancelled and delete_artifacts and wait and recorded_img_dir is not None:
            await asyncio.to_thread(shutil.rmtree, recorded_img_dir, True)

        if cancelled:
            logger.info("cancelled download for gallery ID %d", gallery_id)
        return cancelled

    async def cancel_all(self, *, wait: bool = True, delete_artifacts: bool = False) -> list[int]:
        async with self._lock:
            target_ids = list(
                dict.fromkeys(
                    [
                        *self._progress.keys(),
                        *self._tasks.keys(),
                        *self._save_tasks.keys(),
                        *self._reserved,
                    ]
                )
            )
        if not target_ids:
            return []
        if not wait:
            return [gid for gid in target_ids if await self.cancel(gid, wait=False, delete_artifacts=delete_artifacts)]
        results = await asyncio.gather(
            *(self.cancel(gallery_id, wait=True, delete_artifacts=delete_artifacts) for gallery_id in target_ids)
        )
        return [gid for gid, did_cancel in zip(target_ids, results, strict=False) if did_cancel]

    def _is_active_unlocked(self, gallery_id: int) -> bool:
        return (
            gallery_id in self._reserved
            or gallery_id in self._progress
            or (gallery_id in self._tasks and not self._tasks[gallery_id].done())
            or (gallery_id in self._save_tasks and not self._save_tasks[gallery_id].done())
        )

    @asynccontextmanager
    async def reserve(self, gallery_id: int):
        """reserve a gallery ID while no download, conversion, or save is active"""
        async with self._lock:
            if self._is_active_unlocked(gallery_id):
                yield False
                return
            self._reserved.add(gallery_id)
        try:
            yield True
        finally:
            async with self._lock:
                self._cancelled_reserved.discard(gallery_id)
                self._reserved.discard(gallery_id)

    async def is_active(self, gallery_id: int) -> bool:
        """Return whether a download, conversion, or save is active for the gallery."""
        async with self._lock:
            return self._is_active_unlocked(gallery_id)

    async def get_progress(self, gallery_id: int) -> DownloadProgressWithLock | None:
        """Get download progress for a specific gallery."""
        async with self._lock:
            return self._progress.get(gallery_id)

    async def get_latest_status(self, gallery_id: int) -> DownloadQueueItemDto | None:
        async with self._lock:
            progress_ctx = self._progress.get(gallery_id)
            if progress_ctx is not None:
                async with progress_ctx.context_lock() as progress:
                    return progress.to_queue_item(active=True)
            return self._history.get(gallery_id)

    async def list_progress(
        self,
        *,
        status: str | None = None,
        include_history: bool = True,
    ) -> tuple[list[DownloadQueueItemDto], int, int]:
        """return active and optional recent history queue entries with counts"""
        async with self._lock:
            active_entries = list(self._progress.items())
            history_entries = list(reversed(self._history.values())) if include_history else []

        active_items: list[DownloadQueueItemDto] = []
        active_ids: set[int] = set()
        for gallery_id, progress_ctx in active_entries:
            active_ids.add(gallery_id)
            async with progress_ctx.context_lock() as progress:
                active_items.append(progress.to_queue_item(active=True))

        history_items = [item for item in history_entries if int(item["seriesId"]) not in active_ids]
        combined = active_items + history_items

        if status is not None:
            normalized = status.strip().lower()
            combined = [item for item in combined if item["status"] == normalized]
            active_count = sum(1 for item in combined if item["active"])
            history_count = len(combined) - active_count
            return combined, active_count, history_count

        return combined, len(active_items), len(history_items)

    async def get_failed_history_ids(self) -> list[int]:
        async with self._lock:
            return [gid for gid, item in self._history.items() if item["status"] == "failed"]

    async def clear_history_async(self) -> int:
        async with self._lock:
            count = len(self._history)
            self._history.clear()
        await self._delete_persisted_history()
        return count

    def clear_history(self) -> None:
        """clear recorded download history entries"""
        self._history.clear()
