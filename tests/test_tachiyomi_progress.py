# pyright: reportPrivateUsage=false
from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from src.client.nhentai import NhentaiClientWithCache
from src.config import Config
from src.utils.auth import create_api_key, create_user, delete_user

from .conftest import make_test_gallery

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


def test_series_tachiyomi_read_progress_matches_openapi(client: TestClient) -> None:
    spec = json.loads(Path("komga-openapi.json").read_text(encoding="utf-8"))
    required_fields = spec["components"]["schemas"]["TachiyomiReadProgressV2Dto"]["required"]

    gid = 620001
    gallery = make_test_gallery(
        gid,
        title="Tachiyomi Series",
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
            for i in range(1, 4)
        ],
    )

    assert client.get("/api/v2/series/bad-id/read-progress/tachiyomi").status_code == 400
    assert (
        client.put(
            f"/api/v2/series/{gid}/read-progress/tachiyomi",
            json={"lastBookNumberSortRead": -1.0},
        ).status_code
        == 400
    )

    with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=gallery):
        try:
            initial = client.get(f"/api/v2/series/{gid}/read-progress/tachiyomi")
            assert initial.status_code == 200
            body = initial.json()
            for field in required_fields:
                assert field in body
            assert body["booksCount"] == 1
            assert body["booksUnreadCount"] == 1
            assert body["lastReadContinuousNumberSort"] == 0.0
            assert body["maxNumberSort"] == 1.0

            # partial progress reported via PATCH shows inProgress=1, continuous=0.0
            assert client.patch(f"/api/v1/books/{gid}/read-progress", json={"page": 1}).status_code == 204
            mid = client.get(f"/api/v2/series/{gid}/read-progress/tachiyomi").json()
            assert mid["booksInProgressCount"] == 1
            assert mid["booksReadCount"] == 0
            assert mid["lastReadContinuousNumberSort"] == 0.0

            # PUT >= 1.0 marks completed
            assert (
                client.put(
                    f"/api/v2/series/{gid}/read-progress/tachiyomi",
                    json={"lastBookNumberSortRead": 1.0},
                ).status_code
                == 204
            )
            done = client.get(f"/api/v2/series/{gid}/read-progress/tachiyomi").json()
            assert done["booksReadCount"] == 1
            assert done["booksUnreadCount"] == 0
            assert done["lastReadContinuousNumberSort"] == 1.0

            # PUT 0.0 clears progress back to unread
            assert (
                client.put(
                    f"/api/v2/series/{gid}/read-progress/tachiyomi",
                    json={"lastBookNumberSortRead": 0.0},
                ).status_code
                == 204
            )
            reset = client.get(f"/api/v2/series/{gid}/read-progress/tachiyomi").json()
            assert reset["booksUnreadCount"] == 1
            assert reset["booksReadCount"] == 0
            assert reset["lastReadContinuousNumberSort"] == 0.0
        finally:
            client.delete(f"/api/v1/books/{gid}/read-progress")


async def test_readlist_tachiyomi_read_progress_and_user_isolation(client: TestClient) -> None:
    spec = json.loads(Path("komga-openapi.json").read_text(encoding="utf-8"))
    required_fields = spec["components"]["schemas"]["TachiyomiReadProgressDto"]["required"]

    old_enabled = Config.auth_enabled
    old_key = Config.api_key
    Config.set("AUTH_ENABLED", True)
    Config.set("API_KEY", None)
    await create_user("alice-t", "pw-alice-t", email="alice-t@example.test")
    await create_user("bob-t", "pw-bob-t", email="bob-t@example.test")
    alice = {"X-API-Key": (await create_api_key("alice-t", "test"))["key"]}
    bob = {"X-API-Key": (await create_api_key("bob-t", "test"))["key"]}
    b1, b2, b3 = "620011", "620012", "620013"

    try:
        rl_id = client.post(
            "/api/v1/readlists",
            json={"name": "Mihon List", "summary": "", "ordered": True, "bookIds": [b1, b2, b3]},
            headers=alice,
        ).json()["id"]

        assert client.get("/api/v1/readlists/missing/read-progress/tachiyomi", headers=alice).status_code == 404
        assert client.get(f"/api/v1/readlists/{rl_id}/read-progress/tachiyomi", headers=bob).status_code == 404
        assert (
            client.put(
                f"/api/v1/readlists/{rl_id}/read-progress/tachiyomi",
                json={"lastBookRead": -1},
                headers=alice,
            ).status_code
            == 400
        )

        # mark first 2 books read
        assert (
            client.put(
                f"/api/v1/readlists/{rl_id}/read-progress/tachiyomi",
                json={"lastBookRead": 2},
                headers=alice,
            ).status_code
            == 204
        )
        p2 = client.get(f"/api/v1/readlists/{rl_id}/read-progress/tachiyomi", headers=alice).json()
        for field in required_fields:
            assert field in p2
        assert p2["booksCount"] == 3
        assert p2["booksReadCount"] == 2
        assert p2["booksUnreadCount"] == 1
        assert p2["lastReadContinuousIndex"] == 2

        # shrink back to 1 book read
        assert (
            client.put(
                f"/api/v1/readlists/{rl_id}/read-progress/tachiyomi",
                json={"lastBookRead": 1},
                headers=alice,
            ).status_code
            == 204
        )
        p1 = client.get(f"/api/v1/readlists/{rl_id}/read-progress/tachiyomi", headers=alice).json()
        assert p1["booksReadCount"] == 1
        assert p1["booksUnreadCount"] == 2
        assert p1["lastReadContinuousIndex"] == 1

        # mark book 3 completed with gap at book 2 -> continuous index stays 1
        with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=None):
            assert (
                client.patch(f"/api/v1/books/{b3}/read-progress", json={"completed": True}, headers=alice).status_code
                == 204
            )
        pgap = client.get(f"/api/v1/readlists/{rl_id}/read-progress/tachiyomi", headers=alice).json()
        assert pgap["booksReadCount"] == 2
        assert pgap["lastReadContinuousIndex"] == 1

        # bob's series progress remains completely untouched
        bob_prog = client.get(f"/api/v2/series/{b1}/read-progress/tachiyomi", headers=bob).json()
        assert bob_prog["booksUnreadCount"] == 1

        client.delete(f"/api/v1/readlists/{rl_id}", headers=alice)
        for bid in (b1, b2, b3):
            client.delete(f"/api/v1/books/{bid}/read-progress", headers=alice)
    finally:
        await delete_user("alice-t")
        await delete_user("bob-t")
        Config.set("AUTH_ENABLED", old_enabled)
        Config.set("API_KEY", old_key)
