# pyright: reportPrivateUsage=false
from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from src.client.nhentai import NhentaiClientWithCache
from src.config import Config
from src.manga import GalleryScanner

from .conftest import make_test_gallery, write_off_test_cbz

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


def test_get_book_by_id_online_cbz_and_errors(client: TestClient) -> None:
    gid_online = 610001
    gid_local = 610002
    gid_missing = 610999

    gallery_online = make_test_gallery(gid_online, title="Book Detail Online")
    cbz_dir = Path(Config.gallery_path) / "english" / "book-detail-local"
    cbz_path = cbz_dir / f"{gid_local}.cbz"
    write_off_test_cbz(cbz_path, gid_local, title="Book Detail Local")
    GalleryScanner.clear_gallery_dirs()

    assert client.get("/api/v1/books/not-an-id").status_code == 400

    async def fake_get_gallery(gid: int):
        return {gid_online: gallery_online}.get(gid)

    try:
        with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, side_effect=fake_get_gallery):
            assert client.get(f"/api/v1/books/{gid_missing}").status_code == 404

            assert client.patch(f"/api/v1/books/{gid_online}/read-progress", json={"page": 1}).status_code == 204
            online_resp = client.get(f"/api/v1/books/{gid_online}")
            assert online_resp.status_code == 200
            online_book = online_resp.json()
            assert online_book["id"] == str(gid_online)
            assert online_book["seriesId"] == str(gid_online)
            assert online_book["readProgress"]["completed"] is True

            local_resp = client.get(f"/api/v1/books/{gid_local}")
            assert local_resp.status_code == 200
            local_book = local_resp.json()
            assert local_book["id"] == str(gid_local)
            assert local_book["sizeBytes"] > 0
            assert local_book["media"]["pagesCount"] == 2
    finally:
        client.delete(f"/api/v1/books/{gid_online}/read-progress")
        shutil.rmtree(cbz_dir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()


def test_offline_collection_and_series_read_status_filtering(client: TestClient) -> None:
    gid_read = 610011
    gid_inprog = 610012
    gid_unread = 610013

    created_dirs: list[Path] = []
    for gid, title in (
        (gid_read, "Filter Read"),
        (gid_inprog, "Filter InProgress"),
        (gid_unread, "Filter Unread"),
    ):
        gdir = Path(Config.gallery_path) / "english" / f"filter-{gid}"
        created_dirs.append(gdir)
        write_off_test_cbz(gdir / f"{gid}.cbz", gid, title=title)
    GalleryScanner.clear_gallery_dirs()

    assert client.patch(f"/api/v1/books/{gid_read}/read-progress", json={"completed": True}).status_code == 204
    assert client.patch(f"/api/v1/books/{gid_inprog}/read-progress", json={"page": 1}).status_code == 204

    try:
        # offline collection applies real read progress counts and filters
        all_off = client.get("/api/v1/collections/offline/series").json()["content"]
        by_id = {item["id"]: item for item in all_off}
        assert by_id[str(gid_read)]["booksReadCount"] == 1
        assert by_id[str(gid_inprog)]["booksInProgressCount"] == 1
        assert by_id[str(gid_unread)]["booksUnreadCount"] == 1

        read_items = client.get("/api/v1/collections/offline/series", params={"read_status": "READ"}).json()["content"]
        read_ids = {item["id"] for item in read_items}
        assert read_ids == {str(gid_read)}

        inprog_items = client.get("/api/v1/collections/offline/series", params={"read_status": "IN_PROGRESS"}).json()[
            "content"
        ]
        inprog_ids = {item["id"] for item in inprog_items}
        assert inprog_ids == {str(gid_inprog)}

        unread_items = client.get("/api/v1/collections/offline/series", params={"read_status": "UNREAD"}).json()[
            "content"
        ]
        unread_ids = {item["id"] for item in unread_items}
        assert str(gid_unread) in unread_ids
        assert str(gid_read) not in unread_ids

        # top-level GET /api/v1/series with read_status=READ / IN_PROGRESS resolves tracked entries
        series_read = client.get("/api/v1/series", params={"read_status": "READ"}).json()["content"]
        assert str(gid_read) in {item["id"] for item in series_read}
        assert str(gid_inprog) not in {item["id"] for item in series_read}

        series_inprog = client.get("/api/v1/series", params={"read_status": "IN_PROGRESS"}).json()["content"]
        assert str(gid_inprog) in {item["id"] for item in series_inprog}
        assert str(gid_read) not in {item["id"] for item in series_inprog}
    finally:
        client.delete(f"/api/v1/books/{gid_read}/read-progress")
        client.delete(f"/api/v1/books/{gid_inprog}/read-progress")
        for gdir in created_dirs:
            shutil.rmtree(gdir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()
