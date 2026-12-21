# pyright: reportPrivateUsage=false
from __future__ import annotations

import asyncio
import os
import time
from unittest.mock import AsyncMock, MagicMock, patch

from src.client.nhentai import NhentaiClient, NhentaiClientWithCache
from src.config import Config, ConfigSingleton
from src.utils.cache import KeyValueCacheManager, MetadataCacheManager


async def test_harvesting(cache_manager: MetadataCacheManager) -> None:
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

        cached_series = await cache_manager.get_series(123456)
        assert cached_series is not None
        assert cached_series["title"]["english"] == "Awesome Comic Book"
        assert len(cached_series.get("pages", [])) == 1
        assert cached_series.get("pages", [])[0]["number"] == 1
        assert await KeyValueCacheManager().get("tags_catalog_parody") is None

    with patch.object(nhentai_client._client, "get", new_callable=AsyncMock) as mock_get_second:
        gallery_second = await nhentai_client.get_gallery(123456)
        assert gallery_second is not None
        assert gallery_second["title"]["english"] == "Awesome Comic Book"
        mock_get_second.assert_not_called()


async def test_kv_cache(kv_cache: KeyValueCacheManager) -> None:
    await kv_cache.put("permanent_neg_one", "val1", ttl=-1)
    await kv_cache.put("permanent_none", "val2", ttl=None)
    await kv_cache.put("expiring_soon", "val3", ttl=0.1)
    await kv_cache.put("expiring_json", {"a": 1}, ttl=0.1)

    assert await kv_cache.get("permanent_neg_one") == "val1"
    assert await kv_cache.get("permanent_none") == "val2"
    assert await kv_cache.get("expiring_soon") == "val3"
    assert await kv_cache.get("expiring_json") == {"a": 1}

    await kv_cache.put("json_dict_default", {"nested": [1, 2], "ok": True}, ttl=-1)
    assert await kv_cache.get("json_dict_default") == {"nested": [1, 2], "ok": True}
    await kv_cache.put("json_list_default", ["a", "b"], ttl=-1)
    assert await kv_cache.get("json_list_default") == ["a", "b"]
    await kv_cache.put("json_explicit", {"explicit": True}, ttl=-1, type="json")
    assert await kv_cache.get("json_explicit") == {"explicit": True}
    assert await kv_cache.get("json_explicit", type="image") is None
    await kv_cache.remove("json_explicit")
    assert await kv_cache.get("json_explicit") is None

    await kv_cache.put("typed_transition", "plain", ttl=-1)
    await kv_cache.put("typed_transition", {"now": "json"}, ttl=-1)
    assert await kv_cache.get("typed_transition") == {"now": "json"}

    with patch("time.time", return_value=time.time() + 10.0):
        assert await kv_cache.get("permanent_neg_one") == "val1"
        assert await kv_cache.get("permanent_none") == "val2"
        assert await kv_cache.get("expiring_soon") is None
        assert await kv_cache.get("expiring_json") is None
        await kv_cache.discard_expired()

    assert await kv_cache.get("permanent_neg_one") == "val1"
    assert await kv_cache.get("permanent_none") == "val2"
    assert await kv_cache.get("expiring_json") is None


def test_config_addr_env() -> None:
    fresh = ConfigSingleton.__new__(ConfigSingleton)
    fresh._config = {}
    with patch.dict(os.environ, {"ADDR": "127.0.0.1:6123"}):
        fresh._load_from_env()
    assert fresh.addr == "127.0.0.1:6123"
    assert fresh.host == "127.0.0.1"
    assert fresh.port == 6123


async def test_kv_taxonomy_catalog_cache(kv_cache: KeyValueCacheManager) -> None:
    cached_client = NhentaiClientWithCache()

    for removed in ("_tag_worker_task", "_tag_update_queue", "_running_tag_updates", "_background_update_tags"):
        assert not hasattr(cached_client, removed), f"{removed} should be removed from NhentaiClientWithCache"
    assert not hasattr(Config, "background_tag_fetch_enabled")
    assert not hasattr(MetadataCacheManager, "get_genres")
    assert not hasattr(MetadataCacheManager, "get_publishers")

    await kv_cache.remove("tags_catalog_category")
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

    with patch.object(NhentaiClient, "get_tags_by_type", new_callable=AsyncMock) as mock_get_tags:
        warm = await cached_client.get_all_tags_by_type("category", minimum_count=200)
        assert warm == cold
        broader = await cached_client.get_all_tags_by_type("category", minimum_count=10)
        assert [t["name"] for t in broader] == ["doujinshi", "manga", "misc"]
        mock_get_tags.assert_not_called()

    await kv_cache.remove("tags_catalog_parody")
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
