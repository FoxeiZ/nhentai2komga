# pyright: reportPrivateUsage=false
from __future__ import annotations

import json
import logging
import shutil
import time
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from sqlmodel import select

from src.client.nhentai import NhentaiClient, NhentaiClientWithCache
from src.config import Config
from src.manga import GalleryScanner, _GalleryScanner
from src.models import Series
from src.routes.series import UNKNOWN_TIMESTAMP_ISO
from src.utils.xml import XMLIOWriter

from .conftest import write_off_test_cbz

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

    from src.db import DatabaseManager
    from src.utils.cache import MetadataCacheManager


async def test_offline_collection(client: TestClient) -> None:
    gid_en = 970001
    gid_jp = 970002
    dir_en = Path(Config.gallery_path) / "english" / "offline alpha"
    dir_jp = Path(Config.gallery_path) / "japanese" / "offline beta"
    dir_en.mkdir(parents=True, exist_ok=True)
    dir_jp.mkdir(parents=True, exist_ok=True)

    for gdir, gid, title, lang, tag_name, author_name in (
        (dir_en, gid_en, "Offline Alpha", "english", "color", "artist a"),
        (dir_jp, gid_jp, "Offline Beta", "japanese", "mono", "artist b"),
    ):
        info = {
            "id": gid,
            "media_id": str(gid),
            "title": {"english": title, "japanese": None, "pretty": title},
            "cover": {"path": "c.jpg", "width": 100, "height": 100},
            "thumbnail": {"path": "t.jpg", "width": 100, "height": 100},
            "upload_date": 1700000000,
            "tags": [
                {"id": 1, "type": "language", "name": lang, "slug": lang, "url": f"/language/{lang}/", "count": 1},
                {"id": 2, "type": "artist", "name": author_name, "slug": author_name, "url": "/", "count": 1},
                {"id": 3, "type": "tag", "name": tag_name, "slug": tag_name, "url": "/", "count": 1},
                {"id": 4, "type": "category", "name": "manga", "slug": "manga", "url": "/", "count": 1},
            ],
            "num_pages": 1,
            "num_favorites": 1,
        }
        with zipfile.ZipFile(gdir / f"{gid}.cbz", "w") as zf:
            zf.writestr("1.jpg", b"img")
            writer = XMLIOWriter()
            writer.from_gallery_info(info, folder=gdir.name, page_count=1)  # type: ignore[arg-type]
            with zf.open("ComicInfo.xml", "w") as f:
                writer.write_to_file(f)

    GalleryScanner.clear_gallery_dirs()
    with (
        patch.object(NhentaiClientWithCache, "get_homepage_paginated", new_callable=AsyncMock) as mock_home,
        patch.object(NhentaiClientWithCache, "search_paginated", new_callable=AsyncMock) as mock_search,
    ):
        cols = client.get("/api/v1/collections")
        assert cols.status_code == 200
        col_list = cols.json()["content"]
        assert len(col_list) == 1
        assert col_list[0]["id"] == "offline"
        assert {str(gid_en), str(gid_jp)}.issubset(set(col_list[0]["seriesIds"]))

        assert client.get("/api/v1/collections/offline").status_code == 200
        assert client.get("/api/v1/collections/missing").status_code == 404

        off_all = client.get("/api/v1/collections/offline/series", params={"page": 0, "size": 50})
        assert off_all.status_code == 200
        assert {str(gid_en), str(gid_jp)}.issubset({s["id"] for s in off_all.json()["content"]})

        off_en = client.get("/api/v1/collections/offline/series", params={"language": "en", "tag": "color"})
        assert off_en.status_code == 200
        assert [s["id"] for s in off_en.json()["content"]] == [str(gid_en)]

        off_tag = client.get("/api/v1/collections/offline/series", params={"tag": "mono"})
        assert [s["id"] for s in off_tag.json()["content"]] == [str(gid_jp)]

        via_series = client.get("/api/v1/series", params={"collection_id": "offline", "search": "Alpha"})
        assert via_series.status_code == 200
        assert [s["id"] for s in via_series.json()["content"]] == [str(gid_en)]

        mock_home.assert_not_called()
        mock_search.assert_not_called()

    shutil.rmtree(dir_en, ignore_errors=True)
    shutil.rmtree(dir_jp, ignore_errors=True)
    GalleryScanner.clear_gallery_dirs()


