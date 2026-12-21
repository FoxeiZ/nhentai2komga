# pyright: reportPrivateUsage=false
import asyncio
import contextlib
import gc
import json
import logging
import os
import shutil
import threading
import time
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi.testclient import TestClient

import src.app as app_module
import src.config as config_module
from src.app import app
from src.client.nhentai import DoHAsyncTransport, NhentaiClient, NhentaiClientWithCache
from src.config import Config, ConfigSingleton
from src.db import DatabaseManager
from src.downloader import DownloadPool, DownloadProgress, DownloadProgressWithLock
from src.enums import DownloadStatus, FileStatus
from src.manga import (
    AutoDiscard,
    CbzPage,
    GalleryCbzFile,
    GalleryScanner,
    _GalleryScanner,
    check_file_status,
    check_file_status_gallery,
    make_gallery_path,
)
from src.routes.series import (
    UNKNOWN_RELEASE_DATE,
    UNKNOWN_TIMESTAMP_ISO,
    MediaStatus,
    _parser,
    delete_series,
    gallery_to_book_dto,
    gallery_to_series_dto,
    list_item_to_series_dto,
    render_html_page,
)
from src.utils import cache as cache_module
from src.utils.cache import KeyValueCacheManager, MetadataCacheManager
from src.utils.xml import ComicInfoXML, XMLIOWriter, XMLReader, XMLWriter

db_file = Path(Config.database_path)
if db_file.exists():
    with contextlib.suppress(Exception):
        db_file.unlink()

db_manager = DatabaseManager()
cache_manager = MetadataCacheManager()
client = TestClient(app)

asyncio.run(db_manager.ensure_initialized())

print("Starting route endpoint smoke tests...")

# 1. test cold cache genres via KV taxonomy catalog
with patch.object(
    NhentaiClient,
    "get_tags_by_type",
    new_callable=AsyncMock,
) as mock_get_tags:
    mock_get_tags.return_value = {
        "result": [
            {
                "id": 1,
                "type": "category",
                "name": "doujinshi",
                "slug": "doujinshi",
                "url": "/category/doujinshi/",
                "count": 300,
            },
            {
                "id": 2,
                "type": "category",
                "name": "manga",
                "slug": "manga",
                "url": "/category/manga/",
                "count": 250,
            },
            {
                "id": 3,
                "type": "category",
                "name": "misc",
                "slug": "misc",
                "url": "/category/misc/",
                "count": 50,
            },
        ],
        "num_pages": 1,
        "total": 3,
    }

    response = client.get("/api/v1/genres")
    print(f"Cold GET /api/v1/genres status: {response.status_code}")
    print(f"Response: {response.json()}")
    assert response.status_code == 200
    assert response.json() == ["doujinshi", "manga"]
    mock_get_tags.assert_called_once_with("category", page=1, per_page=100, sort="popular")

# 2. test cached genres (no api call, identical filtered output)
with patch.object(
    NhentaiClient,
    "get_tags_by_type",
    new_callable=AsyncMock,
) as mock_get_tags:
    response = client.get("/api/v1/genres")
    print(f"Cached GET /api/v1/genres status: {response.status_code}")
    print(f"Response: {response.json()}")
    assert response.status_code == 200
    assert response.json() == ["doujinshi", "manga"]
    mock_get_tags.assert_not_called()

# 3. test cold cache publishers via KV taxonomy catalog
with patch.object(
    NhentaiClient,
    "get_tags_by_type",
    new_callable=AsyncMock,
) as mock_get_tags:
    mock_get_tags.return_value = {
        "result": [
            {
                "id": 10,
                "type": "group",
                "name": "alice books",
                "slug": "alice-books",
                "url": "/group/alice-books/",
                "count": 250,
            },
        ],
        "num_pages": 1,
        "total": 1,
    }

    response = client.get("/api/v1/publishers")
    print(f"Cold GET /api/v1/publishers status: {response.status_code}")
    print(f"Response: {response.json()}")
    assert response.status_code == 200
    assert response.json() == ["alice books"]
    mock_get_tags.assert_called_once_with("group", page=1, per_page=100, sort="popular")

# 4. test tags endpoint
with patch.object(
    NhentaiClient,
    "get_tags_by_type",
    new_callable=AsyncMock,
) as mock_get_tags:
    mock_get_tags.return_value = {
        "result": [
            {
                "id": 100,
                "type": "tag",
                "name": "sole female",
                "slug": "sole-female",
                "url": "/tag/sole-female/",
                "count": 1000,
            },
        ],
        "num_pages": 1,
        "total": 1,
    }

    response = client.get("/api/v1/tags", follow_redirects=False)
    print(f"GET /api/v1/tags status: {response.status_code}")
    print(f"Response: {response.json()}")
    assert response.status_code == 200
    assert response.json() == ["sole female"]
    mock_get_tags.assert_called_once_with("tag", page=1, per_page=100, sort="popular")

# 5. test authors endpoints
with patch.object(
    NhentaiClient,
    "get_tags_by_type",
    new_callable=AsyncMock,
) as mock_get_tags:
    mock_get_tags.return_value = {
        "result": [
            {
                "id": 50,
                "type": "artist",
                "name": "shindol",
                "slug": "shindol",
                "url": "/artist/shindol/",
                "count": 12,
            },
        ],
        "num_pages": 1,
        "total": 1,
    }

    response = client.get("/api/v1/authors")
    print(f"GET /api/v1/authors status: {response.status_code}")
    print(f"Response: {response.json()}")
    assert response.status_code == 200
    assert response.json() == [{"name": "shindol", "role": "writer"}]

    response_names = client.get("/api/v1/authors/names")
    print(f"GET /api/v1/authors/names response: {response_names.json()}")
    assert response_names.json() == ["shindol"]

# 6. test collections endpoint
response = client.get("/api/v1/collections/123/series")
print(f"GET /api/v1/collections/123/series status: {response.status_code}")
print(f"Response: {response.json()}")
assert response.status_code == 200
assert response.json()["content"] == []
assert response.json()["empty"] is True


# 7. test dynamic metadata harvesting via get_gallery
async def test_harvesting():
    nhentai_client = NhentaiClientWithCache()
    detail_payload = {
        "id": 123456,
        "media_id": "987654",
        "title": {"english": "Awesome Comic Book", "japanese": "Awesome Comic Book JP", "pretty": "Awesome Comic Book"},
        "cover": {"path": "cover.jpg", "width": 250, "height": 350},
        "thumbnail": {"path": "thumb.jpg", "width": 150, "height": 200},
        "scanlator": "Scanlator Team",
        "upload_date": 123456789,
        "tags": [
            {
                "id": 1,
                "type": "category",
                "name": "doujinshi",
                "slug": "doujinshi",
                "url": "/category/doujinshi/",
                "count": 1,
            },
            {
                "id": 2,
                "type": "category",
                "name": "newgenre",
                "slug": "newgenre",
                "url": "/category/newgenre/",
                "count": 1,
            },
            {
                "id": 3,
                "type": "group",
                "name": "newpublisher",
                "slug": "newpublisher",
                "url": "/group/newpublisher/",
                "count": 1,
            },
        ],
        "num_pages": 42,
        "num_favorites": 100,
        "pages": [
            {
                "number": 1,
                "path": "1.jpg",
                "width": 800,
                "height": 1100,
                "thumbnail": "1t.jpg",
                "thumbnail_width": 100,
                "thumbnail_height": 150,
            }
        ],
    }

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = detail_payload

    with patch.object(nhentai_client._client, "get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = mock_resp
        gallery = await nhentai_client.get_gallery(123456)
        assert gallery is not None
        print(f"Gallery Title: {gallery['title']}")
        categories = [t["name"] for t in gallery.get("tags", []) if t.get("type") == "category"]
        print(f"Gallery Categories: {categories}")

        # verify save_series caches relational series/pages without populating KV taxonomy catalog
        cached_series = await cache_manager.get_series(123456)
        assert cached_series is not None
        assert cached_series["title"]["english"] == "Awesome Comic Book"
        assert len(cached_series.get("pages", [])) == 1
        assert cached_series.get("pages", [])[0]["number"] == 1
        assert await KeyValueCacheManager().get("tags_catalog_parody") is None
        print("Successfully verified relational database cached series and pages!")

    # check that calling get_gallery again hits the SQLite cache (no API call)
    with patch.object(nhentai_client._client, "get", new_callable=AsyncMock) as mock_get_second:
        gallery_second = await nhentai_client.get_gallery(123456)
        assert gallery_second is not None
        assert gallery_second["title"]["english"] == "Awesome Comic Book"
        mock_get_second.assert_not_called()
        print("Successfully verified SQLite database transparent cache hit!")


async def test_kv_cache():
    print("Testing KeyValueCacheManager with -1 and None TTLs...")

    kv = KeyValueCacheManager()

    # put with ttl=-1 (permanent)
    await kv.put("permanent_neg_one", "val1", ttl=-1)

    # put with ttl=None (permanent)
    await kv.put("permanent_none", "val2", ttl=None)

    # put with short ttl (expiring)
    await kv.put("expiring_soon", "val3", ttl=0.1)
    await kv.put("expiring_json", {"a": 1}, ttl=0.1)

    # verify initially all are present
    assert await kv.get("permanent_neg_one") == "val1"
    assert await kv.get("permanent_none") == "val2"
    assert await kv.get("expiring_soon") == "val3"
    assert await kv.get("expiring_json") == {"a": 1}

    # verify default generic reads round-trip dict/list values stored as json
    await kv.put("json_dict_default", {"nested": [1, 2], "ok": True}, ttl=-1)
    assert await kv.get("json_dict_default") == {"nested": [1, 2], "ok": True}
    await kv.put("json_list_default", ["a", "b"], ttl=-1)
    assert await kv.get("json_list_default") == ["a", "b"]
    await kv.put("json_explicit", {"explicit": True}, ttl=-1, type="json")
    assert await kv.get("json_explicit") == {"explicit": True}
    assert await kv.get("json_explicit", type="image") is None
    await kv.remove("json_explicit")
    assert await kv.get("json_explicit") is None

    # verify a key can change stored type when the primary key already exists
    await kv.put("typed_transition", "plain", ttl=-1)
    await kv.put("typed_transition", {"now": "json"}, ttl=-1)
    assert await kv.get("typed_transition") == {"now": "json"}

    # wait/simulate time passing
    with patch("time.time", return_value=time.time() + 10.0):
        # permanent_neg_one and permanent_none should not be expired
        assert await kv.get("permanent_neg_one") == "val1"
        assert await kv.get("permanent_none") == "val2"
        # expiring entries should be expired
        assert await kv.get("expiring_soon") is None
        assert await kv.get("expiring_json") is None

        # discard_expired should remove expiring entries but keep permanent entries
        await kv.discard_expired()

    # verify permanent ones still exist in database, expired ones are discarded
    assert await kv.get("permanent_neg_one") == "val1"
    assert await kv.get("permanent_none") == "val2"
    assert await kv.get("expiring_json") is None

    print("Successfully verified KeyValueCacheManager TTL and JSON read/write support!")


def test_config_addr_env():
    fresh = ConfigSingleton.__new__(ConfigSingleton)
    fresh._config = {}
    with patch.dict(os.environ, {"ADDR": "127.0.0.1:6123"}):
        fresh._load_from_env()
    assert fresh.addr == "127.0.0.1:6123"
    assert fresh.host == "127.0.0.1"
    assert fresh.port == 6123
    print("Successfully verified ADDR environment override!")


def test_html_escaping():
    malicious_title = '<script>alert("xss")</script>&'
    malicious_tag = "<img src=x onerror=alert(1)>"
    payload = {
        "id": 123,
        "media_id": "1",
        "title": {"english": malicious_title, "japanese": "", "pretty": malicious_title},
        "cover": {"path": "cover.jpg", "width": 1, "height": 1},
        "thumbnail": {"path": "thumb.jpg", "width": 1, "height": 1},
        "scanlator": "",
        "upload_date": 123456789,
        "tags": [
            {"id": 1, "type": "artist", "name": malicious_tag, "slug": "x", "url": "/x/", "count": 1},
            {"id": 2, "type": "group", "name": malicious_tag, "slug": "x", "url": "/x/", "count": 1},
            {"id": 3, "type": "language", "name": malicious_tag, "slug": "x", "url": "/x/", "count": 1},
            {"id": 4, "type": "category", "name": malicious_tag, "slug": "x", "url": "/x/", "count": 1},
        ],
        "num_pages": 1,
        "num_favorites": 0,
        "pages": [],
    }
    with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=payload):
        response = client.get("/api/v1/series/123/html")
    assert response.status_code == 200
    body = response.text
    assert malicious_title not in body
    assert malicious_tag not in body
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;&amp;" in body
    assert body.count("&lt;img src=x onerror=alert(1)&gt;") >= 4

    direct = render_html_page(payload, '123"; alert(1);//')  # type: ignore[arg-type]
    assert 'const seriesId = "123\\"; alert(1);//";' in direct
    print("Successfully verified HTML escaping for metadata and series id!")


