# pyright: reportPrivateUsage=false
from __future__ import annotations

import asyncio
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from src.client.nhentai import NhentaiClientWithCache
from src.config import Config
from src.db import DatabaseManager
from src.downloader import DownloadPool
from src.manga import GalleryScanner
from src.utils.library_state import get_read_progress_map, set_readlist_tachiyomi_progress
from src.utils.series_search import parse_series_search

from .conftest import make_test_gallery, write_off_test_cbz

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


def test_post_series_list_translates_conditions_and_fulltext(client: TestClient) -> None:
    fake_page = {
        "result": [
            {
                "id": 630001,
                "media_id": "m-630001",
                "english_title": "Post List Match",
                "japanese_title": None,
                "thumbnail": "t.jpg",
                "thumbnail_width": 200,
                "thumbnail_height": 300,
                "num_pages": 12,
                "tag_ids": [],
            }
        ],
        "num_pages": 1,
        "per_page": 25,
        "total": 1,
    }

    with patch.object(
        NhentaiClientWithCache, "search_paginated", new_callable=AsyncMock, return_value=fake_page
    ) as mock_search:
        payload = {
            "fullTextSearch": "keyword",
            "condition": {
                "allOf": [
                    {"libraryId": {"operator": "is", "value": "lang-english"}},
                    {"libraryId": {"operator": "is", "value": "sort-popular"}},
                    {"tag": {"operator": "is", "value": "glasses"}},
                    {"genre": {"operator": "is", "value": "manga"}},
                    {"author": {"operator": "is", "value": {"name": "alice", "role": "writer"}}},
                    {"seriesStatus": {"operator": "is", "value": "ENDED"}},
                ]
            },
        }
        resp = client.post("/api/v1/series/list", params={"page": 0}, json=payload)
        assert resp.status_code == 200
        body = resp.json()
        assert body["totalElements"] == 1
        assert body["content"][0]["id"] == "630001"
        assert mock_search.call_count == 1
        query_arg, sort_arg, page_arg = mock_search.call_args.args[:3]
        assert "keyword" in query_arg
        assert 'tag:"glasses"' in query_arg
        assert 'category:"manga"' in query_arg
        assert 'artist:"alice"' in query_arg
        assert 'language:"english"' in query_arg
        assert sort_arg == "popular"
        assert page_arg == 1


