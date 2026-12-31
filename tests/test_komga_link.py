from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from src.client.nhentai import NhentaiClientWithCache
from src.config import Config
from src.manga import GalleryScanner
from src.routes.series import render_html_page
from src.utils.komga_link import KomgaLinkResolver

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


def _write_minimal_cbz(path: Path, gallery_id: int, title: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    xml = (
        f"<ComicInfo><Series>{title}</Series><Title>{title}</Title>"
        f"<Web>https://nhentai.net/g/{gallery_id}</Web></ComicInfo>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("ComicInfo.xml", xml)
        zf.writestr("001.jpg", b"fake")


def _restore_komga_config(old: dict[str, object]) -> None:
    for key, value in old.items():
        Config.set(key, value)


def _snapshot_komga_config() -> dict[str, object]:
    return {
        "KOMGA_INTERNAL_URL": Config.get("KOMGA_INTERNAL_URL"),
        "KOMGA_PUBLIC_URL": Config.get("KOMGA_PUBLIC_URL"),
        "KOMGA_API_KEY": Config.get("KOMGA_API_KEY"),
        "KOMGA_CACHE_TTL_SECONDS": Config.get("KOMGA_CACHE_TTL_SECONDS"),
    }


def test_config_normalizes_komga_urls_and_rejects_non_http() -> None:
    old = _snapshot_komga_config()
    try:
        Config.set("KOMGA_INTERNAL_URL", "http://127.0.0.1:25600/")
        Config.set("KOMGA_PUBLIC_URL", None)
        assert Config.komga_enabled is True
        assert Config.komga_internal_url == "http://127.0.0.1:25600"
        assert Config.komga_public_url == "http://127.0.0.1:25600"

        Config.set("KOMGA_PUBLIC_URL", "javascript:alert(1)")
        assert Config.komga_public_url is None
        assert Config.komga_enabled is False

        Config.set("KOMGA_PUBLIC_URL", "https://komga.example.com///")
        assert Config.komga_public_url == "https://komga.example.com"
        assert Config.komga_enabled is True
    finally:
        _restore_komga_config(old)


@pytest.mark.asyncio
async def test_resolver_matches_by_link_path_and_unique_title() -> None:
    old = _snapshot_komga_config()
    Config.set("KOMGA_INTERNAL_URL", "http://127.0.0.1:25600")
    Config.set("KOMGA_PUBLIC_URL", "https://komga.example.com")
    Config.set("KOMGA_API_KEY", "test-komga-key")
    seen_headers: list[str | None] = []
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        seen_headers.append(request.headers.get("X-API-Key"))
        body = json.loads(request.content.decode("utf-8"))
        q = body.get("fullTextSearch")
        title_cond = body.get("condition", {}).get("title", {}).get("value")
        if request.url.path == "/api/v1/books/list":
            if q == "699968":
                return httpx.Response(
                    200,
                    json={
                        "content": [
                            {
                                "seriesId": "SER_LINK",
                                "url": "/lib/other.cbz",
                                "metadata": {"links": [{"label": "nHentai", "url": "https://nhentai.net/g/699968/"}]},
                            }
                        ]
                    },
                )
            if q == "699969":
                return httpx.Response(
                    200,
                    json={
                        "content": [
                            {
                                "seriesId": "SER_PATH",
                                "url": "/lib/english/sample/699969.cbz",
                                "metadata": {"links": []},
                            }
                        ]
                    },
                )
            if title_cond == "Book Condition Title":
                return httpx.Response(
                    200,
                    json={
                        "content": [
                            {
                                "seriesId": "SER_COND",
                                "url": "/lib/english/sample/699972.cbz",
                                "metadata": {
                                    "links": [{"label": "nhentai.net", "url": "https://nhentai.net/g/699972"}]
                                },
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"content": []})
        if request.url.path == "/api/v1/series/list" and title_cond == "Unique Title":
            return httpx.Response(
                200,
                json={"content": [{"id": "SER_TITLE", "name": "Unique Title", "metadata": {"title": "Unique Title"}}]},
            )
        return httpx.Response(200, json={"content": []})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    resolver = KomgaLinkResolver(client=client)
    try:
        link_url = await resolver.resolve_series_url(699968)
        assert link_url == "https://komga.example.com/series/SER_LINK"
        assert resolver.get_cached_series_url(699968) == link_url
        # cached lookup must not hit Komga again
        assert await resolver.resolve_series_url(699968) == link_url
        assert calls == 1
        assert seen_headers[0] == "test-komga-key"

        path_url = await resolver.resolve_series_url(699969, file_path=Path("/galleries/699969.cbz"))
        assert path_url == "https://komga.example.com/series/SER_PATH"

        cond_url = await resolver.resolve_series_url(699972, title="Book Condition Title")
        assert cond_url == "https://komga.example.com/series/SER_COND"

        title_url = await resolver.resolve_series_url(699970, title="Unique Title")
        assert title_url == "https://komga.example.com/series/SER_TITLE"

        missing_url = await resolver.resolve_series_url(699971, title="Missing")
        assert missing_url is None
        resolver.invalidate(699968)
        assert resolver.get_cached_series_url(699968) is None
    finally:
        await client.aclose()
        await KomgaLinkResolver.close_all()
        _restore_komga_config(old)


def test_komga_endpoints_and_status_integration(client: TestClient) -> None:
    old = _snapshot_komga_config()
    gid = 987654
    cbz_path = Path(Config.gallery_path) / "english" / "komga test" / f"{gid}.cbz"
    _write_minimal_cbz(cbz_path, gid, "Komga Test")
    GalleryScanner.clear_gallery_dirs()
    try:
        assert client.get("/api/v1/series/not-a-number/komga-url").status_code == 400
        assert client.get("/api/v1/series/not-a-number/open-komga").status_code == 400

        Config.set("KOMGA_INTERNAL_URL", None)
        Config.set("KOMGA_PUBLIC_URL", None)
        disabled = client.get(f"/api/v1/series/{gid}/komga-url")
        assert disabled.status_code == 200
        assert disabled.json() == {"enabled": False, "url": None}
        assert client.get(f"/api/v1/series/{gid}/open-komga", follow_redirects=False).status_code == 404

        Config.set("KOMGA_INTERNAL_URL", "http://127.0.0.1:25600")
        Config.set("KOMGA_PUBLIC_URL", "https://komga.example.com")
        resolver = KomgaLinkResolver.get_instance()
        resolver.clear_cache()

        with patch.object(
            resolver,
            "resolve_series_url",
            new_callable=AsyncMock,
            return_value="https://komga.example.com/series/SER_987",
        ) as mock_resolve:
            resp = client.get(f"/api/v1/series/{gid}/komga-url")
            assert resp.status_code == 200
            assert resp.json() == {"enabled": True, "url": "https://komga.example.com/series/SER_987"}
            mock_resolve.assert_awaited_once()

            redir = client.get(f"/api/v1/series/{gid}/open-komga", follow_redirects=False)
            assert redir.status_code == 302
            assert redir.headers["location"] == "https://komga.example.com/series/SER_987"

            # missing local CBZ must never resolve or redirect to Komga
            mock_resolve.reset_mock()
            missing_resp = client.get("/api/v1/series/987655/komga-url")
            assert missing_resp.status_code == 200
            assert missing_resp.json() == {"enabled": True, "url": None}
            mock_resolve.assert_not_awaited()

            # POST /status reports komgaEnabled and uses cache only (no outbound call)
            with patch.object(
                resolver, "get_cached_series_url", return_value="https://komga.example.com/series/SER_987"
            ):
                status_resp = client.post(
                    "/api/v1/series/status",
                    json={"items": [{"id": gid, "title": "Komga Test", "language": "english"}]},
                )
            assert status_resp.status_code == 200
            data = status_resp.json()
            assert data["komgaEnabled"] is True
            assert data["statuses"][str(gid)]["fileStatus"] == "converted"
            assert data["statuses"][str(gid)]["komgaUrl"] == "https://komga.example.com/series/SER_987"
            mock_resolve.assert_not_awaited()

            # download-status attaches komgaUrl when completed
            fake_gallery = {
                "id": gid,
                "title": {"english": "Komga Test", "japanese": "", "pretty": "Komga Test"},
                "tags": [{"id": 1, "type": "language", "name": "english", "slug": "english", "url": "/", "count": 1}],
                "pages": [{"path": "1.jpg"}],
            }
            with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock, return_value=fake_gallery):
                dl_resp = client.get(f"/api/v1/series/{gid}/download-status")
            assert dl_resp.status_code == 200
            assert dl_resp.json()["status"] == "completed"
            assert dl_resp.json()["komgaUrl"] == "https://komga.example.com/series/SER_987"
    finally:
        if cbz_path.exists():
            cbz_path.unlink()
        GalleryScanner.clear_gallery_dirs()
        _restore_komga_config(old)


@pytest.mark.asyncio
async def test_resolver_close_all_closes_owned_client() -> None:
    await KomgaLinkResolver.close_all()
    resolver = KomgaLinkResolver.get_instance()
    http_client = resolver._get_client()
    assert http_client.is_closed is False
    await KomgaLinkResolver.close_all()
    assert http_client.is_closed is True


def test_series_html_renders_komga_button_guarded_by_completed_status() -> None:
    fake_gallery = {
        "id": 987656,
        "title": {"english": "Komga Html", "japanese": "", "pretty": "Komga Html"},
        "tags": [],
        "num_pages": 1,
        "upload_date": 123456789,
    }
    html = render_html_page(fake_gallery, "987656")  # type: ignore[arg-type]
    assert 'id="btn-komga"' in html
    assert "function normalizeHttpUrl(raw)" in html
    assert 'data.status === "completed" ? normalizeHttpUrl(data.komgaUrl) : null' in html
    assert "Open in Komga" in html


@pytest.mark.asyncio
async def test_resolver_does_not_reuse_komga_session_cookie_on_post() -> None:
    old = _snapshot_komga_config()
    Config.set("KOMGA_INTERNAL_URL", "http://127.0.0.1:25600")
    Config.set("KOMGA_PUBLIC_URL", "https://komga.example.com")
    Config.set("KOMGA_API_KEY", "test-komga-key")

    def handler(request: httpx.Request) -> httpx.Response:
        # simulate komga 1.20 returning empty 200 when a session cookie is sent on POST
        if request.headers.get("cookie"):
            return httpx.Response(200, content=b"")
        if request.url.path == "/api/v1/books/list":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "SESSION=abc123; Path=/; HttpOnly"},
                json={"content": []},
            )
        return httpx.Response(
            200,
            json={"content": [{"id": "SER_COOKIE", "name": "Test Title", "metadata": {"title": "Test Title"}}]},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    resolver = KomgaLinkResolver(client=client)
    try:
        url = await resolver.resolve_series_url(699980, title="Test Title")
        assert url == "https://komga.example.com/series/SER_COOKIE"
    finally:
        await client.aclose()
        await KomgaLinkResolver.close_all()
        _restore_komga_config(old)