async def test_auth_headers():
    clean_env = {k: v for k, v in os.environ.items() if k not in ("NHENTAI_API_KEY", "NHENTAI_USER_TOKEN")}
    old_api_key = Config.get("API_KEY")
    nhentai_client = NhentaiClient.__new__(NhentaiClient)
    try:
        Config.set("API_KEY", "cfg-key")
        nhentai_client.__init__()
        assert "authorization" not in nhentai_client._client.headers
        Config.set("API_KEY", None)
        with patch.dict(os.environ, clean_env, clear=True):
            assert nhentai_client._get_auth_headers() == {}
            os.environ["NHENTAI_API_KEY"] = "test-key"
            os.environ["NHENTAI_USER_TOKEN"] = "test-token"  # noqa: S105
            assert nhentai_client._get_auth_headers() == {"Authorization": "Key test-key"}
            os.environ.pop("NHENTAI_API_KEY")
            assert nhentai_client._get_auth_headers() == {"Authorization": "User test-token"}
            os.environ.pop("NHENTAI_USER_TOKEN")
            Config.set("API_KEY", "cfg-key")
            assert nhentai_client._get_auth_headers() == {"Authorization": "Key cfg-key"}
    finally:
        Config.set("API_KEY", old_api_key)
        await nhentai_client._client.aclose()
    print("Successfully verified normalized Authorization header behavior!")


async def test_get_gallery_inflight():
    nhentai_client = NhentaiClient()
    started_a = asyncio.Event()
    started_b = asyncio.Event()
    release_a = asyncio.Event()

    def make_response(gallery_id: int):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"id": gallery_id}
        return response

    async def fake_get(url: str, **kwargs: object) -> MagicMock:
        if url.endswith("/111111"):
            started_a.set()
            await release_a.wait()
            return make_response(111111)
        if url.endswith("/222222"):
            started_b.set()
            return make_response(222222)
        raise AssertionError(f"unexpected url {url}")

    with patch.object(nhentai_client._client, "get", side_effect=fake_get):
        owner = asyncio.create_task(nhentai_client.get_gallery(111111))
        waiter = None
        other = None
        try:
            await asyncio.wait_for(started_a.wait(), timeout=2)
            waiter = asyncio.create_task(nhentai_client.get_gallery(111111))
            await asyncio.sleep(0)
            other = asyncio.create_task(nhentai_client.get_gallery(222222))
            await asyncio.wait_for(started_b.wait(), timeout=2)
            assert await asyncio.wait_for(other, timeout=2) == {"id": 222222}
            owner.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await owner
            release_a.set()
            assert await asyncio.wait_for(waiter, timeout=2) == {"id": 111111}
        finally:
            release_a.set()
            for task in (owner, waiter, other):
                if task is not None and not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
        await asyncio.sleep(0)
        assert 111111 not in nhentai_client._gallery_in_flight
        assert 222222 not in nhentai_client._gallery_in_flight
    print("Successfully verified concurrent get_gallery lock and cancellation behavior!")


async def test_health_cdn_dependency():
    nhentai_client = NhentaiClientWithCache()
    bad_response = httpx.Response(503, request=httpx.Request("GET", "https://nhentai.net/api/v2/cdn"))
    good_config = {"image_servers": ["i.example"], "thumb_servers": ["t.example"]}
    old_cdn_config = nhentai_client._cdn_config
    old_updated = nhentai_client._cdn_config_updated_at
    try:
        nhentai_client._cdn_config = None
        nhentai_client._cdn_config_updated_at = 0.0
        with patch.object(nhentai_client._client, "get", new_callable=AsyncMock, return_value=bad_response):
            try:
                await nhentai_client.get_cdn_config(fallback=False, bypass_cache=True)
                raise AssertionError("expected CDN non-200 to raise when fallback=False")
            except httpx.HTTPStatusError:
                pass
            fallback = await nhentai_client.get_cdn_config(fallback=True, bypass_cache=True)
            assert fallback["image_servers"][0] == "i1.nhentai.net"

        await nhentai_client._kv.put("cdn_config", good_config, ttl=3600)
        nhentai_client._cdn_config = good_config
        nhentai_client._cdn_config_updated_at = time.time()
        with patch.object(nhentai_client._client, "get", new_callable=AsyncMock, return_value=bad_response):
            try:
                await nhentai_client.get_cdn_config(fallback=False, bypass_cache=True)
                raise AssertionError("expected bypass_cache to ignore cached CDN config")
            except httpx.HTTPStatusError:
                pass
    finally:
        nhentai_client._cdn_config = old_cdn_config
        nhentai_client._cdn_config_updated_at = old_updated
        await nhentai_client._kv.remove("cdn_config")
    print("Successfully verified CDN config fallback and bypass-cache semantics!")


def test_health_status_codes():
    with patch.object(NhentaiClientWithCache, "ping", new_callable=AsyncMock, return_value=False):
        response = client.get("/health")
        assert response.status_code == 503
        assert response.json()["status"] == "error"

    with (
        patch.object(NhentaiClientWithCache, "ping", new_callable=AsyncMock, return_value=True),
        patch.object(
            NhentaiClientWithCache, "get_cdn_config", new_callable=AsyncMock, side_effect=RuntimeError("cdn down")
        ) as mock_cdn,
    ):
        response = client.get("/health")
        assert response.status_code == 503
        assert response.json()["message"] == "Failed to retrieve CDN configuration"
        mock_cdn.assert_awaited_once_with(fallback=False, bypass_cache=True)

    with (
        patch.object(NhentaiClientWithCache, "ping", new_callable=AsyncMock, return_value=True),
        patch.object(
            NhentaiClientWithCache,
            "get_cdn_config",
            new_callable=AsyncMock,
            return_value={"image_servers": [], "thumb_servers": []},
        ),
    ):
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"
    print("Successfully verified /health status codes!")


