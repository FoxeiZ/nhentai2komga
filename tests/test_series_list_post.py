# pyright: reportPrivateUsage=false
from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from src.client.nhentai import NhentaiClientWithCache
from src.config import Config
from src.manga import GalleryScanner

from .conftest import write_off_test_cbz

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
