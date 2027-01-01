# pyright: reportPrivateUsage=false
from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from src.client.nhentai import NhentaiClientWithCache
from src.config import Config
from src.downloader import DownloadPool, DownloadProgressWithLock
from src.enums import DownloadStatus
from src.manga import GalleryScanner
from src.routes.series import render_html_page
from src.utils.auth import create_api_key, create_user, delete_user

from .conftest import make_comic_info_xml, make_test_gallery, write_off_test_cbz, write_test_cbz

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


def test_series_status_requires_auth_when_enabled(client: TestClient) -> None:
    old_enabled = Config.auth_enabled
    old_key = Config.api_key
    Config.set("AUTH_ENABLED", True)
    Config.set("API_KEY", None)
    try:
        resp = client.post("/api/v1/series/status", json={"items": []})
        assert resp.status_code == 401
    finally:
        Config.set("AUTH_ENABLED", old_enabled)
        Config.set("API_KEY", old_key)


async def test_series_status_batch_local_only_and_permissions(client: TestClient) -> None:
    old_enabled = Config.auth_enabled
    old_key = Config.api_key
    gid_cbz = 950101
    gid_active = 950102
    gid_missing = 950103
    gdir = Path(Config.gallery_path) / "english" / f"batch_status_{gid_cbz}"
    pool = DownloadPool()

    try:
        Config.set("AUTH_ENABLED", True)
        Config.set("API_KEY", None)
        write_off_test_cbz(gdir / f"{gid_cbz}.cbz", gid_cbz, title="Batch Status CBZ")
        GalleryScanner.clear_gallery_dirs()

        pool._progress[gid_active] = DownloadProgressWithLock(
            gallery_id=gid_active,
            gallery_title="Active Download",
            total_images=10,
            downloaded_images=4,
            failed_images=1,
            status=DownloadStatus.DOWNLOADING,
        )

        await create_user("us-viewer", "viewer-pw-1", roles=("READ",))
        await create_user("us-admin", "admin-pw-1", roles=("USER", "ADMIN"))
        viewer_key = await create_api_key("us-viewer", "viewer-us")
        admin_key = await create_api_key("us-admin", "admin-us")

        with patch.object(NhentaiClientWithCache, "get_gallery", new_callable=AsyncMock) as mock_get:
            resp = client.post(
                "/api/v1/series/status",
                json={
                    "items": [
                        {"id": gid_cbz, "title": "Batch Status CBZ", "language": "english"},
                        {"id": gid_active, "title": "Active Download", "language": "english"},
                        {"id": gid_missing, "title": "Missing Book", "language": "unsupported_lang"},
                    ]
                },
                headers={"X-API-Key": viewer_key["key"]},
            )
            mock_get.assert_not_awaited()

        assert resp.status_code == 200
        body = resp.json()
        assert body["permissions"] == ["READ"]

        cbz_entry = body["statuses"][str(gid_cbz)]
        assert cbz_entry["fileStatus"] == "converted"
        assert cbz_entry["downloadStatus"] is None
        assert cbz_entry["progress"] == 100.0

        active_entry = body["statuses"][str(gid_active)]
        assert active_entry["downloadStatus"] == "downloading"
        assert active_entry["downloaded"] == 4
        assert active_entry["failed"] == 1
        assert active_entry["total"] == 10

        missing_entry = body["statuses"][str(gid_missing)]
        assert missing_entry["fileStatus"] == "not_found"
        assert missing_entry["downloadStatus"] is None

        admin_resp = client.post(
            "/api/v1/series/status",
            json={"items": []},
            headers={"X-API-Key": admin_key["key"]},
        )
        assert admin_resp.status_code == 200
        assert set(admin_resp.json()["permissions"]) >= {"READ", "DOWNLOAD", "DELETE", "ADMIN"}
    finally:
        await pool._remove_progress_and_task(gid_active)
        pool.clear_history()
        await delete_user("us-viewer")
        await delete_user("us-admin")
        shutil.rmtree(gdir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()
        Config.set("AUTH_ENABLED", old_enabled)
        Config.set("API_KEY", old_key)


def test_series_status_validation(client: TestClient) -> None:
    too_many = [{"id": i, "title": f"Book {i}", "language": "english"} for i in range(1, 102)]
    assert client.post("/api/v1/series/status", json={"items": too_many}).status_code == 400
    assert (
        client.post(
            "/api/v1/series/status",
            json={"items": [{"id": 0, "title": "Bad", "language": "english"}]},
        ).status_code
        == 400
    )


def test_render_html_page_polls_only_while_active_and_visible() -> None:
    html = render_html_page(make_test_gallery(950200), "950200")  # type: ignore[arg-type]
    assert "setInterval(updateStatus, 2000);" not in html or "function startPolling()" in html
    assert "if (document.hidden || pollTimer !== null) return;" in html
    assert "if (isActiveStatus(data.status) && !document.hidden)" in html
    assert 'document.addEventListener("visibilitychange"' in html
    assert 'window.addEventListener("pagehide", stopPolling)' in html
    assert "stopPolling();" in html


def test_render_html_page_mobile_layout_prevents_cover_stretch_and_overflow() -> None:
    html = render_html_page(make_test_gallery(950201), "950201")  # type: ignore[arg-type]
    assert "align-items: flex-start;" in html
    assert "flex-shrink: 0;" in html
    assert "object-fit: cover;" in html
    assert "min-width: 0;" in html
    assert "overflow-wrap: anywhere;" in html
    assert "@media (max-width: 520px)" in html
    assert "flex-direction: column;" in html
    assert "max-width: 240px;" in html


async def test_series_status_reports_series_match_across_languages(client: TestClient) -> None:
    root = Path(Config.gallery_path)
    en_dir = root / "english" / "dosukebe elf test"
    unnum_dir = root / "english" / "single work test"
    try:
        # local chapters 1 and 3 in english
        write_test_cbz(
            en_dir / "950301.cbz",
            make_comic_info_xml("Dosukebe Elf Test", en_dir.name, number=1),
            {"1.jpg": b"a"},
        )
        write_test_cbz(
            en_dir / "950303.cbz",
            make_comic_info_xml("Dosukebe Elf Test", en_dir.name, number=3),
            {"1.jpg": b"b"},
        )
        # local unnumbered work (truly missing <Number> tag counts as 1)
        write_test_cbz(
            unnum_dir / "950310.cbz",
            (
                "<ComicInfo><Title>Single Work Test</Title>"
                f"<Series>Single Work Test</Series><Folder>{unnum_dir.name}</Folder></ComicInfo>"
            ),
            {"1.jpg": b"c"},
        )
        GalleryScanner.clear_gallery_dirs()

        resp = client.post(
            "/api/v1/series/status",
            json={
                "items": [
                    {"id": 950301, "title": "Dosukebe Elf Test 1", "language": "english"},
                    {"id": 950304, "title": "Dosukebe Elf Test 4", "language": "english"},
                    {"id": 950302, "title": "Dosukebe Elf Test 2", "language": "english"},
                    {"id": 950305, "title": "Dosukebe Elf Test 3", "language": "english"},
                    {"id": 950306, "title": "Dosukebe Elf Test 4", "language": "japanese"},
                    {"id": 950307, "title": "Dosukebe Elf Test 1", "language": "japanese"},
                    {"id": 950311, "title": "Single Work Test", "language": "english"},
                    {"id": 950320, "title": "Dosukebe Elf Alt Story 4", "language": "english"},
                ]
            },
        )
        assert resp.status_code == 200
        statuses = resp.json()["statuses"]

        assert statuses["950301"]["fileStatus"] == "converted"
        assert statuses["950301"]["seriesMatch"] is None

        assert statuses["950304"]["fileStatus"] == "not_found"
        assert statuses["950304"]["seriesMatch"] == {
            "kind": "new_chapter",
            "sameLanguage": True,
            "localLanguages": ["english"],
            "chapterNumber": 4,
            "localChapterCount": 2,
        }

        # missing earlier chapter (2 between 1 and 3)
        assert statuses["950302"]["seriesMatch"]["kind"] == "new_chapter"
        assert statuses["950302"]["seriesMatch"]["chapterNumber"] == 2

        # same chapter number in same language (re-upload / alt id)
        assert statuses["950305"]["seriesMatch"] == {
            "kind": "in_series",
            "sameLanguage": True,
            "localLanguages": ["english"],
            "chapterNumber": 3,
            "localChapterCount": 2,
        }

        # other language new chapter
        assert statuses["950306"]["fileStatus"] == "in_diff_lang"
        assert statuses["950306"]["seriesMatch"] == {
            "kind": "new_chapter",
            "sameLanguage": False,
            "localLanguages": ["english"],
            "chapterNumber": 4,
            "localChapterCount": 2,
        }

        # other language duplicate chapter
        assert statuses["950307"]["fileStatus"] == "in_diff_lang"
        assert statuses["950307"]["seriesMatch"]["kind"] == "in_series"
        assert statuses["950307"]["seriesMatch"]["sameLanguage"] is False

        # missing <Number> in local CBZ counts as 1 -> in_series, not new_chapter
        assert statuses["950311"]["seriesMatch"]["kind"] == "in_series"

        # unrelated title must not fuzzy match
        assert statuses["950320"]["seriesMatch"] is None
    finally:
        shutil.rmtree(en_dir, ignore_errors=True)
        shutil.rmtree(unnum_dir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()


async def test_series_status_matches_spelled_numeral_via_english_title(client: TestClient) -> None:
    root = Path(Config.gallery_path)
    yue_dir = root / "english" / "komagitsune no yue"
    try:
        write_test_cbz(
            yue_dir / "950401.cbz",
            make_comic_info_xml("Yue the Guardian Fox", yue_dir.name, number=1),
            {"1.jpg": b"a"},
        )
        write_test_cbz(
            yue_dir / "950402.cbz",
            make_comic_info_xml("Yue the Guardian Fox", yue_dir.name, number=2),
            {"1.jpg": b"b"},
        )
        GalleryScanner.clear_gallery_dirs()

        resp = client.post(
            "/api/v1/series/status",
            json={
                "items": [
                    {
                        "id": 950403,
                        "title": (
                            "[Katamimi Headphone (Ariyoshi Gen)] Komagitsune no Yue San | "
                            "Yue the Guardian Fox 3 [English] [Digital] [COHQ]"
                        ),
                        "language": "english",
                    },
                    {
                        "id": 950404,
                        "title": (
                            "[Katamimi Headphone (Ariyoshi Gen)] Komagitsune no Yue San | "
                            "Yue the Guardian Fox 3 [Japanese]"
                        ),
                        "language": "japanese",
                    },
                    {
                        "id": 950405,
                        "title": (
                            "[Katamimi Headphone (Ariyoshi Gen)] Komagitsune no Yue San | "
                            "Different English Subtitle 3 [English]"
                        ),
                        "language": "english",
                    },
                ]
            },
        )
        assert resp.status_code == 200
        statuses = resp.json()["statuses"]

        assert statuses["950403"]["seriesMatch"] == {
            "kind": "new_chapter",
            "sameLanguage": True,
            "localLanguages": ["english"],
            "chapterNumber": 3,
            "localChapterCount": 2,
        }
        assert statuses["950404"]["fileStatus"] == "in_diff_lang"
        assert statuses["950404"]["seriesMatch"] == {
            "kind": "new_chapter",
            "sameLanguage": False,
            "localLanguages": ["english"],
            "chapterNumber": 3,
            "localChapterCount": 2,
        }
        assert statuses["950405"]["seriesMatch"] is None
    finally:
        shutil.rmtree(yue_dir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()


async def test_series_status_matches_satsume_and_legacy_counter_dir(client: TestClient) -> None:
    root = Path(Config.gallery_path)
    vikala_dir = root / "english" / "vikalachan to ichaicha suru hon 2satsume"
    try:
        write_test_cbz(
            vikala_dir / "389175.cbz",
            make_comic_info_xml("Vikala-chan to Ichaicha suru Hon 2-satsume", vikala_dir.name, number=1),
            {"1.jpg": b"a"},
        )
        GalleryScanner.clear_gallery_dirs()

        resp = client.post(
            "/api/v1/series/status",
            json={
                "items": [
                    {
                        "id": 950501,
                        "title": (
                            "(C100) [Dot Eito (Sawayaka Samehada)] "
                            "Vikala-chan to Ichaicha suru Hon 3-satsume (Granblue Fantasy)"
                        ),
                        "language": "japanese",
                    },
                    {
                        "id": 950502,
                        "title": (
                            "(C101) [Dot Eito (Sawayaka Samehada)] "
                            "Vikala-chan to Ichaicha Suru Hon 4 Satsume (Granblue Fantasy)"
                        ),
                        "language": "english",
                    },
                    {
                        "id": 950503,
                        "title": (
                            "(C99) [Dot Eito (Sawayaka Samehada)] "
                            "Andira-chan to Ichaicha suru Hon 2-satsume (Granblue Fantasy)"
                        ),
                        "language": "english",
                    },
                ]
            },
        )
        assert resp.status_code == 200
        statuses = resp.json()["statuses"]

        assert statuses["950501"]["fileStatus"] == "in_diff_lang"
        assert statuses["950501"]["seriesMatch"] == {
            "kind": "new_chapter",
            "sameLanguage": False,
            "localLanguages": ["english"],
            "chapterNumber": 3,
            "localChapterCount": 1,
        }
        assert statuses["950502"]["seriesMatch"] == {
            "kind": "new_chapter",
            "sameLanguage": True,
            "localLanguages": ["english"],
            "chapterNumber": 4,
            "localChapterCount": 1,
        }
        assert statuses["950503"]["seriesMatch"] is None
    finally:
        shutil.rmtree(vikala_dir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()