def test_komga_dto_parity():
    spec = json.loads(Path("komga-openapi.json").read_text(encoding="utf-8"))
    schemas = spec["components"]["schemas"]
    errors: list[str] = []

    def assert_required(schema_name: str, payload: dict[str, object]) -> None:
        schema = schemas[schema_name]
        missing = [field for field in schema.get("required", []) if field not in payload]
        if missing:
            errors.append(f"{schema_name} missing required fields: {missing}")

        for field_name, field_schema in schema.get("properties", {}).items():
            if field_name not in payload:
                continue
            value = payload[field_name]
            ref = field_schema.get("$ref")
            if ref and isinstance(value, dict):
                assert_required(ref.split("/")[-1], value)
            items = field_schema.get("items")
            if items and "$ref" in items and isinstance(value, list):
                item_schema_name = items["$ref"].split("/")[-1]
                for item in value:
                    if isinstance(item, dict):
                        assert_required(item_schema_name, item)

    libraries = client.get("/api/v1/libraries/")
    assert libraries.status_code == 200
    for library in libraries.json():
        assert_required("LibraryDto", library)
    korean_library = client.get("/api/v1/libraries/lang-korean")
    assert korean_library.status_code == 200
    assert_required("LibraryDto", korean_library.json())

    gallery = _make_test_gallery(940001)
    series_dto = gallery_to_series_dto(gallery)  # type: ignore[arg-type]
    assert_required("SeriesDto", series_dto)
    assert series_dto["booksUnreadCount"] == 1

    list_item = {
        "id": 940001,
        "media_id": "media-940001",
        "english_title": "List QA",
        "thumbnail": "thumb.jpg",
        "thumbnail_width": 1,
        "thumbnail_height": 1,
    }
    list_dto = list_item_to_series_dto(list_item)  # type: ignore[arg-type]
    assert_required("SeriesDto", list_dto)

    book_dto = gallery_to_book_dto(gallery, MediaStatus.READY)  # type: ignore[arg-type]
    assert_required("BookDto", book_dto)
    assert isinstance(book_dto["number"], int)

    with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery):
        books_resp = client.get("/api/v1/series/940001/books")
        assert books_resp.status_code == 200
        assert_required("BookDto", books_resp.json()["content"][0])

        pages_resp = client.get("/api/v1/books/940001/pages")
        assert pages_resp.status_code == 200
        pages = pages_resp.json()
        assert pages[0]["size"] == "0 B"
        assert pages[0]["width"] == 800
        assert pages[0]["height"] == 1100
        for page in pages:
            assert_required("PageDto", page)
    assert not errors, "\n".join(errors)
    print("Successfully verified KOMGA-01..07 required DTO fields against komga-openapi.json!")


def _make_test_gallery(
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


async def test_dl01_save_cbz_failure_cleanup():
    pool = DownloadPool()
    gallery = _make_test_gallery(910001)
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
    print("Successfully verified DL-01 cleanup on save_cbz failure!")


async def test_dl05_empty_pages_handling():
    assert not DownloadProgress(gallery_id=1, total_images=0).is_complete

    gallery = _make_test_gallery(910005, title="Empty Pages Gallery", pages=[])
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
    print("Successfully verified DL-05 empty pages protection!")


async def test_dl02_uses_page_info_path():
    pool = DownloadPool()
    expected_path = "galleries/real-path-999/page_one_hash.webp"
    gallery = _make_test_gallery(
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
    print("Successfully verified DL-02 uses PageInfo.path!")


async def test_dl04_book_page_cache():
    gallery_with_path = _make_test_gallery(910004)
    captured_args: list[tuple[int, str, str]] = []

    async def fake_cache(page_num: int, media_id: str, page_path: str):
        captured_args.append((page_num, media_id, page_path))
        yield b"ok"

    with (
        patch.object(_GalleryScanner, "get_chapter_file", new_callable=AsyncMock, return_value=None),
        patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery_with_path),
        patch.object(NhentaiClientWithCache, "get_page_image_cache", side_effect=fake_cache),
    ):
        resp = client.get("/api/v1/books/910004-suffix/pages/1")
        assert resp.status_code == 200
        assert captured_args == [(1, "910004", "galleries/custom-910004/001_abc.webp")]

    gallery_missing_path = _make_test_gallery(
        910004,
        pages=[
            {
                "number": 1,
                "path": None,
                "width": 1,
                "height": 1,
                "thumbnail": "",
                "thumbnail_width": 1,
                "thumbnail_height": 1,
            }
        ],
    )
    with (
        patch.object(_GalleryScanner, "get_chapter_file", new_callable=AsyncMock, return_value=None),
        patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery_missing_path),
    ):
        resp = client.get("/api/v1/books/910004/pages/1")
        assert resp.status_code == 404

    nhentai_client = NhentaiClientWithCache()
    try:
        async for _ in nhentai_client.get_page_image_cache(1, "910004", ""):
            pass
        raise AssertionError("expected empty page_path to raise ValueError")
    except ValueError:
        pass

    async def failing_stream(page_path: str):
        yield b"partial"
        raise RuntimeError("stream interrupted")

    cache_dir = Path(Config.cache_path) / "galleries" / "910004"
    with patch.object(NhentaiClient, "get_page_image_stream", side_effect=failing_stream):
        try:
            async for _ in nhentai_client.get_page_image_cache(1, "910004", "galleries/x/1.jpg"):
                pass
            raise AssertionError("expected stream error")
        except RuntimeError:
            pass

    assert not (cache_dir / "1.jpg").exists()
    assert not (cache_dir / "1.jpg.tmp").exists()
    assert await nhentai_client._kv.get("image_910004_page_1", type="image") is None
    print("Successfully verified DL-04 normalized book_id, page_path validation, and partial cleanup!")


async def test_dl03_add_releases_lock_during_io():
    pool = DownloadPool()
    gallery_a = _make_test_gallery(910003)
    gallery_b = _make_test_gallery(910013)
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
    print("Successfully verified DL-03 DownloadPool.add does not hold global lock across I/O!")


async def test_api03_cancel_waits_and_delete_coordinates():
    pool = DownloadPool()
    gallery = _make_test_gallery(910030)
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
    print("Successfully verified API-03 cancel awaits termination and delete coordinates!")


async def test_dl06_graceful_shutdown():
    nhentai_client = NhentaiClient.__new__(NhentaiClient)
    nhentai_client.__init__()
    cached_client = NhentaiClientWithCache()
    doh_client = DoHAsyncTransport.get_http_client()
    assert not doh_client.is_closed

    with patch.object(cached_client, "_client", nhentai_client._client):
        await cached_client.close()
    assert nhentai_client._client.is_closed
    assert doh_client.is_closed
    assert DoHAsyncTransport._http_client is None

    dummy = type("Dummy", (), {"_pages": [1]})()
    AutoDiscard(dummy, "_pages", threshold=600)
    assert AutoDiscard._task is not None
    await AutoDiscard.shutdown_all()
    assert AutoDiscard._task is None
    assert len(AutoDiscard._instances) == 0
    print("Successfully verified DL-06 graceful shutdown of client, DoH, and AutoDiscard!")


async def test_lang01_korean_and_boundary():
    resp = client.get("/api/v1/libraries/lang-korean")
    assert resp.status_code == 200
    assert resp.json()["id"] == "lang-korean"

    korean_gallery = _make_test_gallery(910050, title="Korean Test", language="korean")
    parsed = _parser(korean_gallery)  # type: ignore[arg-type]
    assert parsed["lang_code"] == "ko"
    korean_path = await make_gallery_path(gallery_title=parsed["parsed_title"], gallery_language="korean")
    assert korean_path.parent.name == "korean"

    unsupported_gallery = _make_test_gallery(910051, title="Unsupported Test", language="klingon")
    with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=unsupported_gallery):
        status_resp = client.get("/api/v1/series/910051/download-status")
        assert status_resp.status_code == 400
        dl_resp = client.post("/api/v1/series/910051/download")
        assert dl_resp.status_code == 400
    print("Successfully verified LANG-01 Korean support and unsupported-language boundary handling!")


def test_api02_redownload_round_trip():
    gallery = _make_test_gallery(910020)
    with (
        patch(
            "src.routes.series.delete_series", new_callable=AsyncMock, return_value={"message": "deleted"}
        ) as mock_del,
        patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery),
        patch.object(DownloadPool, "add", new_callable=AsyncMock, return_value="started") as mock_add,
    ):
        resp = client.post("/api/v1/series/910020/redownload", follow_redirects=False)
        assert resp.status_code == 200
        assert resp.json() == {"status": "started", "message": "download started"}
        mock_del.assert_awaited_once_with("910020")
        mock_add.assert_awaited_once()
    print("Successfully verified API-02 redownload round-trip!")


def test_api08_status_vocabulary_and_start_download():
    missing_ctx = DownloadProgressWithLock(
        gallery_id=910080,
        gallery_title="Partial",
        total_images=4,
        downloaded_images=2,
        failed_images=2,
        status=DownloadStatus.MISSING,
    )
    with patch.object(DownloadPool, "get_progress", new_callable=AsyncMock, return_value=missing_ctx):
        resp = client.get("/api/v1/series/910080/download-status")
        assert resp.status_code == 200
        assert resp.json()["status"] == "partial"

    gallery = _make_test_gallery(910080)
    with (
        patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery),
        patch.object(DownloadPool, "add", new_callable=AsyncMock, return_value="already_downloaded"),
    ):
        resp = client.post("/api/v1/series/910080/download")
        assert resp.status_code == 200
        assert resp.json()["status"] == "already_downloaded"
        assert resp.json()["message"] == "gallery already downloaded"

    with (
        patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery),
        patch.object(DownloadPool, "add", new_callable=AsyncMock, return_value="no_pages"),
    ):
        resp = client.post("/api/v1/series/910080/download")
        assert resp.status_code == 422
    print("Successfully verified API-08 download status vocabulary and start_download responses!")


def _write_test_cbz(cbz_path: Path, xml_content: str | None, images: dict[str, bytes]) -> None:
    cbz_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(cbz_path, "w") as zf:
        for name, data in images.items():
            zf.writestr(name, data)
        if xml_content is not None:
            zf.writestr("ComicInfo.xml", xml_content.encode("utf-8"))


def _make_comic_info_xml(series: str, folder: str = "test-folder", number: int = 1) -> str:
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