async def test_off01_stale_sqlite_fallback(db_manager: DatabaseManager, cache_manager: MetadataCacheManager) -> None:
    gid = 980001
    detail = {
        "id": gid,
        "media_id": f"m-{gid}",
        "title": {"english": "Stale Cache Gallery", "japanese": None, "pretty": "Stale Cache Gallery"},
        "cover": {"path": f"galleries/m-{gid}/cover.jpg", "width": 100, "height": 150},
        "thumbnail": {"path": f"galleries/m-{gid}/thumb.jpg", "width": 100, "height": 150},
        "scanlator": "",
        "upload_date": 1700000000,
        "tags": [
            {"id": 1, "type": "language", "name": "english", "slug": "english", "url": "/language/english/", "count": 1}
        ],
        "num_pages": 1,
        "num_favorites": 1,
    }
    await cache_manager.save_series(detail)  # type: ignore[arg-type]

    async with db_manager.session_scope() as session:
        row = (await session.exec(select(Series).where(Series.id == gid))).first()
        assert row is not None
        row.updated_at = time.time() - Config.cache_ttl_seconds - 120.0
        await session.commit()

    assert await cache_manager.get_series(gid, check_ttl=True) is None

    warnings_seen: list[str] = []

    class _WarnCapture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.levelno >= logging.WARNING:
                warnings_seen.append(record.getMessage())

    handler = _WarnCapture()
    client_logger = logging.getLogger("src.client.nhentai")
    client_logger.addHandler(handler)
    try:
        nh_client = NhentaiClientWithCache()
        with patch.object(NhentaiClient, "get_gallery", new_callable=AsyncMock, return_value=None):
            fallback = await nh_client.get_gallery(gid)
            assert fallback is not None
            assert fallback["id"] == gid
            assert any("stale SQLite cache" in msg for msg in warnings_seen)

            assert await nh_client.get_gallery(gid, bypass_cache=True) is None
    finally:
        client_logger.removeHandler(handler)


async def test_off02_series_detail_local_fallback(client: TestClient) -> None:
    gid = 980002
    gallery_dir = Path(Config.gallery_path) / "english" / "off02 fallback"
    cbz_path = gallery_dir / f"{gid}.cbz"
    write_off_test_cbz(cbz_path, gid, title="Off02 Local Series", tag_name="offline-tag")
    GalleryScanner.clear_gallery_dirs()

    with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=None):
        resp = client.get(f"/api/v1/series/{gid}")
        assert resp.status_code == 200
        dto = resp.json()
        assert dto["id"] == str(gid)
        assert dto["name"] == "Off02 Local Series"
        assert dto["libraryId"] == "lang-english"
        assert "tag: offline-tag" in dto["metadata"]["tags"]

        html_accept = client.get(f"/api/v1/series/{gid}", headers={"Accept": "text/html"})
        assert html_accept.status_code == 200
        assert "Off02 Local Series" in html_accept.text

        html_route = client.get(f"/api/v1/series/{gid}/html")
        assert html_route.status_code == 200
        assert "Off02 Local Series" in html_route.text

        assert client.get("/api/v1/series/999999999").status_code == 404

    shutil.rmtree(gallery_dir, ignore_errors=True)
    GalleryScanner.clear_gallery_dirs()


async def test_off03_books_local_enrichment_and_fallback(client: TestClient) -> None:
    gid = 980003
    gallery_dir = Path(Config.gallery_path) / "english" / "off03 books"
    cbz_path = gallery_dir / f"{gid}.cbz"
    detail = write_off_test_cbz(
        cbz_path,
        gid,
        title="Off03 Books",
        tag_name="local-only-tag",
        images=[("1.jpg", b"x" * 100), ("2.png", b"y" * 250)],
    )
    expected_size = cbz_path.stat().st_size
    GalleryScanner.clear_gallery_dirs()

    with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=None):
        resp = client.get(f"/api/v1/series/{gid}/books")
        assert resp.status_code == 200
        book = resp.json()["content"][0]
        assert book["id"] == str(gid)
        assert book["sizeBytes"] == expected_size
        assert book["size"] != "0 B"
        assert book["media"]["pagesCount"] == 2
        assert book["fileLastModified"] != UNKNOWN_TIMESTAMP_ISO
        assert "tag: local-only-tag" in book["metadata"]["tags"]

    online_detail = json.loads(json.dumps(detail))
    online_detail["num_pages"] = 99
    online_detail["tags"].append(
        {"id": 99, "type": "tag", "name": "online-tag", "slug": "online-tag", "url": "/", "count": 5}
    )
    with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=online_detail):
        resp = client.get(f"/api/v1/series/{gid}/books")
        assert resp.status_code == 200
        book = resp.json()["content"][0]
        assert book["sizeBytes"] == expected_size
        assert book["size"] != "0 B"
        assert book["media"]["pagesCount"] == 2
        assert "tag: online-tag" in book["metadata"]["tags"]

    shutil.rmtree(gallery_dir, ignore_errors=True)
    GalleryScanner.clear_gallery_dirs()


