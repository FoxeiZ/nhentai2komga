# pyright: reportPrivateUsage=false
from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from src.client.nhentai import NhentaiClientWithCache
from src.config import Config
from src.downloader import DownloadPool, DownloadProgressWithLock
from src.enums import DownloadStatus
from src.manga import GalleryCbzFile, GalleryScanner, _GalleryScanner, rewrite_cbz_comic_info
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
            "matchedGalleryIds": {},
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
            "matchedGalleryIds": {"english": 950303},
        }

        # other language new chapter
        assert statuses["950306"]["fileStatus"] == "in_diff_lang"
        assert statuses["950306"]["seriesMatch"] == {
            "kind": "new_chapter",
            "sameLanguage": False,
            "localLanguages": ["english"],
            "chapterNumber": 4,
            "localChapterCount": 2,
            "matchedGalleryIds": {},
        }

        # other language duplicate chapter
        assert statuses["950307"]["fileStatus"] == "in_diff_lang"
        assert statuses["950307"]["seriesMatch"]["kind"] == "in_series"
        assert statuses["950307"]["seriesMatch"]["sameLanguage"] is False
        assert statuses["950307"]["seriesMatch"]["matchedGalleryIds"] == {}
        assert statuses["950307"]["otherLanguageIds"] == {"english": 950301}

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
            "matchedGalleryIds": {},
        }
        assert statuses["950404"]["fileStatus"] == "in_diff_lang"
        assert statuses["950404"]["seriesMatch"] == {
            "kind": "new_chapter",
            "sameLanguage": False,
            "localLanguages": ["english"],
            "chapterNumber": 3,
            "localChapterCount": 2,
            "matchedGalleryIds": {},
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
            "matchedGalleryIds": {},
        }
        assert statuses["950502"]["seriesMatch"] == {
            "kind": "new_chapter",
            "sameLanguage": True,
            "localLanguages": ["english"],
            "chapterNumber": 4,
            "localChapterCount": 1,
            "matchedGalleryIds": {},
        }
        assert statuses["950503"]["seriesMatch"] is None
    finally:
        shutil.rmtree(vikala_dir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()


async def test_series_status_zero_disk_io_after_scan(client: TestClient) -> None:
    root = Path(Config.gallery_path)
    series_dir = root / "english" / "index test series"
    partial_only_dir = root / "english" / "only partial series"
    try:
        write_test_cbz(
            series_dir / "960101.cbz",
            make_comic_info_xml("Indexed English Title", series_dir.name, number=1),
            {"1.jpg": b"a"},
        )
        raw_in_series = series_dir / "960102"
        raw_in_series.mkdir(parents=True, exist_ok=True)
        (raw_in_series / "1.jpg").write_bytes(b"p")

        raw_only = partial_only_dir / "960103"
        raw_only.mkdir(parents=True, exist_ok=True)
        (raw_only / "1.jpg").write_bytes(b"p")

        GalleryScanner.clear_gallery_dirs()
        await GalleryScanner.scan(root)

        def _forbid_io(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("unexpected disk io during status batch")

        with (
            patch.object(GalleryCbzFile, "get_info", side_effect=_forbid_io),
            patch.object(Path, "exists", side_effect=_forbid_io),
            patch.object(os, "scandir", side_effect=_forbid_io),
        ):
            resp = client.post(
                "/api/v1/series/status",
                json={
                    "items": [
                        {"id": 960101, "title": "Index Test Series 1", "language": "english"},
                        {"id": 960102, "title": "Index Test Series 2", "language": "english"},
                        {"id": 960103, "title": "Only Partial Series", "language": "english"},
                        {"id": 960104, "title": "Index Test Series 2", "language": "english"},
                        {
                            "id": 960105,
                            "title": "Different JP Title | Indexed English Title 2",
                            "language": "japanese",
                        },
                        {"id": 960106, "title": "Completely Absent Work", "language": "english"},
                    ]
                },
            )

        assert resp.status_code == 200
        statuses = resp.json()["statuses"]
        assert statuses["960101"]["fileStatus"] == "converted"
        assert statuses["960101"]["seriesMatch"] is None
        assert statuses["960101"]["otherLanguageIds"] == {}
        assert statuses["960102"]["fileStatus"] == "missing"
        assert statuses["960102"]["seriesMatch"] is None
        assert statuses["960102"]["otherLanguageIds"] == {}
        assert statuses["960103"]["fileStatus"] == "missing"
        assert statuses["960103"]["seriesMatch"] is None
        assert statuses["960103"]["otherLanguageIds"] == {}
        assert statuses["960104"]["fileStatus"] == "not_found"
        assert statuses["960104"]["seriesMatch"] == {
            "kind": "new_chapter",
            "sameLanguage": True,
            "localLanguages": ["english"],
            "chapterNumber": 2,
            "localChapterCount": 1,
            "matchedGalleryIds": {},
        }
        assert statuses["960105"]["fileStatus"] == "in_diff_lang"
        assert statuses["960105"]["seriesMatch"] == {
            "kind": "new_chapter",
            "sameLanguage": False,
            "localLanguages": ["english"],
            "chapterNumber": 2,
            "localChapterCount": 1,
            "matchedGalleryIds": {},
        }
        assert statuses["960106"]["fileStatus"] == "not_found"
        assert statuses["960106"]["seriesMatch"] is None
    finally:
        shutil.rmtree(series_dir, ignore_errors=True)
        shutil.rmtree(partial_only_dir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()


async def test_refresh_cbz_dir_reindexes_updated_series_and_number(client: TestClient) -> None:
    root = Path(Config.gallery_path)
    series_dir = root / "english" / "old series name"
    try:
        cbz_path = series_dir / "960201.cbz"
        write_test_cbz(
            cbz_path,
            make_comic_info_xml("Old Series Title", series_dir.name, number=1),
            {"1.jpg": b"a"},
        )
        GalleryScanner.clear_gallery_dirs()
        await GalleryScanner.scan(root)

        cbz_file = await GalleryScanner.get_chapter_file(960201)
        assert cbz_file is not None

        updated_gallery = make_test_gallery(
            960201,
            title="Old Series Name 2 | New Reindexed Title 2",
            language="english",
        )
        rewrite_cbz_comic_info(cbz_path, updated_gallery, cbz_file._info_file)  # type: ignore[arg-type]
        cbz_file.invalidate_info_cache()
        await GalleryScanner.refresh_cbz_dir(cbz_path)

        resp = client.post(
            "/api/v1/series/status",
            json={
                "items": [
                    {"id": 960202, "title": "Unrelated JP | Old Series Title 2", "language": "english"},
                    {"id": 960203, "title": "Unrelated JP | New Reindexed Title 2", "language": "english"},
                    {"id": 960204, "title": "Unrelated JP | New Reindexed Title 3", "language": "english"},
                ]
            },
        )
        assert resp.status_code == 200
        statuses = resp.json()["statuses"]
        assert statuses["960202"]["seriesMatch"] is None
        assert statuses["960203"]["seriesMatch"] == {
            "kind": "in_series",
            "sameLanguage": True,
            "localLanguages": ["english"],
            "chapterNumber": 2,
            "localChapterCount": 1,
            "matchedGalleryIds": {"english": 960201},
        }
        assert statuses["960204"]["seriesMatch"] == {
            "kind": "new_chapter",
            "sameLanguage": True,
            "localLanguages": ["english"],
            "chapterNumber": 3,
            "localChapterCount": 1,
            "matchedGalleryIds": {},
        }
    finally:
        shutil.rmtree(series_dir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()


async def test_gallery_scanner_concurrent_ensure_scanned_runs_once() -> None:
    root = Path(Config.gallery_path)
    series_dir = root / "english" / "lock test series"
    scan_calls = 0
    original_scan = _GalleryScanner._scan_unlocked

    async def _counting_scan(self: _GalleryScanner, path: Path) -> None:
        nonlocal scan_calls
        scan_calls += 1
        await asyncio.sleep(0.05)
        await original_scan(self, path)

    try:
        write_test_cbz(
            series_dir / "960301.cbz",
            make_comic_info_xml("Lock Test Series", series_dir.name, number=1),
            {"1.jpg": b"a"},
        )
        GalleryScanner.clear_gallery_dirs()

        with patch.object(_GalleryScanner, "_scan_unlocked", autospec=True, side_effect=_counting_scan):
            await asyncio.gather(*(GalleryScanner._ensure_scanned() for _ in range(5)))

        assert scan_calls == 1
    finally:
        shutil.rmtree(series_dir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()


async def test_series_status_mixed_language_chapters_do_not_false_flag_new_chapter(client: TestClient) -> None:
    root = Path(Config.gallery_path)
    en_dir = root / "english" / "mixed lang vikala test"
    ja_dir = root / "japanese" / "mixed lang vikala test"
    ko_dir = root / "korean" / "mixed lang vikala test"
    try:
        write_test_cbz(
            en_dir / "960401.cbz",
            make_comic_info_xml("Mixed Lang Vikala Test", en_dir.name, number=1),
            {"1.jpg": b"a"},
        )
        write_test_cbz(
            en_dir / "960407.cbz",
            make_comic_info_xml("Mixed Lang Vikala Test", en_dir.name, number=7),
            {"1.jpg": b"e"},
        )
        write_test_cbz(
            en_dir / "960408.cbz",
            make_comic_info_xml("Mixed Lang Vikala Test", en_dir.name, number=8),
            {"1.jpg": b"b"},
        )
        write_test_cbz(
            ja_dir / "960417.cbz",
            make_comic_info_xml("Mixed Lang Vikala Test", ja_dir.name, number=7),
            {"1.jpg": b"f"},
        )
        write_test_cbz(
            ja_dir / "960411.cbz",
            make_comic_info_xml("Mixed Lang Vikala Test", ja_dir.name, number=11),
            {"1.jpg": b"c"},
        )
        write_test_cbz(
            ja_dir / "960412.cbz",
            make_comic_info_xml("Mixed Lang Vikala Test", ja_dir.name, number=12),
            {"1.jpg": b"d"},
        )
        ko_partial = ko_dir / "960807"
        ko_partial.mkdir(parents=True, exist_ok=True)
        (ko_partial / "1.jpg").write_bytes(b"p")
        GalleryScanner.clear_gallery_dirs()

        resp = client.post(
            "/api/v1/series/status",
            json={
                "items": [
                    {"id": 960401, "title": "Mixed Lang Vikala Test 1", "language": "english"},
                    {"id": 960407, "title": "Mixed Lang Vikala Test 7", "language": "english"},
                    {"id": 960417, "title": "Mixed Lang Vikala Test 7-satsume", "language": "japanese"},
                    {"id": 960807, "title": "Mixed Lang Vikala Test 7", "language": "korean"},
                    {"id": 960508, "title": "Mixed Lang Vikala Test 8-satsume", "language": "japanese"},
                    {"id": 960512, "title": "Mixed Lang Vikala Test 12-satsume", "language": "japanese"},
                    {"id": 960513, "title": "Mixed Lang Vikala Test 13-satsume", "language": "japanese"},
                    {"id": 960607, "title": "Mixed Lang Vikala Test 7", "language": "chinese"},
                    {"id": 960612, "title": "Mixed Lang Vikala Test 12", "language": "chinese"},
                    {"id": 960613, "title": "Mixed Lang Vikala Test 13", "language": "chinese"},
                    {"id": 960707, "title": "Mixed Lang Vikala Test 7", "language": "english"},
                    {"id": 960711, "title": "Mixed Lang Vikala Test 11", "language": "english"},
                ]
            },
        )
        assert resp.status_code == 200
        statuses = resp.json()["statuses"]

        # converted chapter with no sibling language returns empty otherLanguageIds
        assert statuses["960401"]["fileStatus"] == "converted"
        assert statuses["960401"]["seriesMatch"] is None
        assert statuses["960401"]["otherLanguageIds"] == {}

        # converted chapters expose sibling languages while keeping seriesMatch null
        assert statuses["960407"]["fileStatus"] == "converted"
        assert statuses["960407"]["seriesMatch"] is None
        assert statuses["960407"]["otherLanguageIds"] == {"japanese": 960417}

        assert statuses["960417"]["fileStatus"] == "converted"
        assert statuses["960417"]["seriesMatch"] is None
        assert statuses["960417"]["otherLanguageIds"] == {"english": 960407}

        # partial download exposes sibling languages while keeping seriesMatch null
        assert statuses["960807"]["fileStatus"] == "missing"
        assert statuses["960807"]["seriesMatch"] is None
        assert statuses["960807"]["otherLanguageIds"] == {"english": 960407, "japanese": 960417}

        # chapter 8 already exists in english, must not report new_chapter for japanese
        assert statuses["960508"]["fileStatus"] == "in_diff_lang"
        assert statuses["960508"]["seriesMatch"] == {
            "kind": "in_series",
            "sameLanguage": False,
            "localLanguages": ["english"],
            "chapterNumber": 8,
            "localChapterCount": 3,
            "matchedGalleryIds": {},
        }
        assert statuses["960508"]["otherLanguageIds"] == {"english": 960408}

        # chapter 12 duplicate upload in japanese stays in_series same language
        assert statuses["960512"]["fileStatus"] == "not_found"
        assert statuses["960512"]["seriesMatch"] == {
            "kind": "in_series",
            "sameLanguage": True,
            "localLanguages": ["japanese"],
            "chapterNumber": 12,
            "localChapterCount": 3,
            "matchedGalleryIds": {"japanese": 960412},
        }
        assert statuses["960512"]["otherLanguageIds"] == {}

        # chapter 13 missing in every language stays new_chapter same language
        assert statuses["960513"]["fileStatus"] == "not_found"
        assert statuses["960513"]["seriesMatch"] == {
            "kind": "new_chapter",
            "sameLanguage": True,
            "localLanguages": ["japanese"],
            "chapterNumber": 13,
            "localChapterCount": 3,
            "matchedGalleryIds": {},
        }
        assert statuses["960513"]["otherLanguageIds"] == {}

        # chinese chapter 7 exists in both english and japanese with distinct gallery ids
        assert statuses["960607"]["fileStatus"] == "in_diff_lang"
        assert statuses["960607"]["seriesMatch"] == {
            "kind": "in_series",
            "sameLanguage": False,
            "localLanguages": ["english", "japanese"],
            "chapterNumber": 7,
            "localChapterCount": 6,
            "matchedGalleryIds": {},
        }
        assert statuses["960607"]["otherLanguageIds"] == {"english": 960407, "japanese": 960417}

        # chinese chapter 12 matches only japanese which holds chapter 12
        assert statuses["960612"]["fileStatus"] == "in_diff_lang"
        assert statuses["960612"]["seriesMatch"] == {
            "kind": "in_series",
            "sameLanguage": False,
            "localLanguages": ["japanese"],
            "chapterNumber": 12,
            "localChapterCount": 3,
            "matchedGalleryIds": {},
        }
        assert statuses["960612"]["otherLanguageIds"] == {"japanese": 960412}

        # chinese chapter 13 missing in every language reports all local languages
        assert statuses["960613"]["fileStatus"] == "in_diff_lang"
        assert statuses["960613"]["seriesMatch"] == {
            "kind": "new_chapter",
            "sameLanguage": False,
            "localLanguages": ["english", "japanese"],
            "chapterNumber": 13,
            "localChapterCount": 6,
            "matchedGalleryIds": {},
        }
        assert statuses["960613"]["otherLanguageIds"] == {}

        # same language duplicate keeps local id in seriesMatch and sibling id in otherLanguageIds
        assert statuses["960707"]["fileStatus"] == "not_found"
        assert statuses["960707"]["seriesMatch"] == {
            "kind": "in_series",
            "sameLanguage": True,
            "localLanguages": ["english"],
            "chapterNumber": 7,
            "localChapterCount": 3,
            "matchedGalleryIds": {"english": 960407},
        }
        assert statuses["960707"]["otherLanguageIds"] == {"japanese": 960417}

        # english chapter 11 already exists in japanese
        assert statuses["960711"]["fileStatus"] == "in_diff_lang"
        assert statuses["960711"]["seriesMatch"] == {
            "kind": "in_series",
            "sameLanguage": False,
            "localLanguages": ["japanese"],
            "chapterNumber": 11,
            "localChapterCount": 3,
            "matchedGalleryIds": {},
        }
        assert statuses["960711"]["otherLanguageIds"] == {"japanese": 960411}
    finally:
        shutil.rmtree(en_dir, ignore_errors=True)
        shutil.rmtree(ja_dir, ignore_errors=True)
        shutil.rmtree(ko_dir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()