async def test_api03_cancel_waits_for_save_thread():
    pool = DownloadPool()
    gallery = _make_test_gallery(910031, title="Blocked Save Direct")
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

    # exercise add() FileStatus.COMPLETED conversion path + delete_series coordination
    conv_gallery = _make_test_gallery(910032, title="Blocked Save Convert")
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
        assert add_result == "cancelled"
    print("Successfully verified API-03 cancel/delete waits for save worker thread (direct and add conversion)!")


async def test_dl05_distinguishes_no_images_from_language():
    pool = DownloadPool()
    gallery = _make_test_gallery(910006, title="No Images Archive")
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
        assert add_result == "no_images", f"expected 'no_images', got {add_result!r}"

    with (
        patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery),
        patch.object(DownloadPool, "add", new_callable=AsyncMock, return_value="no_images"),
    ):
        resp = client.post("/api/v1/series/910006/download")
        assert resp.status_code == 422
    print("Successfully verified DL-05 distinguishes archive content errors from unsupported language!")


def test_xml01_round_trip_and_optional_folder():
    gallery = _make_test_gallery(920001, title="XML01 Gallery", language="english")
    gallery["tags"].append(  # type: ignore[union-attr]
        {"id": 2, "type": "language", "name": "translated", "slug": "translated", "url": "", "count": 1}
    )
    gallery["tags"].append(  # type: ignore[union-attr]
        {"id": 3, "type": "tag", "name": "full color", "slug": "full-color", "url": "", "count": 1}
    )
    writer = XMLIOWriter()
    writer.from_gallery_info(gallery, folder="xml01-folder")  # type: ignore[arg-type]
    xml_str = writer.to_string()
    parsed = ComicInfoXML.from_string(xml_str).to_dict()
    assert parsed["translated"] is True
    assert parsed["black_and_white"] is False
    assert parsed["folder"] == "xml01-folder"

    minimal = ComicInfoXML.from_string("<ComicInfo><Title>Min</Title></ComicInfo>").to_dict()
    assert minimal["folder"] is None
    assert minimal["translated"] is False
    assert minimal["black_and_white"] is True
    print("Successfully verified XML-01 round-trip and optional Folder!")


async def test_xml02_page_count_uses_archived_count():
    gallery = _make_test_gallery(
        920002,
        title="XML02 Count Test",
        pages=[
            {
                "number": i,
                "path": f"g/{i}.jpg",
                "width": 1,
                "height": 1,
                "thumbnail": "",
                "thumbnail_width": 1,
                "thumbnail_height": 1,
            }
            for i in range(1, 6)
        ],
    )
    assert gallery["num_pages"] == 5
    gallery_dir = await make_gallery_path(
        gallery_title={
            "main_title": "XML02 Count Test",
            "chapter_number": 1,
            "chapter_title": "",
            "english_title": None,
        },
        gallery_language="english",
    )
    img_dir = gallery_dir / "920002"
    img_dir.mkdir(parents=True, exist_ok=True)
    (img_dir / "1.jpg").write_bytes(b"img1")
    (img_dir / "2.png").write_bytes(b"img2")

    DownloadPool()._sync_save_cbz(gallery, gallery_dir, remove_images=False)  # type: ignore[arg-type]
    cbz_path = gallery_dir / "920002.cbz"
    with zipfile.ZipFile(cbz_path, "r") as zf:
        xml_str = zf.read("ComicInfo.xml").decode("utf-8")
    parsed = ComicInfoXML.from_string(xml_str).to_dict()
    assert parsed["page_count"] == 2
    print("Successfully verified XML-02 uses actual archived image count for PageCount!")


def test_xml03_canonical_mapping_and_zero():
    zero_writer = XMLWriter()
    zero_writer.create_root("ComicInfo")
    zero_writer.add_element("Number", 0)
    assert "<Number>0</Number>" in zero_writer.to_string()

    gallery = _make_test_gallery(920003, title="XML03 Title", language="korean")
    gallery["tags"] = [
        {"id": 1, "type": "language", "name": "korean", "slug": "korean", "url": "", "count": 1},
        {"id": 2, "type": "artist", "name": "Alice", "slug": "alice", "url": "", "count": 1},
        {"id": 3, "type": "group", "name": "CircleA", "slug": "circlea", "url": "", "count": 1},
        {"id": 4, "type": "category", "name": "manga", "slug": "manga", "url": "", "count": 1},
        {"id": 5, "type": "character", "name": "Hero", "slug": "hero", "url": "", "count": 1},
        {"id": 6, "type": "tag", "name": "Full Color", "slug": "full-color", "url": "", "count": 1},
    ]
    writer = XMLIOWriter()
    writer.from_gallery_info(gallery, folder="xml03")  # type: ignore[arg-type]
    parsed_xml = ComicInfoXML.from_string(writer.to_string()).to_dict()
    assert parsed_xml["penciller"] == "Alice"
    assert parsed_xml["writer"] == "CircleA"
    assert parsed_xml["genre"] == ["manga"]
    assert parsed_xml["characters"] == ["Hero"]
    assert parsed_xml["black_and_white"] is False
    assert parsed_xml["language"] == "ko"

    parsed_route = _parser(gallery)  # type: ignore[arg-type]
    assert {"name": "Alice", "role": "penciller"} in parsed_route["authors"]
    assert {"name": "CircleA", "role": "writer"} in parsed_route["authors"]
    assert parsed_route["genres"] == ["manga"]
    assert parsed_route["lang_code"] == "ko"

    unknown_gallery = _make_test_gallery(920004, title="Unknown Lang", language="klingon")
    unknown_writer = XMLIOWriter()
    unknown_writer.from_gallery_info(unknown_gallery, folder="unk")  # type: ignore[arg-type]
    assert ComicInfoXML.from_string(unknown_writer.to_string()).language == ""
    assert _parser(unknown_gallery)["lang_code"] == ""  # type: ignore[arg-type]
    print("Successfully verified XML-03 canonical mapping, LanguageISO, case, and zero handling!")


async def test_dl07_force_extract_ignores_caches():
    cbz_path = Path(Config.gallery_path) / "english" / "dl07 test" / "930001.cbz"
    _write_test_cbz(cbz_path, _make_comic_info_xml("Original Series", "dl07 test"), {"1.jpg": b"a"})

    first = GalleryCbzFile(cbz_path)
    info = await first.get_info()
    assert info["series"] == "Original Series"

    stat = cbz_path.stat()
    stale_payload = {
        "_archive_mtime_ns": stat.st_mtime_ns,
        "_archive_size": stat.st_size,
        "info": {**info, "series": "Stale Cached Series"},
    }
    first._info_file.write_text(json.dumps(stale_payload), encoding="utf-8")

    forced = GalleryCbzFile(cbz_path, force_extract=True)
    fresh_info = await forced.get_info()
    assert fresh_info["series"] == "Original Series"
    print("Successfully verified DL-07 force_extract skips memory and JSON caches!")


async def test_cbz01_zip_handles_closed_on_error():
    cbz_path = Path(Config.gallery_path) / "english" / "cbz01 test" / "930002.cbz"
    _write_test_cbz(cbz_path, None, {"notes.txt": b"no images"})

    opened: list[zipfile.ZipFile] = []
    real_zipfile = zipfile.ZipFile

    def tracking_zipfile(*args: object, **kwargs: object) -> zipfile.ZipFile:
        zf = real_zipfile(*args, **kwargs)  # type: ignore[arg-type]
        opened.append(zf)
        return zf

    cbz = GalleryCbzFile(cbz_path)
    with patch("src.manga.zipfile.ZipFile", side_effect=tracking_zipfile):
        try:
            await cbz._extract_thumbnail()
            raise AssertionError("expected FileNotFoundError for archive with no images")
        except FileNotFoundError:
            pass
        try:
            await cbz._extract_info()
            raise AssertionError("expected FileNotFoundError for archive with no ComicInfo.xml")
        except FileNotFoundError:
            pass

    assert len(opened) == 2
    assert all(zf.fp is None for zf in opened), "ZIP handle leaked on error path"
    print("Successfully verified CBZ-01 closes ZIP handles on error paths!")


async def test_cbz02_matching_sorting_and_scan_isolation():
    cbz_path = Path(Config.gallery_path) / "english" / "cbz02 test" / "930003.cbz"
    _write_test_cbz(
        cbz_path,
        None,
        {
            "1.JPG": b"page1",
            "2.png": b"page2",
            "10.jpg": b"page10",
            "badxjpg": b"bad",
            "notes.txt": b"txt",
            "credits.jpg": b"credits",
        },
    )
    cbz = GalleryCbzFile(cbz_path)
    pages = await cbz.get_pages()
    assert [p.page for p in pages] == [1, 2, 10]
    assert pages[0].mime == "image/jpeg"

    try:
        CbzPage("credits.jpg", b"x")
        raise AssertionError("expected ValueError for non-numeric page stem")
    except ValueError:
        pass

    thumb = await cbz.get_thumbnail()
    assert thumb.suffix == ".jpg"
    assert thumb.read_bytes() == b"page1"

    scan_root = Path(Config.gallery_path) / "cbz02_scan_root"
    good_dir = scan_root / "english" / "MixedDir"
    _write_test_cbz(good_dir / "930101.cbz", _make_comic_info_xml("Good", "MixedDir"), {"1.jpg": b"ok"})
    _write_test_cbz(good_dir / "930102.cbz", None, {"1.jpg": b"noxml"})
    _write_test_cbz(good_dir / "nonnumeric.cbz", None, {"1.jpg": b"badname"})

    scanner = _GalleryScanner(scan_root)
    await scanner.scan_gallery_dir("english", "MixedDir")
    scanned = await scanner.get_gallery_series("MixedDir")
    assert 930101 in {g.id for g in scanned}
    assert "nonnumeric.cbz" not in {g.path.name for g in scanned}
    print("Successfully verified CBZ-02 image matching, numeric sorting, and per-file scan isolation!")


