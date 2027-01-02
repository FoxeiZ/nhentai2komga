# pyright: reportPrivateUsage=false
from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from src.client.nhentai import NhentaiClient, NhentaiClientWithCache
from src.config import Config
from src.downloader import DownloadPool, DownloadProgressWithLock
from src.enums import DownloadStatus
from src.manga import GalleryScanner, _GalleryScanner, make_gallery_path
from src.routes.series import (
    UNKNOWN_RELEASE_DATE,
    UNKNOWN_TIMESTAMP_ISO,
    MediaStatus,
    _parser,
    gallery_to_book_dto,
    gallery_to_series_dto,
    list_item_to_series_dto,
    render_html_page,
)
from src.utils.cache import KeyValueCacheManager, MetadataCacheManager
from src.utils.xml import ComicInfoXML, XMLIOWriter

from .conftest import make_test_gallery

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


async def test_taxonomy_routes_and_cache(client: TestClient, kv_cache: KeyValueCacheManager) -> None:
    for key in ("tags_catalog_category", "tags_catalog_group", "tags_catalog_tag", "tags_catalog_artist"):
        await kv_cache.remove(key)

    with patch.object(NhentaiClient, "get_tags_by_type", new_callable=AsyncMock) as mock_get_tags:
        mock_get_tags.return_value = {
            "result": [
                {"id": 1, "type": "category", "name": "doujinshi", "slug": "doujinshi", "url": "/c/1/", "count": 300},
                {"id": 2, "type": "category", "name": "manga", "slug": "manga", "url": "/c/2/", "count": 250},
                {"id": 3, "type": "category", "name": "misc", "slug": "misc", "url": "/c/3/", "count": 50},
            ],
            "num_pages": 1,
            "total": 3,
        }
        response = client.get("/api/v1/genres")
        assert response.status_code == 200
        assert response.json() == ["doujinshi", "manga"]
        mock_get_tags.assert_called_once_with("category", page=1, per_page=100, sort="popular")

    with patch.object(NhentaiClient, "get_tags_by_type", new_callable=AsyncMock) as mock_get_tags:
        response = client.get("/api/v1/genres")
        assert response.status_code == 200
        assert response.json() == ["doujinshi", "manga"]
        mock_get_tags.assert_not_called()

    with patch.object(NhentaiClient, "get_tags_by_type", new_callable=AsyncMock) as mock_get_tags:
        mock_get_tags.return_value = {
            "result": [
                {"id": 10, "type": "group", "name": "alice books", "slug": "ab", "url": "/g/ab/", "count": 250},
            ],
            "num_pages": 1,
            "total": 1,
        }
        response = client.get("/api/v1/publishers")
        assert response.status_code == 200
        assert response.json() == ["alice books"]
        mock_get_tags.assert_called_once_with("group", page=1, per_page=100, sort="popular")

    with patch.object(NhentaiClient, "get_tags_by_type", new_callable=AsyncMock) as mock_get_tags:
        mock_get_tags.return_value = {
            "result": [
                {"id": 100, "type": "tag", "name": "sole female", "slug": "sf", "url": "/t/sf/", "count": 1000},
            ],
            "num_pages": 1,
            "total": 1,
        }
        response = client.get("/api/v1/tags", follow_redirects=False)
        assert response.status_code == 200
        assert response.json() == ["sole female"]
        mock_get_tags.assert_called_once_with("tag", page=1, per_page=100, sort="popular")

    with patch.object(NhentaiClient, "get_tags_by_type", new_callable=AsyncMock) as mock_get_tags:
        mock_get_tags.return_value = {
            "result": [
                {"id": 50, "type": "artist", "name": "shindol", "slug": "shindol", "url": "/a/s/", "count": 12},
            ],
            "num_pages": 1,
            "total": 1,
        }
        response = client.get("/api/v1/authors")
        assert response.status_code == 200
        assert response.json() == [{"name": "shindol", "role": "writer"}]
        response_names = client.get("/api/v1/authors/names")
        assert response_names.json() == ["shindol"]

    col_resp = client.get("/api/v1/collections/123/series")
    assert col_resp.status_code == 200
    assert col_resp.json()["content"] == []
    assert col_resp.json()["empty"] is True


def test_html_escaping(client: TestClient) -> None:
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


def test_health_status_codes(client: TestClient) -> None:
    with (
        patch.object(NhentaiClientWithCache, "ping", new_callable=AsyncMock) as mock_ping,
        patch.object(NhentaiClientWithCache, "get_cdn_config", new_callable=AsyncMock) as mock_cdn,
    ):
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"
        mock_ping.assert_not_awaited()
        mock_cdn.assert_not_awaited()

    with patch.object(NhentaiClientWithCache, "ping", new_callable=AsyncMock, return_value=False):
        response = client.get("/api/v1/admin/health")
        assert response.status_code == 503
        assert response.json()["status"] == "error"

    with (
        patch.object(NhentaiClientWithCache, "ping", new_callable=AsyncMock, return_value=True),
        patch.object(
            NhentaiClientWithCache, "get_cdn_config", new_callable=AsyncMock, side_effect=RuntimeError("cdn down")
        ) as mock_cdn,
    ):
        response = client.get("/api/v1/admin/health")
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
        response = client.get("/api/v1/admin/health")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"


def test_komga_dto_parity(client: TestClient) -> None:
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

    gallery = make_test_gallery(940001)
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


