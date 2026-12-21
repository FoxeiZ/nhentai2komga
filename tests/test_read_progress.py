# pyright: reportPrivateUsage=false
from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from src.client.nhentai import NhentaiClientWithCache

from .conftest import make_test_gallery

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


def test_read_progress_lifecycle_and_komga_schema(client: TestClient) -> None:
    gid = 500001
    gallery = make_test_gallery(
        gid,
        title="Progress Test",
        pages=[
            {
                "number": i,
                "path": f"g/{i}.jpg",
                "width": 100,
                "height": 100,
                "thumbnail": "",
                "thumbnail_width": 50,
                "thumbnail_height": 50,
            }
            for i in range(1, 5)
        ],
    )
    spec = json.loads(Path("komga-openapi.json").read_text(encoding="utf-8"))
    required_fields = spec["components"]["schemas"]["ReadProgressDto"]["required"]

    with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery):
        # validation errors
        assert client.patch(f"/api/v1/books/{gid}/read-progress", json={}).status_code == 400
        assert client.patch(f"/api/v1/books/{gid}/read-progress", json={"page": 0}).status_code == 400

        # mark in progress (page 2 of 4)
        assert client.patch(f"/api/v1/books/{gid}/read-progress", json={"page": 2}).status_code == 204
        books_resp = client.get(f"/api/v1/series/{gid}/books")
        assert books_resp.status_code == 200
        rp = books_resp.json()["content"][0]["readProgress"]
        for field in required_fields:
            assert field in rp
        assert rp["page"] == 2
        assert rp["completed"] is False

        series_dto = client.get(f"/api/v1/series/{gid}").json()
        assert series_dto["booksInProgressCount"] == 1
        assert series_dto["booksReadCount"] == 0
        assert series_dto["booksUnreadCount"] == 0

        # reaching last page marks completed automatically
        assert client.patch(f"/api/v1/books/{gid}/read-progress", json={"page": 4}).status_code == 204
        rp_done = client.get(f"/api/v1/series/{gid}/books").json()["content"][0]["readProgress"]
        assert rp_done["completed"] is True
        series_done = client.get(f"/api/v1/series/{gid}").json()
        assert series_done["booksReadCount"] == 1
        assert series_done["booksInProgressCount"] == 0

        # explicit delete marks unread
        assert client.delete(f"/api/v1/books/{gid}/read-progress").status_code == 204
        assert "readProgress" not in client.get(f"/api/v1/series/{gid}/books").json()["content"][0]
        series_unread = client.get(f"/api/v1/series/{gid}").json()
        assert series_unread["booksUnreadCount"] == 1
        assert series_unread["booksReadCount"] == 0