async def test_cbz03_scanner_reconciles_deleted_and_preserves_case():
    scan_root = Path(Config.gallery_path) / "cbz03_scan_root"
    keep_dir = scan_root / "english" / "MixedCaseSeries"
    del_dir = scan_root / "english" / "ToDeleteSeries"
    _write_test_cbz(keep_dir / "930201.cbz", _make_comic_info_xml("Keep", "MixedCaseSeries"), {"1.jpg": b"a"})
    _write_test_cbz(del_dir / "930202.cbz", _make_comic_info_xml("Delete", "ToDeleteSeries"), {"1.jpg": b"b"})

    scanner = _GalleryScanner(scan_root)
    await scanner.scan(scan_root)
    assert "MixedCaseSeries" in scanner._gallery_dirs["english"]
    assert "ToDeleteSeries" in scanner._gallery_dirs["english"]
    found = await scanner.contains("english", "mixedcaseseries")
    assert found is not None and found.path.name == "MixedCaseSeries"

    shutil.rmtree(del_dir)
    await scanner.scan(scan_root)
    assert "ToDeleteSeries" not in scanner._gallery_dirs["english"]
    assert 930202 not in scanner._chapter_files
    assert "MixedCaseSeries" in scanner._gallery_dirs["english"]
    print("Successfully verified CBZ-03 scanner reconciles deleted directories and preserves case!")


async def test_cbz04_file_status_excludes_self_and_matches_id():
    series_dir = Path(Config.gallery_path) / "english" / "same title"
    alt_dir = Path(Config.gallery_path) / "english" / "same title alt"
    _write_test_cbz(series_dir / "930301.cbz", _make_comic_info_xml("Same Title", "same title"), {"1.jpg": b"a"})
    _write_test_cbz(alt_dir / "930401.cbz", _make_comic_info_xml("Same Title Alt", "same title alt"), {"1.jpg": b"b"})

    GalleryScanner.clear_gallery_dirs()
    await GalleryScanner.scan(Path(Config.gallery_path))

    title_parsed = {
        "main_title": "Same Title",
        "chapter_number": 1,
        "chapter_title": "",
        "english_title": None,
    }
    missing_status = await check_file_status(930302, gallery_title=title_parsed, gallery_language="english")
    assert missing_status != FileStatus.AVAILABLE, "fuzzy fallback matched current gallery directory"

    own_status = await check_file_status(930301, gallery_title=title_parsed, gallery_language="english")
    assert own_status == FileStatus.CONVERTED

    alt_id_status = await check_file_status(930401, gallery_title=title_parsed, gallery_language="english")
    assert alt_id_status == FileStatus.CONVERTED
    print("Successfully verified CBZ-04 excludes current directory and matches explicit gallery IDs!")


async def test_cbz05_extract_sets_info_and_invalidates_stale_cache():
    cbz_path = Path(Config.gallery_path) / "english" / "cbz05 test" / "930501.cbz"
    _write_test_cbz(cbz_path, _make_comic_info_xml("First Version", "cbz05 test"), {"1.jpg": b"a"})

    cbz = GalleryCbzFile(cbz_path)
    await cbz._extract()
    assert cbz.info.get("series") == "First Version"

    # replace archive with updated metadata and distinct mtime/size
    _write_test_cbz(
        cbz_path,
        _make_comic_info_xml("Second Version Updated", "cbz05 test"),
        {"1.jpg": b"updated-bytes"},
    )
    os.utime(cbz_path, (time.time() + 5, time.time() + 5))

    refreshed = GalleryCbzFile(cbz_path)
    refreshed_info = await refreshed.get_info()
    assert refreshed_info["series"] == "Second Version Updated"
    print("Successfully verified CBZ-05 assigns extracted info and invalidates stale .info.json!")


async def test_dl06_real_lifespan_closes_all_clients():
    with TestClient(app):
        base = NhentaiClient()
        cached = NhentaiClientWithCache()
        assert base is not cached
        assert base._client is not cached._client
        assert not base._client.is_closed
        assert not cached._client.is_closed
        doh_client = DoHAsyncTransport.get_http_client()
        assert not doh_client.is_closed

    assert base._client.is_closed, "base NhentaiClient httpx client remained open after lifespan shutdown"
    assert cached._client.is_closed, "NhentaiClientWithCache httpx client remained open after lifespan shutdown"
    assert doh_client.is_closed, "DoHAsyncTransport HTTP client remained open after lifespan shutdown"
    # idempotent repeat shutdown
    await NhentaiClient.close_all()
    print("Successfully verified DL-06 real lifespan closes base, cached, and DoH HTTP clients!")


def test_api05_series_filters():
    empty_page = {"result": [], "num_pages": 0, "per_page": 25, "total": 0}
    with patch.object(
        NhentaiClientWithCache, "search_paginated", new_callable=AsyncMock, return_value=empty_page
    ) as mock_search:
        resp = client.get(
            "/api/v1/series/",
            params=[
                ("search", 'language:"japanese"'),
                ("library_id", "lang-english"),
                ("library_id", "sort-popular"),
                ("genre", "manga"),
            ],
        )
        assert resp.status_code == 200
        mock_search.assert_awaited_once()
        query_arg, sort_arg, page_arg = mock_search.await_args.args  # type: ignore[union-attr]
        assert 'language:"japanese"' in query_arg
        assert 'language:"english"' not in query_arg
        assert 'category:"manga"' in query_arg
        assert sort_arg == "popular"
        assert page_arg == 1

    for bad_lib in ("invalid", "lang-", "unknown-foo", "lang-klingon", "sort-bogus"):
        resp = client.get("/api/v1/series/", params={"library_id": bad_lib})
        assert resp.status_code == 400, f"expected 400 for library_id={bad_lib!r}, got {resp.status_code}"

    assert client.get("/api/v1/series/", params={"page": -1}).status_code == 400
    assert client.get("/api/v1/series/", params={"read_status": "BOGUS"}).status_code == 400

    with (
        patch.object(NhentaiClientWithCache, "search_paginated", new_callable=AsyncMock) as mock_search,
        patch.object(NhentaiClientWithCache, "get_homepage_paginated", new_callable=AsyncMock) as mock_home,
    ):
        for params in (
            {"deleted": "true"},
            {"collection_id": "col-1"},
            {"read_status": "READ"},
        ):
            resp = client.get("/api/v1/series/", params=params)
            assert resp.status_code == 200
            assert resp.json()["empty"] is True
            assert resp.json()["content"] == []
        mock_search.assert_not_called()
        mock_home.assert_not_called()
    print("Successfully verified API-05 series filter translation, validation, and empty responses!")


def test_api06_stable_list_dto_and_pagination():
    item = {
        "id": 950101,
        "media_id": "m-950101",
        "english_title": "Stable List Item",
        "thumbnail": "t.jpg",
        "thumbnail_width": 100,
        "thumbnail_height": 150,
        "tag_ids": [99999],
    }
    dto_unknown = list_item_to_series_dto(item)  # type: ignore[arg-type]
    assert dto_unknown["created"] == UNKNOWN_TIMESTAMP_ISO
    assert dto_unknown["lastModified"] == UNKNOWN_TIMESTAMP_ISO
    assert dto_unknown["fileLastModified"] == UNKNOWN_TIMESTAMP_ISO
    assert dto_unknown["booksMetadata"]["releaseDate"] == UNKNOWN_RELEASE_DATE
    assert dto_unknown["metadata"]["language"] == ""

    dto_ja = list_item_to_series_dto({**item, "tag_ids": [6346]})  # type: ignore[arg-type]
    assert dto_ja["metadata"]["language"] == "ja"
    dto_zh = list_item_to_series_dto({**item, "tag_ids": [29963]})  # type: ignore[arg-type]
    assert dto_zh["metadata"]["language"] == "zh"
    dto_db_ko = list_item_to_series_dto(item, language_id_map={99999: "korean"})  # type: ignore[arg-type]
    assert dto_db_ko["metadata"]["language"] == "ko"

    paginated = {"result": [item], "num_pages": 4, "per_page": 25, "total": 92}
    with (
        patch.object(NhentaiClientWithCache, "get_homepage_paginated", new_callable=AsyncMock, return_value=paginated),
        patch.object(
            MetadataCacheManager, "get_language_tag_map", new_callable=AsyncMock, return_value={99999: "korean"}
        ),
    ):
        resp = client.get("/api/v1/series/", params={"page": 1})
    assert resp.status_code == 200
    body = resp.json()
    assert body["size"] == 25
    assert body["pageable"]["pageSize"] == 25
    assert body["pageable"]["pageNumber"] == 1
    assert body["pageable"]["offset"] == 25
    assert body["totalElements"] == 92
    assert body["totalPages"] == 4
    assert body["first"] is False
    assert body["last"] is False
    assert body["content"][0]["metadata"]["language"] == "ko"

    gallery = _make_test_gallery(950102)
    with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery):
        paged_books = client.get("/api/v1/series/950102/books", params={"unpaged": "false"}).json()
        assert paged_books["size"] == 20
        assert paged_books["pageable"]["pageSize"] == 20
        assert paged_books["pageable"]["paged"] is True
        assert paged_books["pageable"]["unpaged"] is False

        unpaged_books = client.get("/api/v1/series/950102/books", params={"unpaged": "true"}).json()
        assert unpaged_books["size"] == 1
        assert unpaged_books["pageable"]["pageSize"] == 1
        assert unpaged_books["pageable"]["paged"] is False
        assert unpaged_books["pageable"]["unpaged"] is True
    print("Successfully verified API-06 stable list DTO metadata and consistent pagination!")