async def test_dl04_book_page_cache(client: TestClient) -> None:
    gallery_with_path = make_test_gallery(910004)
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

    gallery_missing_path = make_test_gallery(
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


async def test_lang01_korean_and_boundary(client: TestClient) -> None:
    resp = client.get("/api/v1/libraries/lang-korean")
    assert resp.status_code == 200
    assert resp.json()["id"] == "lang-korean"

    korean_gallery = make_test_gallery(910050, title="Korean Test", language="korean")
    parsed = _parser(korean_gallery)  # type: ignore[arg-type]
    assert parsed["lang_code"] == "ko"
    korean_path = await make_gallery_path(gallery_title=parsed["parsed_title"], gallery_language="korean")
    assert korean_path.parent.name == "korean"

    unsupported_gallery = make_test_gallery(910051, title="Unsupported Test", language="klingon")
    with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=unsupported_gallery):
        assert client.get("/api/v1/series/910051/download-status").status_code == 400
        assert client.post("/api/v1/series/910051/download").status_code == 400


def test_api02_redownload_round_trip(client: TestClient) -> None:
    gallery = make_test_gallery(910020)
    with (
        patch("src.routes.series._delete_series_artifacts", new_callable=AsyncMock) as mock_del,
        patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery),
        patch.object(DownloadPool, "add", new_callable=AsyncMock, return_value="started") as mock_add,
    ):
        resp = client.post("/api/v1/series/910020/redownload", follow_redirects=False)
        assert resp.status_code == 200
        assert resp.json() == {"status": "started", "message": "download started"}
        mock_del.assert_awaited_once_with(910020)
        mock_add.assert_awaited_once_with(gallery, reservation_held=True)


def test_api08_status_vocabulary_and_start_download(client: TestClient) -> None:
    missing_ctx = DownloadProgressWithLock(
        gallery_id=910080,
        gallery_title="Partial",
        total_images=4,
        downloaded_images=2,
        failed_images=2,
        status=DownloadStatus.MISSING,
    )
    with patch.object(
        DownloadPool,
        "get_latest_status",
        new_callable=AsyncMock,
        return_value=missing_ctx._progress.to_queue_item(active=True),
    ):
        resp = client.get("/api/v1/series/910080/download-status")
        assert resp.status_code == 200
        assert resp.json()["status"] == "partial"

    gallery = make_test_gallery(910080)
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


def test_api05_series_filters(client: TestClient) -> None:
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
        assert client.get("/api/v1/series/", params={"library_id": bad_lib}).status_code == 400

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


def test_api06_stable_list_dto_and_pagination(client: TestClient) -> None:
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

    assert list_item_to_series_dto({**item, "tag_ids": [6346]})["metadata"]["language"] == "ja"  # type: ignore[arg-type]
    assert list_item_to_series_dto({**item, "tag_ids": [29963]})["metadata"]["language"] == "zh"  # type: ignore[arg-type]
    assert list_item_to_series_dto(item, language_id_map={99999: "korean"})["metadata"]["language"] == "ko"  # type: ignore[arg-type]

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

    gallery = make_test_gallery(950102)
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


def test_api07_route_coherence_and_cache(client: TestClient) -> None:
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

    gallery = make_test_gallery(950201)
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

    stub_resp = client.get("/api/v1/books", follow_redirects=False)
    assert stub_resp.status_code == 404
    assert stub_resp.text == "Won't be implemented"
    assert client.get("/api/v1/readlists", follow_redirects=False).status_code == 200
    assert client.get("/api/v1/readlists/nonexistent", follow_redirects=False).status_code == 404


def test_no_trailing_slash_redirects(client: TestClient) -> None:
    mock_page = {"result": [], "num_pages": 0, "per_page": 25, "total": 0}
    with patch.object(NhentaiClientWithCache, "get_homepage_paginated", new_callable=AsyncMock, return_value=mock_page):
        for path, expected_status in (
            ("/api/v1/libraries", 200),
            ("/api/v1/series?page=0", 200),
            ("/api/v1/collections", 200),
            ("/api/v1/tags", 200),
            ("/api/v1/books", 404),
            ("/api/v1/readlists", 200),
        ):
            resp = client.get(path, follow_redirects=False)
            assert resp.status_code == expected_status, (
                f"{path} returned {resp.status_code} (location={resp.headers.get('location')}), "
                f"expected direct {expected_status}"
            )


async def test_metadata_refresh_and_suggestions(client: TestClient, cache_manager: MetadataCacheManager) -> None:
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
            {"id": 1, "type": "language", "name": "english", "slug": "english", "url": "/l/en/", "count": 1},
            {"id": 2, "type": "tag", "name": "old tag", "slug": "old-tag", "url": "/t/old/", "count": 10},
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
        {"id": 3, "type": "tag", "name": "voted tag", "slug": "voted-tag", "url": "/t/voted/", "count": 20}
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

    pool = DownloadPool()
    pool._reserved.add(gallery_id)
    try:
        assert client.post(f"/api/v1/series/{gallery_id}/refresh").status_code == 409
    finally:
        pool._reserved.discard(gallery_id)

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

    assert client.get(f"/api/v1/series/{gallery_id}/suggestions", params={"tier": "invalid"}).status_code == 400
    fake_suggestions = {"result": [], "has_more": False, "total": 0}
    with patch.object(
        NhentaiClient, "get_gallery_suggestions", new_callable=AsyncMock, return_value=fake_suggestions
    ) as mock_sug:
        sug_resp = client.get(f"/api/v1/series/{gallery_id}/suggestions", params={"tier": "active", "limit": 5})
        assert sug_resp.status_code == 200
        assert sug_resp.json() == fake_suggestions
        mock_sug.assert_awaited_once_with(gallery_id, tier="active", limit=5)

    shutil.rmtree(gallery_dir, ignore_errors=True)
    GalleryScanner.clear_gallery_dirs()