async def test_off04_page_manifest_local_cbz(client: TestClient) -> None:
    gid = 980004
    gallery_dir = Path(Config.gallery_path) / "english" / "off04 pages"
    cbz_path = gallery_dir / f"{gid}.cbz"
    detail = write_off_test_cbz(
        cbz_path,
        gid,
        title="Off04 Pages",
        images=[("10.webp", b"w" * 450), ("1.jpg", b"j" * 120), ("2.png", b"p" * 300)],
    )
    GalleryScanner.clear_gallery_dirs()

    cbz_file = await GalleryScanner.get_chapter_file(gid)
    assert cbz_file is not None
    with patch.object(zipfile.ZipFile, "read", side_effect=AssertionError("must not decompress images")):
        manifest = await cbz_file.get_page_manifest()
    assert [(m.page, m.file_name, m.media_type, m.size_bytes) for m in manifest] == [
        (1, "1.jpg", "image/jpeg", 120),
        (2, "2.png", "image/png", 300),
        (10, "10.webp", "image/webp", 450),
    ]

    with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=None):
        resp = client.get(f"/api/v1/books/{gid}/pages")
        assert resp.status_code == 200
        pages = resp.json()
        assert [p["number"] for p in pages] == [1, 2, 10]
        assert [p["sizeBytes"] for p in pages] == [120, 300, 450]
        assert [p["mediaType"] for p in pages] == ["image/jpeg", "image/png", "image/webp"]
        assert all(p["size"] != "0 B" for p in pages)
        assert all("width" not in p and "height" not in p for p in pages)

    with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=detail):
        resp = client.get(f"/api/v1/books/{gid}/pages")
        assert resp.status_code == 200
        pages = resp.json()
        assert pages[0]["sizeBytes"] == 120
        assert pages[0]["width"] == 801
        assert pages[0]["height"] == 1201
        assert pages[1]["sizeBytes"] == 300
        assert pages[1]["width"] == 802
        assert "width" not in pages[2]

    shutil.rmtree(gallery_dir, ignore_errors=True)
    GalleryScanner.clear_gallery_dirs()


async def test_off05_online_listing_enrichment(client: TestClient) -> None:
    gid_local = 980005
    gid_remote = 980006
    gallery_dir = Path(Config.gallery_path) / "english" / "off05 listing"
    cbz_path = gallery_dir / f"{gid_local}.cbz"
    write_off_test_cbz(
        cbz_path,
        gid_local,
        title="Off05 Local",
        lang="english",
        artist="enriched artist",
        tag_name="enriched tag",
        category="doujinshi",
    )
    GalleryScanner.clear_gallery_dirs()

    fake_page = {
        "result": [
            {"id": gid_local, "english_title": "Off05 Local", "japanese_title": None, "tag_ids": []},
            {"id": gid_remote, "english_title": "Off05 Remote", "japanese_title": None, "tag_ids": []},
        ],
        "num_pages": 1,
        "per_page": 25,
        "total": 2,
    }
    original_chapter_files = _GalleryScanner.chapter_files
    chapter_calls = 0

    async def _spy_chapter_files(self: _GalleryScanner):
        nonlocal chapter_calls
        chapter_calls += 1
        return await original_chapter_files(self)

    with (
        patch.object(NhentaiClientWithCache, "get_homepage_paginated", new_callable=AsyncMock, return_value=fake_page),
        patch.object(_GalleryScanner, "chapter_files", autospec=True, side_effect=_spy_chapter_files),
    ):
        resp = client.get("/api/v1/series")
        assert resp.status_code == 200
        assert chapter_calls == 1
        items = {item["id"]: item for item in resp.json()["content"]}

        local_dto = items[str(gid_local)]
        assert "tag: enriched tag" in local_dto["metadata"]["tags"]
        assert local_dto["metadata"]["language"] == "en"
        assert local_dto["metadata"]["genres"] == ["doujinshi"]
        assert local_dto["booksMetadata"]["authors"] == [{"name": "enriched artist", "role": "penciller"}]
        assert local_dto["fileLastModified"] != UNKNOWN_TIMESTAMP_ISO

        remote_dto = items[str(gid_remote)]
        assert remote_dto["metadata"]["tags"] == []
        assert remote_dto["booksMetadata"]["authors"] == [{"name": "Unknown", "role": "writer"}]
        assert remote_dto["fileLastModified"] == UNKNOWN_TIMESTAMP_ISO

    shutil.rmtree(gallery_dir, ignore_errors=True)
    GalleryScanner.clear_gallery_dirs()
