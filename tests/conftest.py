# pyright: reportPrivateUsage=false
from __future__ import annotations

import os
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

# isolate GALLERY_PATH before any src module imports Config or GalleryScanner
_TEST_GALLERY_ROOT = Path(tempfile.mkdtemp(prefix="nh2k_pytest_"))
os.environ["GALLERY_PATH"] = str(_TEST_GALLERY_ROOT)

from src.app import app  # noqa: E402
from src.client.nhentai import NhentaiClient  # noqa: E402
from src.config import Config  # noqa: E402
from src.db import DatabaseManager  # noqa: E402
from src.downloader import DownloadPool  # noqa: E402
from src.manga import AutoDiscard, GalleryScanner  # noqa: E402
from src.utils.cache import KeyValueCacheManager, MetadataCacheManager  # noqa: E402
from src.utils.xml import XMLIOWriter  # noqa: E402


@pytest_asyncio.fixture(scope="session", autouse=True)
async def _init_test_env() -> AsyncIterator[None]:
    Config.set("GALLERY_PATH", str(_TEST_GALLERY_ROOT))
    db = DatabaseManager()
    await db.ensure_initialized()
    try:
        yield
    finally:
        await DownloadPool().shutdown(wait=True)
        await AutoDiscard.shutdown_all()
        await NhentaiClient.close_all()
        await db.close()
        GalleryScanner.clear_gallery_dirs()
        shutil.rmtree(_TEST_GALLERY_ROOT, ignore_errors=True)


@pytest.fixture(scope="session")
def client() -> Iterator[TestClient]:
    yield TestClient(app)


@pytest.fixture(scope="session")
def db_manager() -> DatabaseManager:
    return DatabaseManager()


@pytest.fixture(scope="session")
def cache_manager() -> MetadataCacheManager:
    return MetadataCacheManager()


@pytest.fixture(scope="session")
def kv_cache() -> KeyValueCacheManager:
    return KeyValueCacheManager()


def make_test_gallery(
    gallery_id: int,
    *,
    title: str = "Phase2 Test Gallery",
    language: str = "english",
    pages: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    if pages is None:
        pages = [
            {
                "number": 1,
                "path": f"galleries/custom-{gallery_id}/001_abc.webp",
                "width": 800,
                "height": 1100,
                "thumbnail": f"galleries/custom-{gallery_id}/1t.webp",
                "thumbnail_width": 100,
                "thumbnail_height": 150,
            }
        ]
    return {
        "id": gallery_id,
        "media_id": f"media-{gallery_id}",
        "title": {"english": title, "japanese": title, "pretty": title},
        "cover": {"path": "cover.jpg", "width": 250, "height": 350},
        "thumbnail": {"path": "thumb.jpg", "width": 150, "height": 200},
        "scanlator": "",
        "upload_date": 123456789,
        "tags": [
            {
                "id": 1,
                "type": "language",
                "name": language,
                "slug": language,
                "url": f"/language/{language}/",
                "count": 1,
            }
        ],
        "num_pages": len(pages),
        "num_favorites": 0,
        "pages": pages,
    }


def write_test_cbz(cbz_path: Path, xml_content: str | None, images: dict[str, bytes]) -> None:
    cbz_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(cbz_path, "w") as zf:
        for name, data in images.items():
            zf.writestr(name, data)
        if xml_content is not None:
            zf.writestr("ComicInfo.xml", xml_content.encode("utf-8"))


def make_comic_info_xml(series: str, folder: str = "test-folder", number: int = 1) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        "<ComicInfo>"
        f"<Title>{series}</Title>"
        f"<Series>{series}</Series>"
        f"<Number>{number}</Number>"
        "<LanguageISO>en</LanguageISO>"
        "<PageCount>1</PageCount>"
        f"<Folder>{folder}</Folder>"
        "</ComicInfo>"
    )


def write_off_test_cbz(
    cbz_path: Path,
    gid: int,
    *,
    title: str = "Local Test",
    lang: str = "english",
    artist: str = "local artist",
    tag_name: str = "local tag",
    category: str = "manga",
    images: list[tuple[str, bytes]] | None = None,
) -> dict[str, object]:
    imgs = images if images is not None else [("1.jpg", b"a" * 120), ("2.png", b"b" * 240)]
    detail: dict[str, object] = {
        "id": gid,
        "media_id": f"m-{gid}",
        "title": {"english": title, "japanese": None, "pretty": title},
        "cover": {"path": f"galleries/m-{gid}/cover.jpg", "width": 100, "height": 150},
        "thumbnail": {"path": f"galleries/m-{gid}/thumb.jpg", "width": 100, "height": 150},
        "scanlator": "local-team",
        "upload_date": 1700000000,
        "tags": [
            {"id": 1, "type": "language", "name": lang, "slug": lang, "url": f"/language/{lang}/", "count": 1},
            {"id": 2, "type": "artist", "name": artist, "slug": artist, "url": "/", "count": 1},
            {"id": 3, "type": "tag", "name": tag_name, "slug": tag_name, "url": "/", "count": 1},
            {"id": 4, "type": "category", "name": category, "slug": category, "url": "/", "count": 1},
        ],
        "num_pages": len(imgs),
        "num_favorites": 1,
        "pages": [
            {
                "number": idx,
                "path": f"galleries/m-{gid}/{name}",
                "width": 800 + idx,
                "height": 1200 + idx,
                "thumbnail": f"galleries/m-{gid}/{idx}t.jpg",
                "thumbnail_width": 200,
                "thumbnail_height": 300,
            }
            for idx, (name, _) in enumerate(imgs, start=1)
        ],
    }
    cbz_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(cbz_path, "w") as zf:
        for name, data in imgs:
            zf.writestr(name, data)
        writer = XMLIOWriter()
        writer.from_gallery_info(detail, folder=cbz_path.parent.name, page_count=len(imgs))  # type: ignore[arg-type]
        with zf.open("ComicInfo.xml", "w") as f:
            writer.write_to_file(f)
    return detail
