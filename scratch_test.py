# pyright: reportPrivateUsage=false
import asyncio
import contextlib
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from src.app import app
from src.client.nhentai import NhentaiClient, NhentaiClientWithCache
from src.config import Config
from src.db import DatabaseManager
from src.utils.cache import KeyValueCacheManager, MetadataCacheManager

db_file = Path(Config.database_path)
if db_file.exists():
    with contextlib.suppress(Exception):
        db_file.unlink()

db_manager = DatabaseManager()
cache_manager = MetadataCacheManager()
client = TestClient(app)

asyncio.run(db_manager.ensure_initialized())

print("Starting route endpoint smoke tests...")

# wrap all smoke tests to mock out the background tag updater task
with patch.object(
    NhentaiClientWithCache,
    "_background_update_tags",
    new_callable=AsyncMock,
) as mock_bg:
    # 1. test cold cache genres fallback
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
            ],
            "num_pages": 1,
            "total": 2,
        }

        response = client.get("/api/v1/genres")
        print(f"Cold GET /api/v1/genres status: {response.status_code}")
        print(f"Response: {response.json()}")
        assert response.status_code == 200
        assert set(response.json()) == {"doujinshi", "manga"}
        mock_get_tags.assert_called_once_with("category", page=1, per_page=100, sort="popular")

    # 2. test cached genres (no api call)
    with patch.object(
        NhentaiClient,
        "get_tags_by_type",
        new_callable=AsyncMock,
    ) as mock_get_tags:
        response = client.get("/api/v1/genres")
        print(f"Cached GET /api/v1/genres status: {response.status_code}")
        print(f"Response: {response.json()}")
        assert response.status_code == 200
        assert set(response.json()) == {"doujinshi", "manga"}
        mock_get_tags.assert_not_called()

    # 3. test cold cache publishers fallback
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

        response = client.get("/api/v1/tags")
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

        # check that newgenre and newpublisher were harvested to cache
        genres = await cache_manager.get_genres()
        publishers = await cache_manager.get_publishers()
        print(f"Harvested Genres in Cache: {genres}")
        print(f"Harvested Publishers in Cache: {publishers}")
        assert genres is not None and "newgenre" in genres
        assert publishers is not None and "newpublisher" in publishers

        # check that full series detail is cached in database
        cached_series = await cache_manager.get_series(123456)
        assert cached_series is not None
        assert cached_series["title"]["english"] == "Awesome Comic Book"
        assert len(cached_series.get("pages", [])) == 1
        assert cached_series.get("pages", [])[0]["number"] == 1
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

    # verify initially all are present
    assert await kv.get("permanent_neg_one") == "val1"
    assert await kv.get("permanent_none") == "val2"
    assert await kv.get("expiring_soon") == "val3"

    # wait/simulate time passing
    with patch("time.time", return_value=time.time() + 10.0):
        # permanent_neg_one and permanent_none should not be expired
        assert await kv.get("permanent_neg_one") == "val1"
        assert await kv.get("permanent_none") == "val2"
        # expiring_soon should be expired
        assert await kv.get("expiring_soon") is None

        # discard_expired should remove expiring_soon but keep permanent entries
        await kv.discard_expired()

    # verify permanent ones still exist in database, expired one is discarded
    assert await kv.get("permanent_neg_one") == "val1"
    assert await kv.get("permanent_none") == "val2"

    print("Successfully verified KeyValueCacheManager -1 and None TTL support!")


asyncio.run(test_kv_cache())
asyncio.run(test_harvesting())


# Clean up
db_path = Path(Config.database_path)
asyncio.run(db_manager.close())
if db_path.exists():
    with contextlib.suppress(Exception):
        db_path.unlink()


print("\nAll integration & mock tests passed successfully!")