def test_api07_route_coherence_and_cache():
    with patch.object(
        NhentaiClientWithCache,
        "get_all_tags_by_type",
        new_callable=AsyncMock,
        return_value=[{"id": 1, "type": "category", "name": "cached-genre", "slug": "cg", "url": "", "count": 500}],
    ) as mock_tags:
        resp = client.get("/api/v1/genres")
        assert resp.status_code == 200
        assert resp.json() == ["cached-genre"]
        mock_tags.assert_called_once_with("category", minimum_count=200)
        assert client.get("/api/v1/genres", params={"collection_id": "c1"}).json() == []

    with patch.object(
        NhentaiClientWithCache,
        "get_all_tags_by_type",
        new_callable=AsyncMock,
        return_value=[{"id": 2, "type": "group", "name": "cached-pub", "slug": "cp", "url": "", "count": 500}],
    ) as mock_tags:
        resp = client.get("/api/v1/publishers")
        assert resp.status_code == 200
        assert resp.json() == ["cached-pub"]
        mock_tags.assert_called_once_with("group", minimum_count=200)
        assert client.get("/api/v1/publishers", params={"collection_id": "c1"}).json() == []

    gallery = _make_test_gallery(950201)
    gallery["tags"].append(  # type: ignore[union-attr]
        {"id": 7, "type": "tag", "name": "series-specific-tag", "slug": "sst", "url": "/tag/sst/", "count": 5}
    )
    with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery):
        resp = client.get("/api/v1/tags/book", params={"series_id": "950201"})
        assert resp.status_code == 200
        assert resp.json() == ["series-specific-tag"]
    assert client.get("/api/v1/tags/book", params={"series_id": "abc"}).status_code == 400
    assert client.get("/api/v1/tags/book", params={"readlist_id": "rl1"}).json() == []
    assert client.get("/api/v1/tags/series", params={"collection_id": "c1"}).json() == []
    assert client.get("/api/v1/tags", params={"collection_id": "c1"}, follow_redirects=False).json() == []

    assert client.get("/api/v1/collections", params={"page": -1}, follow_redirects=False).status_code == 400
    col_series = client.get("/api/v1/collections/col-1/series", params={"page": 0, "size": 10})
    assert col_series.status_code == 200
    assert col_series.json()["size"] == 10
    assert col_series.json()["pageable"]["pageSize"] == 10

    for stub_path in ("/api/v1/books", "/api/v1/readlists", "/api/v1/readlists/1"):
        stub_resp = client.get(stub_path, follow_redirects=False)
        assert stub_resp.status_code == 404
        assert stub_resp.text == "Won't be implemented"
    print("Successfully verified API-07 route cache usage, tag filters, and explicit stubs!")


async def test_kv_taxonomy_catalog_cache():
    cached_client = NhentaiClientWithCache()
    kv = KeyValueCacheManager()

    # old background tag populate plumbing and relational catalog readers must be gone
    for removed in ("_tag_worker_task", "_tag_update_queue", "_running_tag_updates", "_background_update_tags"):
        assert not hasattr(cached_client, removed), f"{removed} should be removed from NhentaiClientWithCache"
    assert not hasattr(Config, "background_tag_fetch_enabled")
    assert not hasattr(MetadataCacheManager, "get_genres")
    assert not hasattr(MetadataCacheManager, "get_publishers")

    # seed an incidental low-count category via save_series and ensure catalog still fetches page 1
    await kv.remove("tags_catalog_category")
    with patch.object(NhentaiClient, "get_tags_by_type", new_callable=AsyncMock) as mock_get_tags:
        mock_get_tags.return_value = {
            "result": [
                {"id": 1, "type": "category", "name": "doujinshi", "slug": "doujinshi", "url": "", "count": 500},
                {"id": 2, "type": "category", "name": "manga", "slug": "manga", "url": "", "count": 300},
                {"id": 3, "type": "category", "name": "misc", "slug": "misc", "url": "", "count": 50},
            ],
            "num_pages": 1,
            "total": 3,
        }
        cold = await cached_client.get_all_tags_by_type("category", minimum_count=200)
        assert [t["name"] for t in cold] == ["doujinshi", "manga"]
        mock_get_tags.assert_called_once()

    # warm read matches cold output and different minimum_count reuses same cached page 1
    with patch.object(NhentaiClient, "get_tags_by_type", new_callable=AsyncMock) as mock_get_tags:
        warm = await cached_client.get_all_tags_by_type("category", minimum_count=200)
        assert warm == cold
        broader = await cached_client.get_all_tags_by_type("category", minimum_count=10)
        assert [t["name"] for t in broader] == ["doujinshi", "manga", "misc"]
        mock_get_tags.assert_not_called()

    # concurrent cold calls coalesce under the per-tag_type lock
    await kv.remove("tags_catalog_parody")
    call_count = 0

    async def _slow_tags(
        tag_type: str, page: int = 1, per_page: int = 100, sort: object = "popular"
    ) -> dict[str, object]:
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.05)
        return {
            "result": [
                {"id": 99, "type": tag_type, "name": "original", "slug": "original", "url": "", "count": 1000},
            ],
            "num_pages": 1,
            "total": 1,
        }

    with patch.object(NhentaiClient, "get_tags_by_type", side_effect=_slow_tags):
        results = await asyncio.gather(
            cached_client.get_all_tags_by_type("parody", minimum_count=5),
            cached_client.get_all_tags_by_type("parody", minimum_count=5),
            cached_client.get_all_tags_by_type("parody", minimum_count=5),
        )
    assert call_count == 1, f"expected 1 coalesced upstream call, got {call_count}"
    assert all([t["name"] for t in r] == ["original"] for r in results)
    print("Successfully verified KV taxonomy catalog cache, filtering consistency, and stampede lock!")


def test_no_trailing_slash_redirects():
    mock_page = {"result": [], "num_pages": 0, "per_page": 25, "total": 0}
    with patch.object(NhentaiClientWithCache, "get_homepage_paginated", new_callable=AsyncMock, return_value=mock_page):
        for path, expected_status in (
            ("/api/v1/libraries", 200),
            ("/api/v1/series?page=0", 200),
            ("/api/v1/collections", 200),
            ("/api/v1/tags", 200),
            ("/api/v1/books", 404),
            ("/api/v1/readlists", 404),
        ):
            resp = client.get(path, follow_redirects=False)
            assert resp.status_code == expected_status, (
                f"{path} returned {resp.status_code} (location={resp.headers.get('location')}), "
                f"expected direct {expected_status}"
            )
    print("Successfully verified direct responses without 307 trailing-slash redirects!")


def test_dead01_02_03_04_cleanup():
    assert not Path("src/extensions.py").exists()
    assert not hasattr(config_module, "ONION_BASE_URL")
    assert not hasattr(DownloadPool, "_update_progress_and_task")
    assert not hasattr(DownloadPool, "get_paginate_progress")
    assert not hasattr(DownloadPool, "is_downloading")
    assert not hasattr(DatabaseManager, "get_sync_session")
    assert not hasattr(DatabaseManager, "session_scope_sync")
    assert not hasattr(XMLReader, "parse_file")
    assert not hasattr(XMLReader, "dump")
    assert not hasattr(XMLIOWriter, "save")
    assert not hasattr(FileStatus, "PLACEHOLDER")
    for removed in ("extract_top_level_domain", "generate_cache_keys", "CacheEntry", "ThumbnailCache"):
        assert not hasattr(cache_module, removed), f"{removed} should be removed from src.utils.cache"
    for removed in ("add_genres", "add_publishers", "set_genres", "set_publishers"):
        assert not hasattr(MetadataCacheManager, removed), f"{removed} should be removed from MetadataCacheManager"

    assert not hasattr(app_module, "user_ctx")
    assert not hasattr(app_module, "context_middleware")
    for path in ("/", "/generate-api-key"):
        resp = client.get(path)
        assert resp.status_code == 200
        body = resp.json()
        assert body["stub"] is True
        assert "note" in body
        assert "api_key" in body
        assert "original_data" in body

    assert "__del__" not in CbzPage.__dict__

    # verify AutoDiscard.__del__ emits no warning during GC after shutdown_all
    warnings_seen: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.levelno >= logging.WARNING:
                warnings_seen.append(record.getMessage())

    handler = _Capture()
    ad_logger = logging.getLogger("AutoDiscard")
    ad_logger.addHandler(handler)
    try:
        dummy = type("DummyGC", (), {"_pages": [1]})()

        async def _exercise_gc() -> None:
            inst = AutoDiscard(dummy, "_pages", threshold=600)
            await AutoDiscard.shutdown_all()
            del inst
            gc.collect()

        asyncio.run(_exercise_gc())
    finally:
        ad_logger.removeHandler(handler)
    assert not warnings_seen, f"unexpected AutoDiscard warnings: {warnings_seen}"
    print("Successfully verified DEAD-01..04 cleanup and CbzPage/AutoDiscard lifecycle fixes!")