def test_post_series_list_empty_offline_deleted_and_read_status(client: TestClient) -> None:
    gid = 630010
    cbz_dir = Path(Config.gallery_path) / "english" / "post-list-local"
    write_off_test_cbz(cbz_dir / f"{gid}.cbz", gid, title="Post List Offline")
    GalleryScanner.clear_gallery_dirs()

    fake_home = {
        "result": [
            {
                "id": 630011,
                "media_id": "m-630011",
                "english_title": "Home Entry",
                "japanese_title": None,
                "thumbnail": "t.jpg",
                "thumbnail_width": 200,
                "thumbnail_height": 300,
                "num_pages": 10,
                "tag_ids": [],
            }
        ],
        "num_pages": 1,
        "per_page": 25,
        "total": 1,
    }
    try:
        # empty body delegates to homepage
        with patch.object(
            NhentaiClientWithCache, "get_homepage_paginated", new_callable=AsyncMock, return_value=fake_home
        ):
            home_resp = client.post("/api/v1/series/list", json={})
            assert home_resp.status_code == 200
            assert home_resp.json()["content"][0]["id"] == "630011"

        # deleted=isTrue returns empty page
        del_resp = client.post("/api/v1/series/list", json={"condition": {"deleted": {"operator": "isTrue"}}})
        assert del_resp.status_code == 200
        assert del_resp.json()["empty"] is True

        # collectionId=offline queries local CBZs
        off_resp = client.post(
            "/api/v1/series/list",
            json={"condition": {"collectionId": {"operator": "is", "value": "offline"}}},
        )
        assert off_resp.status_code == 200
        assert str(gid) in {item["id"] for item in off_resp.json()["content"]}

        # readStatus is=READ returns marked series
        assert client.patch(f"/api/v1/books/{gid}/read-progress", json={"completed": True}).status_code == 204
        read_resp = client.post(
            "/api/v1/series/list",
            json={"condition": {"readStatus": {"operator": "is", "value": "READ"}}},
        )
        assert read_resp.status_code == 200
        assert str(gid) in {item["id"] for item in read_resp.json()["content"]}

        # contradictory readStatus filter (is READ and isNot READ) returns empty
        contradiction = client.post(
            "/api/v1/series/list",
            json={
                "condition": {
                    "allOf": [
                        {"readStatus": {"operator": "is", "value": "READ"}},
                        {"readStatus": {"operator": "isNot", "value": "READ"}},
                    ]
                }
            },
        )
        assert contradiction.status_code == 200
        assert contradiction.json()["empty"] is True
    finally:
        client.delete(f"/api/v1/books/{gid}/read-progress")
        shutil.rmtree(cbz_dir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()


def test_series_list_and_get_honor_size_unpaged_and_sort(client: TestClient) -> None:
    gid_a = 630021
    gid_b = 630022
    gid_c = 630023
    cbz_dir = Path(Config.gallery_path) / "english" / "sort-size-test"
    write_off_test_cbz(cbz_dir / f"{gid_a}.cbz", gid_a, title="Alpha Story")
    write_off_test_cbz(cbz_dir / f"{gid_b}.cbz", gid_b, title="Beta Story")
    write_off_test_cbz(cbz_dir / f"{gid_c}.cbz", gid_c, title="Gamma Story")
    GalleryScanner.clear_gallery_dirs()
    try:
        resp = client.post(
            "/api/v1/series/list",
            params={"page": 0, "size": 2, "sort": "metadata.titleSort,desc"},
            json={"condition": {"collectionId": {"operator": "is", "value": "offline"}}},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["size"] == 2
        assert body["numberOfElements"] == 2
        assert body["sort"]["sorted"] is True
        titles = [item["metadata"]["title"] for item in body["content"]]
        assert titles == sorted(titles, reverse=True)

        unpaged = client.post(
            "/api/v1/series/list",
            params={"unpaged": "true"},
            json={"condition": {"collectionId": {"operator": "is", "value": "offline"}}},
        )
        assert unpaged.status_code == 200
        assert unpaged.json()["pageable"]["unpaged"] is True
        assert unpaged.json()["numberOfElements"] >= 3

        fake_page = {
            "result": [
                {
                    "id": 630031,
                    "media_id": "m-630031",
                    "english_title": "Popular One",
                    "japanese_title": None,
                    "thumbnail": "t.jpg",
                    "thumbnail_width": 200,
                    "thumbnail_height": 300,
                    "num_pages": 10,
                    "tag_ids": [],
                }
            ],
            "num_pages": 1,
            "per_page": 25,
            "total": 1,
        }
        with patch.object(
            NhentaiClientWithCache, "search_paginated", new_callable=AsyncMock, return_value=fake_page
        ) as mock_search:
            get_resp = client.get("/api/v1/series", params={"sort": "popular-week"})
            assert get_resp.status_code == 200
            assert get_resp.json()["sort"]["sorted"] is True
            assert mock_search.call_args.args[1] == "popular-week"
    finally:
        shutil.rmtree(cbz_dir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()


def test_parse_series_search_preserves_any_of(client: TestClient) -> None:
    parsed = parse_series_search(
        {
            "condition": {
                "anyOf": [
                    {"tag": {"operator": "is", "value": "alpha"}},
                    {"tag": {"operator": "is", "value": "beta"}},
                ]
            }
        }
    )
    assert parsed.tags == []
    assert len(parsed.any_of_branches) == 2
    assert parsed.any_of_branches[0].tags == ["alpha"]
    assert parsed.any_of_branches[1].tags == ["beta"]

    rs_parsed = parse_series_search(
        {
            "condition": {
                "anyOf": [
                    {"readStatus": {"operator": "is", "value": "READ"}},
                    {"readStatus": {"operator": "is", "value": "IN_PROGRESS"}},
                ]
            }
        }
    )
    assert rs_parsed.read_statuses == {"READ", "IN_PROGRESS"}
    assert rs_parsed.any_of_branches == []

    gid_1 = 630041
    gid_2 = 630042
    cbz_dir = Path(Config.gallery_path) / "english" / "anyof-offline-test"
    write_off_test_cbz(cbz_dir / f"{gid_1}.cbz", gid_1, title="Alpha Entry")
    write_off_test_cbz(cbz_dir / f"{gid_2}.cbz", gid_2, title="Beta Entry")
    GalleryScanner.clear_gallery_dirs()
    try:
        resp = client.post(
            "/api/v1/series/list",
            json={
                "condition": {
                    "allOf": [
                        {"collectionId": {"operator": "is", "value": "offline"}},
                        {
                            "anyOf": [
                                {"title": {"operator": "contains", "value": "Alpha Entry"}},
                                {"title": {"operator": "contains", "value": "Beta Entry"}},
                            ]
                        },
                    ]
                }
            },
        )
        assert resp.status_code == 200
        ids = {item["id"] for item in resp.json()["content"]}
        assert {str(gid_1), str(gid_2)}.issubset(ids)
    finally:
        shutil.rmtree(cbz_dir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()


async def test_refresh_series_reserves_gallery_id(client: TestClient) -> None:
    gid = 630051
    pool = DownloadPool()
    saw_reserved = False
    gallery = make_test_gallery(gid, title="Refresh Reserve Test")

    async def _slow_get_gallery(gallery_id: int, bypass_cache: bool = False) -> dict[str, object]:
        nonlocal saw_reserved
        saw_reserved = await pool.is_active(gallery_id)
        await asyncio.sleep(0.05)
        return gallery  # type: ignore[return-value]

    with patch.object(NhentaiClientWithCache, "get_gallery", side_effect=_slow_get_gallery):
        resp = client.post(f"/api/v1/series/{gid}/refresh")
    assert resp.status_code == 200
    assert saw_reserved is True
    assert await pool.is_active(gid) is False


async def test_set_readlist_tachiyomi_progress_single_transaction() -> None:
    db = DatabaseManager()
    orig_scope = db.session_scope
    scope_entries = 0

    @asynccontextmanager
    async def _counting_scope():
        nonlocal scope_entries
        scope_entries += 1
        async with orig_scope() as session:
            yield session

    with patch.object(db, "session_scope", _counting_scope):
        await set_readlist_tachiyomi_progress(["630061", "630062", "630063"], 2, user_id="tx-user")

    assert scope_entries == 1
    pmap = await get_read_progress_map(["630061", "630062", "630063"], user_id="tx-user")
    assert set(pmap.keys()) == {"630061", "630062"}
    assert pmap["630061"]["completed"] is True
    assert pmap["630062"]["completed"] is True
    await set_readlist_tachiyomi_progress(["630061", "630062", "630063"], 0, user_id="tx-user")


def test_change_password_message_when_auth_disabled(client: TestClient) -> None:
    old_enabled = Config.auth_enabled
    Config.set("AUTH_ENABLED", False)
    try:
        resp = client.post(
            "/api/v2/users/me/password",
            json={"currentPassword": "old-password", "newPassword": "new-password"},
        )
        assert resp.status_code == 400
        assert "AUTH_ENABLED=true" in resp.json()["detail"]
    finally:
        Config.set("AUTH_ENABLED", old_enabled)
