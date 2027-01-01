from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from ..client.nhentai import NhentaiClientWithCache
from ..config import Config
from ..downloader import DownloadPool
from ..manga import GalleryScanner, rewrite_cbz_comic_info
from .cache import KeyValueCacheManager, MetadataCacheManager
from .logger import get_logger
from .singleton import Singleton

logger = get_logger(__name__)


def _prune_files_sync(
    cache_galleries_dir: Path,
    referenced_paths: set[str],
    max_age_seconds: int | None,
) -> tuple[int, int, int]:
    if not cache_galleries_dir.exists():
        return 0, 0, 0

    now = time.time()
    removed_files = 0
    freed_bytes = 0
    removed_dirs = 0

    for entry in list(cache_galleries_dir.rglob("*")):
        if not entry.is_file():
            continue
        try:
            resolved_str = str(entry.resolve())
            stat = entry.stat()
            is_unreferenced = resolved_str not in referenced_paths
            is_too_old = max_age_seconds is not None and (now - stat.st_mtime) > max_age_seconds
            if is_unreferenced or is_too_old:
                entry.unlink()
                removed_files += 1
                freed_bytes += stat.st_size
        except OSError as exc:
            logger.warning("failed to prune cache file %s: %s", entry, exc)

    # remove empty directories deepest-first
    subdirs = sorted(
        (p for p in cache_galleries_dir.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True
    )
    for subdir in subdirs:
        try:
            if not any(subdir.iterdir()):
                subdir.rmdir()
                removed_dirs += 1
        except OSError:
            pass

    return removed_files, freed_bytes, removed_dirs


async def prune_disk_cache(max_age_seconds: int | None = None) -> dict[str, int]:
    """purge expired KV cache entries and unreferenced or expired files under Config.cache_path"""
    kv = KeyValueCacheManager()
    expired_kv = await kv.discard_expired_all()

    raw_values = await kv.list_values_by_types(("image", "thumbnail"))
    referenced_paths: set[str] = set()
    for raw in raw_values:
        if raw:
            with suppress(OSError):
                referenced_paths.add(str(Path(raw).resolve()))

    cache_galleries_dir = Path(Config.cache_path) / "galleries"
    removed_files, freed_bytes, removed_dirs = await asyncio.to_thread(
        _prune_files_sync,
        cache_galleries_dir,
        referenced_paths,
        max_age_seconds,
    )
    logger.info(
        "cache prune finished: expired_kv=%d removed_files=%d freed_bytes=%d removed_dirs=%d",
        expired_kv,
        removed_files,
        freed_bytes,
        removed_dirs,
    )
    return {
        "expiredKvEntries": expired_kv,
        "removedFiles": removed_files,
        "freedBytes": freed_bytes,
        "removedDirs": removed_dirs,
    }


async def refresh_stale_offline_metadata(
    *,
    max_age_seconds: int = 604800,
    limit: int = 10,
    delay_seconds: float = 1.0,
) -> dict[str, Any]:
    """refresh metadata and ComicInfo.xml for stale local CBZ galleries in rate-limited batches"""
    chapter_files = await GalleryScanner.chapter_files()
    if not chapter_files:
        return {
            "candidates": 0,
            "refreshed": 0,
            "skippedActive": 0,
            "failed": 0,
            "refreshedIds": [],
        }

    updated_map = await MetadataCacheManager().get_series_updated_at_map(list(chapter_files.keys()))
    now = time.time()
    stale: list[tuple[float, int]] = []
    for gid in chapter_files:
        updated_at = updated_map.get(gid, 0.0)
        if max_age_seconds == 0 or (now - updated_at) >= max_age_seconds:
            stale.append((updated_at, gid))

    # oldest metadata refreshed first
    stale.sort(key=lambda item: (item[0], item[1]))
    batch = stale[:limit]

    pool = DownloadPool()
    nh_client = NhentaiClientWithCache()
    refreshed_ids: list[str] = []
    skipped_active = 0
    failed = 0

    for idx, (_, gid) in enumerate(batch):
        async with pool.reserve(gid) as reserved:
            if not reserved:
                skipped_active += 1
                continue
            try:
                fresh = await nh_client.get_gallery(gid, bypass_cache=True)
                if fresh is None:
                    failed += 1
                else:
                    cbz_file = chapter_files[gid]
                    await asyncio.to_thread(rewrite_cbz_comic_info, cbz_file.path, fresh, cbz_file._info_file)
                    cbz_file.invalidate_info_cache()
                    await GalleryScanner.refresh_cbz_dir(cbz_file.path)
                    refreshed_ids.append(str(gid))
            except Exception as exc:
                logger.warning("batch metadata refresh failed for series %d: %s", gid, exc)
                failed += 1

        if delay_seconds > 0 and idx < len(batch) - 1:
            await asyncio.sleep(delay_seconds)

    logger.info(
        "batch metadata refresh finished: candidates=%d refreshed=%d skipped_active=%d failed=%d",
        len(batch),
        len(refreshed_ids),
        skipped_active,
        failed,
    )
    return {
        "candidates": len(batch),
        "refreshed": len(refreshed_ids),
        "skippedActive": skipped_active,
        "failed": failed,
        "refreshedIds": refreshed_ids,
    }


class MaintenanceScheduler(Singleton):
    """optional env-gated background scheduler for cache pruning and stale metadata refresh"""

    def __init__(self) -> None:
        super().__init__()
        self._tasks: list[asyncio.Task[None]] = []

    def start(self) -> None:
        if not Config.maintenance_enabled:
            logger.debug("background maintenance scheduler disabled (MAINTENANCE_ENABLED=false)")
            return
        if self._tasks and any(not t.done() for t in self._tasks):
            return
        self._tasks = [
            asyncio.create_task(self._prune_loop(), name="MaintenanceCachePrune"),
            asyncio.create_task(self._refresh_loop(), name="MaintenanceMetadataRefresh"),
        ]
        logger.info("started background maintenance scheduler")

    async def stop(self) -> None:
        tasks = [t for t in self._tasks if not t.done()]
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
            logger.info("stopped background maintenance scheduler")

    async def _prune_loop(self) -> None:
        while True:
            await asyncio.sleep(Config.cache_prune_interval_seconds)
            try:
                await prune_disk_cache()
            except Exception as exc:
                logger.warning("scheduled cache prune failed: %s", exc)

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(Config.metadata_refresh_interval_seconds)
            try:
                await refresh_stale_offline_metadata(
                    max_age_seconds=Config.metadata_refresh_max_age_seconds,
                    limit=Config.metadata_refresh_batch_limit,
                )
            except Exception as exc:
                logger.warning("scheduled metadata refresh failed: %s", exc)