async def test_doh_hardening():
    from pyrate_limiter.extras.httpx_limiter import AsyncRateLimiterTransport  # noqa: PLC0415

    # composition check: DoHAsyncTransport must not inherit from AsyncRateLimiterTransport
    assert not issubclass(DoHAsyncTransport, AsyncRateLimiterTransport)
    providers = dict(DoHAsyncTransport.DOH_PROVIDERS)
    assert providers["https://1.1.1.1/dns-query"] is None
    assert providers["https://dns.google/dns-query"] == "8.8.8.8"
    assert providers["https://dns.quad9.net/dns-query"] == "9.9.9.9"

    calls: list[tuple[str, str, str | None]] = []

    class FakeInnerTransport(httpx.AsyncBaseTransport):
        def __init__(self, fail_hosts: set[str] | None = None) -> None:
            self.fail_hosts = fail_hosts or set()

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            calls.append((request.url.host, request.headers.get("Host", ""), request.extensions.get("sni_hostname")))
            if request.url.host in self.fail_hosts:
                raise httpx.ConnectError("simulated connect failure", request=request)
            return httpx.Response(200, text="ok")

    # fail-closed when all DoH providers fail
    old_fail_open = Config.get("DOH_FAIL_OPEN")
    DoHAsyncTransport._dns_cache.clear()
    try:
        Config.set("DOH_FAIL_OPEN", False)
        transport = DoHAsyncTransport(FakeInnerTransport())
        with patch("src.client.nhentai.dns.asyncquery.https", new_callable=AsyncMock) as mock_https:
            mock_https.side_effect = RuntimeError("doh down")
            try:
                await transport.handle_async_request(httpx.Request("GET", "https://failclosed.example/"))
                raise AssertionError("expected ConnectError when DOH_FAIL_OPEN is False")
            except httpx.ConnectError:
                pass
            assert calls == []
            # confirm bootstrap_address was passed for non-IP providers
            bootstraps = [call.kwargs.get("bootstrap_address") for call in mock_https.call_args_list]
            assert "8.8.8.8" in bootstraps and "9.9.9.9" in bootstraps

        # fail-open falls back to inner transport with original host
        DoHAsyncTransport._dns_cache.clear()
        Config.set("DOH_FAIL_OPEN", True)
        with patch("src.client.nhentai.dns.asyncquery.https", new_callable=AsyncMock, side_effect=RuntimeError("down")):
            resp = await transport.handle_async_request(httpx.Request("GET", "https://failopen.example/"))
            assert resp.status_code == 200
            assert calls[-1][0] == "failopen.example"

        # multi-IP failover promotes working IP to front of cache
        Config.set("DOH_FAIL_OPEN", False)
        DoHAsyncTransport._dns_cache.clear()
        calls.clear()
        failover_transport = DoHAsyncTransport(FakeInnerTransport(fail_hosts={"198.51.100.1"}))
        with patch.object(
            failover_transport,
            "_query_provider",
            new_callable=AsyncMock,
            return_value=(["198.51.100.1", "198.51.100.2"], 60.0),
        ):
            resp = await failover_transport.handle_async_request(httpx.Request("GET", "https://multi.example/"))
            assert resp.status_code == 200
            assert calls == [
                ("198.51.100.1", "multi.example", "multi.example"),
                ("198.51.100.2", "multi.example", "multi.example"),
            ]
            assert DoHAsyncTransport._dns_cache["multi.example"][0] == ["198.51.100.2", "198.51.100.1"]

        # refcounted lock stays identical across concurrent waiters
        lock_a = DoHAsyncTransport._acquire_host_lock("lock.example")
        lock_b = DoHAsyncTransport._acquire_host_lock("lock.example")
        assert lock_a is lock_b
        DoHAsyncTransport._release_host_lock("lock.example", lock_a)
        lock_c = DoHAsyncTransport._acquire_host_lock("lock.example")
        assert lock_c is lock_a
        DoHAsyncTransport._release_host_lock("lock.example", lock_b)
        DoHAsyncTransport._release_host_lock("lock.example", lock_c)
    finally:
        Config.set("DOH_FAIL_OPEN", old_fail_open)
        DoHAsyncTransport._dns_cache.clear()
    print("Successfully verified DoHAsyncTransport hardening!")


async def test_metadata_refresh_and_suggestions():
    gallery_id = 960001
    gallery_dir = Path(Config.gallery_path) / "english" / "refresh test"
    gallery_dir.mkdir(parents=True, exist_ok=True)
    cbz_path = gallery_dir / f"{gallery_id}.cbz"
    initial_detail = {
        "id": gallery_id,
        "media_id": "m-960001",
        "title": {"english": "Refresh Test", "japanese": None, "pretty": "Refresh Test"},
        "cover": {"path": "galleries/m-960001/cover.jpg", "width": 100, "height": 150},
        "thumbnail": {"path": "galleries/m-960001/thumb.jpg", "width": 100, "height": 150},
        "scanlator": "team-old",
        "upload_date": 1700000000,
        "tags": [
            {
                "id": 1,
                "type": "language",
                "name": "english",
                "slug": "english",
                "url": "/language/english/",
                "count": 1,
            },
            {"id": 2, "type": "tag", "name": "old tag", "slug": "old-tag", "url": "/tag/old-tag/", "count": 10},
        ],
        "num_pages": 2,
        "num_favorites": 5,
        "pages": [
            {
                "number": 1,
                "path": "galleries/m-960001/1.jpg",
                "width": 100,
                "height": 100,
                "thumbnail": "galleries/m-960001/1t.jpg",
                "thumbnail_width": 50,
                "thumbnail_height": 50,
            },
            {
                "number": 2,
                "path": "galleries/m-960001/2.jpg",
                "width": 100,
                "height": 100,
                "thumbnail": "galleries/m-960001/2t.jpg",
                "thumbnail_width": 50,
                "thumbnail_height": 50,
            },
        ],
    }
    updated_detail = json.loads(json.dumps(initial_detail))
    updated_detail["tags"].append(
        {"id": 3, "type": "tag", "name": "voted tag", "slug": "voted-tag", "url": "/tag/voted-tag/", "count": 20}
    )

    with zipfile.ZipFile(cbz_path, "w") as zf:
        zf.writestr("1.jpg", b"img1")
        zf.writestr("2.jpg", b"img2")
        xml_writer = XMLIOWriter()
        xml_writer.from_gallery_info(initial_detail, folder="refresh test", page_count=2)  # type: ignore[arg-type]
        with zf.open("ComicInfo.xml", "w") as f:
            xml_writer.write_to_file(f)

    GalleryScanner.clear_gallery_dirs()
    await cache_manager.save_series(initial_detail)  # type: ignore[arg-type]
    cbz_entry = await GalleryScanner.get_chapter_file(gallery_id)
    assert cbz_entry is not None
    await cbz_entry.get_info()
    assert cbz_entry._info_file.exists()

    # active download blocks refresh with 409
    pool = DownloadPool()
    pool._reserved.add(gallery_id)
    try:
        conflict = client.post(f"/api/v1/series/{gallery_id}/refresh")
        assert conflict.status_code == 409
    finally:
        pool._reserved.discard(gallery_id)

    # refresh bypasses SQLite cache and rewrites ComicInfo.xml in place
    with patch.object(NhentaiClient, "get_gallery", new_callable=AsyncMock, return_value=updated_detail) as mock_get:
        resp = client.post(f"/api/v1/series/{gallery_id}/refresh")
        assert resp.status_code == 200
        mock_get.assert_awaited_once_with(gallery_id)
        body = resp.json()
        assert body["cbzUpdated"] is True
        assert "tag: voted tag" in body["series"]["metadata"]["tags"]

    refreshed_db = await cache_manager.get_series(gallery_id)
    assert refreshed_db is not None
    assert any(t["name"] == "voted tag" for t in refreshed_db["tags"])

    with zipfile.ZipFile(cbz_path, "r") as zf:
        assert "1.jpg" in zf.namelist() and "2.jpg" in zf.namelist()
        xml = ComicInfoXML.from_string(zf.read("ComicInfo.xml").decode("utf-8"))
        assert "voted tag" in xml.tags
        assert xml.folder == "refresh test"

    # suggestions validation and passthrough
    assert client.get(f"/api/v1/series/{gallery_id}/suggestions", params={"tier": "invalid"}).status_code == 400
    fake_suggestions = {"result": [], "has_more": False, "total": 0}
    with patch.object(
        NhentaiClient, "get_gallery_suggestions", new_callable=AsyncMock, return_value=fake_suggestions
    ) as mock_sug:
        sug_resp = client.get(f"/api/v1/series/{gallery_id}/suggestions", params={"tier": "active", "limit": 5})
        assert sug_resp.status_code == 200
        assert sug_resp.json() == fake_suggestions
        mock_sug.assert_awaited_once_with(gallery_id, tier="active", limit=5)

    # cleanup
    shutil.rmtree(gallery_dir, ignore_errors=True)
    GalleryScanner.clear_gallery_dirs()
    print("Successfully verified metadata refresh, CBZ ComicInfo rewrite, and suggestions!")


async def test_offline_collection():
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
        all_ids = {s["id"] for s in off_all.json()["content"]}
        assert {str(gid_en), str(gid_jp)}.issubset(all_ids)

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
    print("Successfully verified offline collection endpoints and filtering!")


