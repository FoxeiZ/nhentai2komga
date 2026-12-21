# pyright: reportPrivateUsage=false
from __future__ import annotations

import asyncio
import shutil
import time
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from sqlmodel import select

from src.client.nhentai import NhentaiClient
from src.config import Config
from src.downloader import DownloadPool
from src.manga import GalleryScanner
from src.models import Series
from src.utils.maintenance import MaintenanceScheduler
from src.utils.xml import ComicInfoXML

from .conftest import write_off_test_cbz

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

    from src.db import DatabaseManager
    from src.utils.cache import KeyValueCacheManager, MetadataCacheManager


async def test_prune_disk_cache(client: TestClient, kv_cache: KeyValueCacheManager) -> None:
    galleries_cache = Path(Config.cache_path) / "galleries"
    keep_dir = galleries_cache / "700001"
    orphan_dir = galleries_cache / "700002"
    keep_dir.mkdir(parents=True, exist_ok=True)
    orphan_dir.mkdir(parents=True, exist_ok=True)

    keep_file = keep_dir / "1.jpg"
    orphan_file = orphan_dir / "2.jpg"
    keep_file.write_bytes(b"keep-bytes")
    orphan_file.write_bytes(b"orphan-bytes")

    await kv_cache.put("image_700001_page_1", str(keep_file.resolve()), ttl=3600, type="image")
    await kv_cache.put("image_700002_page_2", str(orphan_file.resolve()), ttl=0.01, type="image")
    await asyncio.sleep(0.05)

    try:
        resp = client.post("/api/v1/maintenance/prune-cache")
        assert resp.status_code == 200
        body = resp.json()
        assert body["expiredKvEntries"] >= 1
        assert body["removedFiles"] >= 1
        assert body["freedBytes"] >= len(b"orphan-bytes")
        assert body["removedDirs"] >= 1
        assert keep_file.exists()
        assert not orphan_file.exists()
        assert not orphan_dir.exists()
    finally:
        await kv_cache.remove("image_700001_page_1", type="image")
        shutil.rmtree(keep_dir, ignore_errors=True)
        shutil.rmtree(orphan_dir, ignore_errors=True)


async def test_batch_metadata_refresh(
    client: TestClient,
    db_manager: DatabaseManager,
    cache_manager: MetadataCacheManager,
) -> None:
    gid_stale = 700010
    gid_fresh = 700011
    gid_active = 700012
    dirs: list[Path] = []
    for gid, title in (
        (gid_stale, "Stale Entry"),
        (gid_fresh, "Fresh Entry"),
        (gid_active, "Active Entry"),
    ):
        gdir = Path(Config.gallery_path) / "english" / f"maint_{gid}"
        dirs.append(gdir)
        detail = write_off_test_cbz(gdir / f"{gid}.cbz", gid, title=title, tag_name="old-tag")
        await cache_manager.save_series(detail)  # type: ignore[arg-type]

    async with db_manager.session_scope() as session:
        for gid, age in ((gid_stale, 100000), (gid_active, 200000)):
            row = (await session.exec(select(Series).where(Series.id == gid))).first()
            assert row is not None
            row.updated_at = time.time() - age

    GalleryScanner.clear_gallery_dirs()
    pool = DownloadPool()
    pool._reserved.add(gid_active)

    async def fake_get_gallery(gallery_id: int):
        return {
            "id": gallery_id,
            "media_id": f"m-{gallery_id}",
            "title": {"english": f"Refreshed {gallery_id}", "japanese": None, "pretty": f"Refreshed {gallery_id}"},
            "cover": {"path": "c.jpg", "width": 100, "height": 150},
            "thumbnail": {"path": "t.jpg", "width": 100, "height": 150},
            "scanlator": "",
            "upload_date": 1700000000,
            "tags": [
                {"id": 1, "type": "language", "name": "english", "slug": "english", "url": "/", "count": 1},
                {"id": 2, "type": "tag", "name": "new-voted-tag", "slug": "new-voted-tag", "url": "/", "count": 5},
            ],
            "num_pages": 2,
            "num_favorites": 1,
        }

    try:
        assert client.post("/api/v1/maintenance/refresh-metadata", params={"limit": 0}).status_code == 422

        with patch.object(NhentaiClient, "get_gallery", new_callable=AsyncMock, side_effect=fake_get_gallery):
            resp = client.post(
                "/api/v1/maintenance/refresh-metadata",
                params={"max_age_seconds": 3600, "limit": 10, "delay_seconds": 0.0},
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["candidates"] == 2
        assert body["refreshed"] == 1
        assert body["skippedActive"] == 1
        assert body["failed"] == 0
        assert body["refreshedIds"] == [str(gid_stale)]

        cbz_path = Path(Config.gallery_path) / "english" / f"maint_{gid_stale}" / f"{gid_stale}.cbz"
        with zipfile.ZipFile(cbz_path, "r") as zf:
            xml = ComicInfoXML.from_string(zf.read("ComicInfo.xml").decode("utf-8"))
        assert "new-voted-tag" in xml.tags
    finally:
        pool._reserved.discard(gid_active)
        for gdir in dirs:
            shutil.rmtree(gdir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()


async def test_maintenance_scheduler_opt_in() -> None:
    scheduler = MaintenanceScheduler()
    old_enabled = Config.get("MAINTENANCE_ENABLED")
    try:
        Config.set("MAINTENANCE_ENABLED", False)
        scheduler.start()
        assert scheduler._tasks == []

        Config.set("MAINTENANCE_ENABLED", True)
        scheduler.start()
        assert len(scheduler._tasks) == 2
        await scheduler.stop()
        assert scheduler._tasks == []
    finally:
        Config.set("MAINTENANCE_ENABLED", old_enabled)
        await scheduler.stop()
