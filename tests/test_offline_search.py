# pyright: reportPrivateUsage=false
from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from src.client.nhentai import NhentaiClient, NhentaiClientWithCache, UpstreamUnavailableError
from src.config import Config
from src.manga import GalleryScanner

from .conftest import make_test_gallery, write_off_test_cbz

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

    from src.utils.cache import MetadataCacheManager


async def test_series_falls_back_to_local_and_sqlite_on_upstream_error(
    client: TestClient,
    cache_manager: MetadataCacheManager,
) -> None:
    gid_cbz = 600001
    gid_sqlite = 600002
    gdir = Path(Config.gallery_path) / "english" / "search_cbz_600001"
    cbz_detail = write_off_test_cbz(gdir / f"{gid_cbz}.cbz", gid_cbz, title="Offline Local Match", tag_name="alpha")
    await cache_manager.save_series(cbz_detail)  # type: ignore[arg-type]

    sqlite_detail = make_test_gallery(gid_sqlite, title="Cached Sqlite Match", language="english")
    await cache_manager.save_series(sqlite_detail)  # type: ignore[arg-type]

    GalleryScanner.clear_gallery_dirs()
    try:
        # upstream homepage outage falls back to both CBZ and SQLite (deduped)
        with patch.object(
            NhentaiClientWithCache,
            "get_homepage_paginated",
            new_callable=AsyncMock,
            side_effect=UpstreamUnavailableError("network down"),
        ):
            resp = client.get("/api/v1/series", params={"page": 0})
            assert resp.status_code == 200
            ids = [item["id"] for item in resp.json()["content"]]
            assert str(gid_cbz) in ids
            assert str(gid_sqlite) in ids
            assert ids.count(str(gid_cbz)) == 1

        # upstream search outage applies local filters
        with patch.object(
            NhentaiClientWithCache,
            "search_paginated",
            new_callable=AsyncMock,
            side_effect=UpstreamUnavailableError("search down"),
        ):
            filtered = client.get("/api/v1/series", params={"search": "Sqlite Match"})
            assert filtered.status_code == 200
            assert [item["id"] for item in filtered.json()["content"]] == [str(gid_sqlite)]

        # collection_id=offline stays strictly local CBZ (excludes sqlite-only series)
        off_resp = client.get("/api/v1/collections/offline/series", params={"page": 0, "size": 50})
        assert off_resp.status_code == 200
        off_ids = {item["id"] for item in off_resp.json()["content"]}
        assert str(gid_cbz) in off_ids
        assert str(gid_sqlite) not in off_ids

        # legitimate empty upstream search must NOT fall back to local series
        empty_page = {"result": [], "num_pages": 0, "per_page": 25, "total": 0}
        with patch.object(
            NhentaiClientWithCache,
            "search_paginated",
            new_callable=AsyncMock,
            return_value=empty_page,
        ):
            empty_resp = client.get("/api/v1/series", params={"search": "no-match-anywhere"})
            assert empty_resp.status_code == 200
            assert empty_resp.json()["content"] == []
            assert empty_resp.json()["empty"] is True
    finally:
        shutil.rmtree(gdir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()


async def test_client_raise_on_error_distinguishes_failure() -> None:
    base_client = NhentaiClient()
    with patch.object(base_client._client, "get", new_callable=AsyncMock, side_effect=RuntimeError("boom")):
        # default preserves empty-dict contract
        assert (await base_client.search_paginated("q"))["result"] == []
        assert (await base_client.get_homepage_paginated())["result"] == []

        try:
            await base_client.search_paginated("q", raise_on_error=True)
            raise AssertionError("expected UpstreamUnavailableError")
        except UpstreamUnavailableError:
            pass

        try:
            await base_client.get_homepage_paginated(raise_on_error=True)
            raise AssertionError("expected UpstreamUnavailableError")
        except UpstreamUnavailableError:
            pass