def _write_off_test_cbz(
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


async def test_off01_stale_sqlite_fallback():
    from sqlmodel import select  # noqa: PLC0415

    from src.models import Series  # noqa: PLC0415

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

    # backdate updated_at past TTL so normal cache read expires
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

            # explicit bypass_cache must not silently serve stale DB data
            fresh_only = await nh_client.get_gallery(gid, bypass_cache=True)
            assert fresh_only is None
    finally:
        client_logger.removeHandler(handler)
    print("Successfully verified OFF-01 stale SQLite fallback!")


async def test_off02_series_detail_local_fallback():
    gid = 980002
    gallery_dir = Path(Config.gallery_path) / "english" / "off02 fallback"
    cbz_path = gallery_dir / f"{gid}.cbz"
    _write_off_test_cbz(cbz_path, gid, title="Off02 Local Series", tag_name="offline-tag")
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
    print("Successfully verified OFF-02 series detail and HTML local fallback!")


async def test_off03_books_local_enrichment_and_fallback():
    gid = 980003
    gallery_dir = Path(Config.gallery_path) / "english" / "off03 books"
    cbz_path = gallery_dir / f"{gid}.cbz"
    detail = _write_off_test_cbz(
        cbz_path,
        gid,
        title="Off03 Books",
        tag_name="local-only-tag",
        images=[("1.jpg", b"x" * 100), ("2.png", b"y" * 250)],
    )
    expected_size = cbz_path.stat().st_size
    GalleryScanner.clear_gallery_dirs()

    # offline fallback returns real CBZ stats and metadata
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

    # online response keeps upstream metadata while enriching real CBZ stats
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
    print("Successfully verified OFF-03 books local enrichment and offline fallback!")


async def test_off04_page_manifest_local_cbz():
    gid = 980004
    gallery_dir = Path(Config.gallery_path) / "english" / "off04 pages"
    cbz_path = gallery_dir / f"{gid}.cbz"
    detail = _write_off_test_cbz(
        cbz_path,
        gid,
        title="Off04 Pages",
        images=[("10.webp", b"w" * 450), ("1.jpg", b"j" * 120), ("2.png", b"p" * 300)],
    )
    GalleryScanner.clear_gallery_dirs()

    # verify manifest uses ZIP central directory without calling ZipFile.read
    cbz_file = await GalleryScanner.get_chapter_file(gid)
    assert cbz_file is not None
    with patch.object(zipfile.ZipFile, "read", side_effect=AssertionError("must not decompress images")):
        manifest = await cbz_file.get_page_manifest()
    assert [(m.page, m.file_name, m.media_type, m.size_bytes) for m in manifest] == [
        (1, "1.jpg", "image/jpeg", 120),
        (2, "2.png", "image/png", 300),
        (10, "10.webp", "image/webp", 450),
    ]

    # offline: omits optional width/height, populates real size/sizeBytes/mediaType
    with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=None):
        resp = client.get(f"/api/v1/books/{gid}/pages")
        assert resp.status_code == 200
        pages = resp.json()
        assert [p["number"] for p in pages] == [1, 2, 10]
        assert [p["sizeBytes"] for p in pages] == [120, 300, 450]
        assert [p["mediaType"] for p in pages] == ["image/jpeg", "image/png", "image/webp"]
        assert all(p["size"] != "0 B" for p in pages)
        assert all("width" not in p and "height" not in p for p in pages)

    # online: preserves real CBZ sizeBytes and merges cached/upstream dimensions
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
    print("Successfully verified OFF-04 CBZ page manifest!")


async def test_off05_online_listing_enrichment():
    gid_local = 980005
    gid_remote = 980006
    gallery_dir = Path(Config.gallery_path) / "english" / "off05 listing"
    cbz_path = gallery_dir / f"{gid_local}.cbz"
    _write_off_test_cbz(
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
    print("Successfully verified OFF-05 online listing enrichment!")


async def test_dlbug01_error_finalizes_status():
    pool = DownloadPool()

    # partial failure where the last page errors out must finalize to MISSING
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
            assert progress.status == DownloadStatus.MISSING, f"expected MISSING, got {progress.status}"
    finally:
        await pool._remove_progress_and_task(gid_partial)

    # all-fail download must finalize to FAILED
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
            assert progress.status == DownloadStatus.FAILED, f"expected FAILED, got {progress.status}"
    finally:
        await pool._remove_progress_and_task(gid_all_fail)

    print("Successfully verified DLBUG-01 error callback finalizes progress status!")


async def test_dlbug02_invalid_metadata_marks_failed():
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
            assert progress.status == DownloadStatus.FAILED, f"expected FAILED, got {progress.status}"
    finally:
        await pool._remove_progress_and_task(gid)
    print("Successfully verified DLBUG-02 invalid metadata marks download FAILED!")


async def test_dlbug03_replace_overwrites_existing():
    pool = DownloadPool()
    gid = 990004
    img_dir = Path(Config.gallery_path) / "english" / "dlbug03" / str(gid)
    img_dir.mkdir(parents=True, exist_ok=True)
    target_path = img_dir / "1.jpg"
    if target_path.exists():
        target_path.unlink()

    async def racing_stream(page_path: str):
        # simulate concurrent writer creating destination before atomic swap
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
            assert progress.downloaded_images == 1, f"expected downloaded=1, failed={progress.failed_images}"
            assert progress.failed_images == 0
            assert progress.status == DownloadStatus.COMPLETED
        assert target_path.read_bytes() == b"new-bytes"
    finally:
        await pool._remove_progress_and_task(gid)
        shutil.rmtree(img_dir.parent, ignore_errors=True)
    print("Successfully verified DLBUG-03 replaces existing target on download swap!")


async def test_dlbug04_cbz_numeric_entry_order():
    pool = DownloadPool()
    gid = 990005
    gallery_dir = Path(Config.gallery_path) / "english" / "dlbug04"
    img_dir = gallery_dir / str(gid)
    img_dir.mkdir(parents=True, exist_ok=True)
    for name in ("1.jpg", "2.jpg", "10.jpg"):
        (img_dir / name).write_bytes(f"img-{name}".encode())

    gallery = _make_test_gallery(gid)
    try:
        pool._sync_save_cbz(gallery, gallery_dir, remove_images=True)  # type: ignore[arg-type]
        cbz_path = gallery_dir / f"{gid}.cbz"
        with zipfile.ZipFile(cbz_path, "r") as zf:
            names = zf.namelist()
        assert names == ["1.jpg", "2.jpg", "10.jpg", "ComicInfo.xml"], f"unexpected entry order: {names}"
    finally:
        shutil.rmtree(gallery_dir, ignore_errors=True)
    print("Successfully verified DLBUG-04 CBZ entries stored in numeric order!")


async def test_dlbug05_downloader_uses_cached_client():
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
        assert captured_self, "expected get_page_image_stream to be called"
        assert isinstance(captured_self[0], NhentaiClientWithCache), (
            f"expected NhentaiClientWithCache, got {type(captured_self[0]).__name__}"
        )
    finally:
        await pool._remove_progress_and_task(gid)
        shutil.rmtree(img_dir.parent, ignore_errors=True)
    print("Successfully verified DLBUG-05 downloader uses NhentaiClientWithCache!")


async def test_dlbug06_cache_suffix_lowercase():
    cached_client = NhentaiClientWithCache()
    media_id = "990007"
    cache_dir = Path(Config.cache_path) / "galleries" / media_id

    async def fake_stream(page_path: str):
        yield b"upper-ext-bytes"

    try:
        with patch.object(NhentaiClient, "get_page_image_stream", side_effect=fake_stream):
            chunks = [chunk async for chunk in cached_client.get_page_image_cache(1, media_id, "galleries/x/1.JPG")]
        assert b"".join(chunks) == b"upper-ext-bytes"
        actual_names = {p.name for p in cache_dir.iterdir()}
        assert "1.jpg" in actual_names, f"expected lowercase 1.jpg in {actual_names}"
    finally:
        shutil.rmtree(cache_dir, ignore_errors=True)
        await cached_client._kv.remove(f"image_{media_id}_page_1", type="image")
    print("Successfully verified DLBUG-06 page image cache writes lowercase suffix!")


asyncio.run(test_kv_cache())
asyncio.run(test_harvesting())
test_config_addr_env()
test_html_escaping()
asyncio.run(test_auth_headers())
asyncio.run(test_get_gallery_inflight())
asyncio.run(test_health_cdn_dependency())
test_health_status_codes()
asyncio.run(test_dl01_save_cbz_failure_cleanup())
asyncio.run(test_dl05_empty_pages_handling())
asyncio.run(test_dl05_distinguishes_no_images_from_language())
asyncio.run(test_dl02_uses_page_info_path())
asyncio.run(test_dl04_book_page_cache())
asyncio.run(test_dl03_add_releases_lock_during_io())
asyncio.run(test_api03_cancel_waits_and_delete_coordinates())
asyncio.run(test_api03_cancel_waits_for_save_thread())
asyncio.run(test_lang01_korean_and_boundary())
test_api02_redownload_round_trip()
test_api08_status_vocabulary_and_start_download()
test_komga_dto_parity()
test_xml01_round_trip_and_optional_folder()
asyncio.run(test_xml02_page_count_uses_archived_count())
test_xml03_canonical_mapping_and_zero()
asyncio.run(test_dl07_force_extract_ignores_caches())
asyncio.run(test_cbz01_zip_handles_closed_on_error())
asyncio.run(test_cbz02_matching_sorting_and_scan_isolation())
asyncio.run(test_cbz03_scanner_reconciles_deleted_and_preserves_case())
asyncio.run(test_cbz04_file_status_excludes_self_and_matches_id())
asyncio.run(test_cbz05_extract_sets_info_and_invalidates_stale_cache())
asyncio.run(test_dl06_graceful_shutdown())
test_api05_series_filters()
test_api06_stable_list_dto_and_pagination()
test_api07_route_coherence_and_cache()
asyncio.run(test_kv_taxonomy_catalog_cache())
test_no_trailing_slash_redirects()
test_dead01_02_03_04_cleanup()
asyncio.run(test_doh_hardening())
asyncio.run(test_metadata_refresh_and_suggestions())
asyncio.run(test_offline_collection())
asyncio.run(test_off01_stale_sqlite_fallback())
asyncio.run(test_off02_series_detail_local_fallback())
asyncio.run(test_off03_books_local_enrichment_and_fallback())
asyncio.run(test_off04_page_manifest_local_cbz())
asyncio.run(test_off05_online_listing_enrichment())
asyncio.run(test_dlbug01_error_finalizes_status())
asyncio.run(test_dlbug02_invalid_metadata_marks_failed())
asyncio.run(test_dlbug03_replace_overwrites_existing())
asyncio.run(test_dlbug04_cbz_numeric_entry_order())
asyncio.run(test_dlbug05_downloader_uses_cached_client())
asyncio.run(test_dlbug06_cache_suffix_lowercase())
asyncio.run(test_dl06_real_lifespan_closes_all_clients())


# Clean up
db_path = Path(Config.database_path)
asyncio.run(db_manager.close())
if db_path.exists():
    with contextlib.suppress(Exception):
        db_path.unlink()


print("\nAll integration & mock tests passed successfully!")
