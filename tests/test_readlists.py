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


def test_readlist_crud_and_books_order(client: TestClient) -> None:
    spec = json.loads(Path("komga-openapi.json").read_text(encoding="utf-8"))
    required_fields = spec["components"]["schemas"]["ReadListDto"]["required"]

    g1 = make_test_gallery(510001, title="RL Book One")
    g2 = make_test_gallery(510002, title="RL Book Two")

    # validation
    assert (
        client.post(
            "/api/v1/readlists", json={"name": "", "summary": "", "ordered": True, "bookIds": ["510001"]}
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/v1/readlists", json={"name": "Empty", "summary": "", "ordered": True, "bookIds": []}
        ).status_code
        == 400
    )

    # create
    created_resp = client.post(
        "/api/v1/readlists",
        json={"name": "Favorites", "summary": "Top picks", "ordered": True, "bookIds": ["510002", "510001", "510002"]},
    )
    assert created_resp.status_code == 200
    rl = created_resp.json()
    for field in required_fields:
        assert field in rl
    rl_id = rl["id"]
    assert rl["bookIds"] == ["510002", "510001"]

    # list & search
    listed = client.get("/api/v1/readlists", params={"search": "fav"})
    assert listed.status_code == 200
    assert any(item["id"] == rl_id for item in listed.json()["content"])

    # get by id
    assert client.get(f"/api/v1/readlists/{rl_id}").json()["name"] == "Favorites"

    # books listing preserves exact readlist order
    async def fake_get_gallery(gid: int):
        return {510001: g1, 510002: g2}.get(gid)

    with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, side_effect=fake_get_gallery):
        books_resp = client.get(f"/api/v1/readlists/{rl_id}/books")
        assert books_resp.status_code == 200
        assert [b["id"] for b in books_resp.json()["content"]] == ["510002", "510001"]

    # patch updates metadata and reverses order
    patched = client.patch(
        f"/api/v1/readlists/{rl_id}",
        json={"name": "Updated Favorites", "bookIds": ["510001", "510002"]},
    )
    assert patched.status_code == 200
    assert patched.json()["name"] == "Updated Favorites"
    assert patched.json()["bookIds"] == ["510001", "510002"]

    # delete
    assert client.delete(f"/api/v1/readlists/{rl_id}").status_code == 204
    assert client.get(f"/api/v1/readlists/{rl_id}").status_code == 404
    assert client.delete(f"/api/v1/readlists/{rl_id}").status_code == 404
