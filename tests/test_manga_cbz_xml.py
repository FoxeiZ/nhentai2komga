# pyright: reportPrivateUsage=false
from __future__ import annotations

import json
import os
import shutil
import time
import zipfile
from pathlib import Path
from unittest.mock import patch

from src.config import Config
from src.downloader import DownloadPool
from src.enums import FileStatus
from src.manga import (
    CbzPage,
    GalleryCbzFile,
    GalleryScanner,
    _check_file_status,
    _GalleryScanner,
    check_file_status,
    clean_and_parse_title,
    make_gallery_path,
)
from src.routes.series import _parser
from src.utils.xml import ComicInfoXML, XMLIOWriter, XMLWriter

from .conftest import make_comic_info_xml, make_test_gallery, write_test_cbz


def test_xml01_round_trip_and_optional_folder() -> None:
    gallery = make_test_gallery(920001, title="XML01 Gallery", language="english")
    gallery["tags"].append(  # type: ignore[union-attr]
        {"id": 2, "type": "language", "name": "translated", "slug": "translated", "url": "", "count": 1}
    )
    gallery["tags"].append(  # type: ignore[union-attr]
        {"id": 3, "type": "tag", "name": "full color", "slug": "full-color", "url": "", "count": 1}
    )
    writer = XMLIOWriter()
    writer.from_gallery_info(gallery, folder="xml01-folder")  # type: ignore[arg-type]
    parsed = ComicInfoXML.from_string(writer.to_string()).to_dict()
    assert parsed["translated"] is True
    assert parsed["black_and_white"] is False
    assert parsed["folder"] == "xml01-folder"

    minimal = ComicInfoXML.from_string("<ComicInfo><Title>Min</Title></ComicInfo>").to_dict()
    assert minimal["folder"] is None
    assert minimal["translated"] is False
    assert minimal["black_and_white"] is True


async def test_xml02_page_count_uses_archived_count() -> None:
    gallery = make_test_gallery(
        920002,
        title="XML02 Count Test",
        pages=[
            {
                "number": i,
                "path": f"g/{i}.jpg",
                "width": 1,
                "height": 1,
                "thumbnail": "",
                "thumbnail_width": 1,
                "thumbnail_height": 1,
            }
            for i in range(1, 6)
        ],
    )
    assert gallery["num_pages"] == 5
    gallery_dir = await make_gallery_path(
        gallery_title={
            "main_title": "XML02 Count Test",
            "chapter_number": 1,
            "chapter_title": "",
            "english_title": None,
        },
        gallery_language="english",
    )
    img_dir = gallery_dir / "920002"
    img_dir.mkdir(parents=True, exist_ok=True)
    (img_dir / "1.jpg").write_bytes(b"img1")
    (img_dir / "2.png").write_bytes(b"img2")

    DownloadPool()._sync_save_cbz(gallery, gallery_dir, remove_images=False)  # type: ignore[arg-type]
    cbz_path = gallery_dir / "920002.cbz"
    with zipfile.ZipFile(cbz_path, "r") as zf:
        xml_str = zf.read("ComicInfo.xml").decode("utf-8")
    parsed = ComicInfoXML.from_string(xml_str).to_dict()
    assert parsed["page_count"] == 2


def test_xml03_canonical_mapping_and_zero() -> None:
    zero_writer = XMLWriter()
    zero_writer.create_root("ComicInfo")
    zero_writer.add_element("Number", 0)
    assert "<Number>0</Number>" in zero_writer.to_string()

    gallery = make_test_gallery(920003, title="XML03 Title", language="korean")
    gallery["tags"] = [
        {"id": 1, "type": "language", "name": "korean", "slug": "korean", "url": "", "count": 1},
        {"id": 2, "type": "artist", "name": "Alice", "slug": "alice", "url": "", "count": 1},
        {"id": 3, "type": "group", "name": "CircleA", "slug": "circlea", "url": "", "count": 1},
        {"id": 4, "type": "category", "name": "manga", "slug": "manga", "url": "", "count": 1},
        {"id": 5, "type": "character", "name": "Hero", "slug": "hero", "url": "", "count": 1},
        {"id": 6, "type": "tag", "name": "Full Color", "slug": "full-color", "url": "", "count": 1},
    ]
    writer = XMLIOWriter()
    writer.from_gallery_info(gallery, folder="xml03")  # type: ignore[arg-type]
    parsed_xml = ComicInfoXML.from_string(writer.to_string()).to_dict()
    assert parsed_xml["penciller"] == "Alice"
    assert parsed_xml["writer"] == "CircleA"
    assert parsed_xml["genre"] == ["manga"]
    assert parsed_xml["characters"] == ["Hero"]
    assert parsed_xml["black_and_white"] is False
    assert parsed_xml["language"] == "ko"

    parsed_route = _parser(gallery)  # type: ignore[arg-type]
    assert {"name": "Alice", "role": "penciller"} in parsed_route["authors"]
    assert {"name": "CircleA", "role": "writer"} in parsed_route["authors"]
    assert parsed_route["genres"] == ["manga"]
    assert parsed_route["lang_code"] == "ko"

    unknown_gallery = make_test_gallery(920004, title="Unknown Lang", language="klingon")
    unknown_writer = XMLIOWriter()
    unknown_writer.from_gallery_info(unknown_gallery, folder="unk")  # type: ignore[arg-type]
    assert ComicInfoXML.from_string(unknown_writer.to_string()).language == ""
    assert _parser(unknown_gallery)["lang_code"] == ""  # type: ignore[arg-type]


async def test_dl07_force_extract_ignores_caches() -> None:
    cbz_path = Path(Config.gallery_path) / "english" / "dl07 test" / "930001.cbz"
    write_test_cbz(cbz_path, make_comic_info_xml("Original Series", "dl07 test"), {"1.jpg": b"a"})

    first = GalleryCbzFile(cbz_path)
    info = await first.get_info()
    assert info["series"] == "Original Series"

    stat = cbz_path.stat()
    stale_payload = {
        "_archive_mtime_ns": stat.st_mtime_ns,
        "_archive_size": stat.st_size,
        "info": {**info, "series": "Stale Cached Series"},
    }
    first._info_file.write_text(json.dumps(stale_payload), encoding="utf-8")

    forced = GalleryCbzFile(cbz_path, force_extract=True)
    fresh_info = await forced.get_info()
    assert fresh_info["series"] == "Original Series"


async def test_cbz01_zip_handles_closed_on_error() -> None:
    cbz_path = Path(Config.gallery_path) / "english" / "cbz01 test" / "930002.cbz"
    write_test_cbz(cbz_path, None, {"notes.txt": b"no images"})

    opened: list[zipfile.ZipFile] = []
    real_zipfile = zipfile.ZipFile

    def tracking_zipfile(*args: object, **kwargs: object) -> zipfile.ZipFile:
        zf = real_zipfile(*args, **kwargs)  # type: ignore[arg-type]
        opened.append(zf)
        return zf

    cbz = GalleryCbzFile(cbz_path)
    with patch("src.manga.zipfile.ZipFile", side_effect=tracking_zipfile):
        try:
            await cbz._extract_thumbnail()
            raise AssertionError("expected FileNotFoundError for archive with no images")
        except FileNotFoundError:
            pass
        try:
            await cbz._extract_info()
            raise AssertionError("expected FileNotFoundError for archive with no ComicInfo.xml")
        except FileNotFoundError:
            pass

    assert len(opened) == 2
    assert all(zf.fp is None for zf in opened), "ZIP handle leaked on error path"


async def test_cbz02_matching_sorting_and_scan_isolation() -> None:
    cbz_path = Path(Config.gallery_path) / "english" / "cbz02 test" / "930003.cbz"
    write_test_cbz(
        cbz_path,
        None,
        {
            "1.JPG": b"page1",
            "2.png": b"page2",
            "10.jpg": b"page10",
            "badxjpg": b"bad",
            "notes.txt": b"txt",
            "credits.jpg": b"credits",
        },
    )
    cbz = GalleryCbzFile(cbz_path)
    pages = await cbz.get_pages()
    assert [p.page for p in pages] == [1, 2, 10]
    assert pages[0].mime == "image/jpeg"

    try:
        CbzPage("credits.jpg", b"x")
        raise AssertionError("expected ValueError for non-numeric page stem")
    except ValueError:
        pass

    thumb = await cbz.get_thumbnail()
    assert thumb.suffix == ".jpg"
    assert thumb.read_bytes() == b"page1"

    scan_root = Path(Config.gallery_path) / "cbz02_scan_root"
    good_dir = scan_root / "english" / "MixedDir"
    write_test_cbz(good_dir / "930101.cbz", make_comic_info_xml("Good", "MixedDir"), {"1.jpg": b"ok"})
    write_test_cbz(good_dir / "930102.cbz", None, {"1.jpg": b"noxml"})
    write_test_cbz(good_dir / "nonnumeric.cbz", None, {"1.jpg": b"badname"})

    scanner = _GalleryScanner(scan_root)
    await scanner.scan_gallery_dir("english", "MixedDir")
    scanned = await scanner.get_gallery_series("MixedDir")
    assert 930101 in {g.id for g in scanned}
    assert "nonnumeric.cbz" not in {g.path.name for g in scanned}


async def test_cbz03_scanner_reconciles_deleted_and_preserves_case() -> None:
    scan_root = Path(Config.gallery_path) / "cbz03_scan_root"
    keep_dir = scan_root / "english" / "MixedCaseSeries"
    del_dir = scan_root / "english" / "ToDeleteSeries"
    write_test_cbz(keep_dir / "930201.cbz", make_comic_info_xml("Keep", "MixedCaseSeries"), {"1.jpg": b"a"})
    write_test_cbz(del_dir / "930202.cbz", make_comic_info_xml("Delete", "ToDeleteSeries"), {"1.jpg": b"b"})

    scanner = _GalleryScanner(scan_root)
    await scanner.scan(scan_root)
    assert "MixedCaseSeries" in scanner._gallery_dirs["english"]
    assert "ToDeleteSeries" in scanner._gallery_dirs["english"]
    found = await scanner.contains("english", "mixedcaseseries")
    assert found is not None and found.path.name == "MixedCaseSeries"

    shutil.rmtree(del_dir)
    await scanner.scan(scan_root)
    assert "ToDeleteSeries" not in scanner._gallery_dirs["english"]
    assert 930202 not in scanner._chapter_files
    assert "MixedCaseSeries" in scanner._gallery_dirs["english"]


async def test_cbz04_file_status_excludes_self_and_matches_id() -> None:
    series_dir = Path(Config.gallery_path) / "english" / "same title"
    alt_dir = Path(Config.gallery_path) / "english" / "same title alt"
    write_test_cbz(series_dir / "930301.cbz", make_comic_info_xml("Same Title", "same title"), {"1.jpg": b"a"})
    write_test_cbz(alt_dir / "930401.cbz", make_comic_info_xml("Same Title Alt", "same title alt"), {"1.jpg": b"b"})

    GalleryScanner.clear_gallery_dirs()
    await GalleryScanner.scan(Path(Config.gallery_path))

    title_parsed = {
        "main_title": "Same Title",
        "chapter_number": 1,
        "chapter_title": "",
        "english_title": None,
    }
    missing_status = await check_file_status(930302, gallery_title=title_parsed, gallery_language="english")
    assert missing_status != FileStatus.AVAILABLE

    own_status = await check_file_status(930301, gallery_title=title_parsed, gallery_language="english")
    assert own_status == FileStatus.CONVERTED

    alt_id_status = await check_file_status(930401, gallery_title=title_parsed, gallery_language="english")
    assert alt_id_status == FileStatus.CONVERTED


async def test_cbz05_extract_sets_info_and_invalidates_stale_cache() -> None:
    cbz_path = Path(Config.gallery_path) / "english" / "cbz05 test" / "930501.cbz"
    write_test_cbz(cbz_path, make_comic_info_xml("First Version", "cbz05 test"), {"1.jpg": b"a"})

    cbz = GalleryCbzFile(cbz_path)
    await cbz._extract()
    assert cbz.info.get("series") == "First Version"

    write_test_cbz(
        cbz_path,
        make_comic_info_xml("Second Version Updated", "cbz05 test"),
        {"1.jpg": b"updated-bytes"},
    )
    os.utime(cbz_path, (time.time() + 5, time.time() + 5))

    refreshed = GalleryCbzFile(cbz_path)
    refreshed_info = await refreshed.get_info()
    assert refreshed_info["series"] == "Second Version Updated"


async def test_exact_grouping_rejects_fuzzy_false_positives() -> None:
    root = Path(Config.gallery_path)
    existing_dir = root / "english" / "andirachan to ichaicha suru hon 2satsume"
    hero_dir = root / "english" / "hero academy"
    summer_dir = root / "english" / "summer love story"
    try:
        write_test_cbz(
            existing_dir / "940001.cbz",
            make_comic_info_xml("Andira-chan to Ichaicha suru Hon 2satsume", existing_dir.name),
            {"1.jpg": b"a"},
        )
        write_test_cbz(
            hero_dir / "940002.cbz",
            make_comic_info_xml("Hero Academy", hero_dir.name),
            {"1.jpg": b"b"},
        )
        write_test_cbz(
            summer_dir / "940003.cbz",
            make_comic_info_xml("Summer Love Story", summer_dir.name),
            {"1.jpg": b"c"},
        )

        GalleryScanner.clear_gallery_dirs()
        await GalleryScanner.scan(root)

        cases = [
            (940011, "Vikala-chan to Ichaicha suru Hon 2satsume"),
            (940012, "Zero Academy"),
            (940013, "Winter Love Story"),
        ]
        for gid, title in cases:
            parsed = {
                "main_title": title,
                "chapter_number": 1,
                "chapter_title": title,
                "english_title": None,
            }
            target_path = await make_gallery_path(gallery_title=parsed, gallery_language="english")
            assert target_path.name not in {existing_dir.name, hero_dir.name, summer_dir.name}
            status = await check_file_status(gid, gallery_title=parsed, gallery_language="english")
            assert status == FileStatus.NOT_FOUND
    finally:
        for created_dir in (existing_dir, hero_dir, summer_dir):
            shutil.rmtree(created_dir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()


async def test_exact_grouping_collapses_whitespace_and_matches_legacy_dir() -> None:
    root = Path(Config.gallery_path)
    legacy_dir = root / "english" / "loli  futa vol"
    write_test_cbz(
        legacy_dir / "940101.cbz",
        make_comic_info_xml("Loli &amp; Futa Vol. 1", legacy_dir.name),
        {"1.jpg": b"a"},
    )

    GalleryScanner.clear_gallery_dirs()
    await GalleryScanner.scan(root)

    parsed_clean = {
        "main_title": "Loli Futa Vol.",
        "chapter_number": 2,
        "chapter_title": "Loli Futa Vol.",
        "english_title": None,
    }
    matched_legacy = await make_gallery_path(gallery_title=parsed_clean, gallery_language="english")
    assert matched_legacy.name == legacy_dir.name

    parsed_amp = {
        "main_title": "Alpha & Beta Story",
        "chapter_number": 1,
        "chapter_title": "Alpha & Beta Story",
        "english_title": None,
    }
    amp_path = await make_gallery_path(gallery_title=parsed_amp, gallery_language="english")
    assert amp_path.name == "alpha beta story"


async def test_exact_status_marks_duplicate_normalized_sibling_available() -> None:
    root = Path(Config.gallery_path)
    dir_a = root / "english" / "dup  series"
    dir_b = root / "english" / "dup series"
    write_test_cbz(dir_a / "940201.cbz", make_comic_info_xml("Dup Series", dir_a.name), {"1.jpg": b"a"})
    dir_b.mkdir(parents=True, exist_ok=True)

    GalleryScanner.clear_gallery_dirs()
    await GalleryScanner.scan(root)

    parsed = {
        "main_title": "Dup Series",
        "chapter_number": 1,
        "chapter_title": "Dup Series",
        "english_title": None,
    }
    status = await check_file_status(940202, gallery_path=dir_b, gallery_title=None, gallery_language=None)
    assert status == FileStatus.NOT_FOUND

    status_with_meta = await check_file_status(940202, gallery_title=parsed, gallery_language="english")
    # dir_a matches normalized key; when querying against dir_b directly, status must report AVAILABLE
    assert status_with_meta == FileStatus.NOT_FOUND

    sibling_status = await _check_file_status(940202, dir_b, parsed, "english")
    assert sibling_status == FileStatus.AVAILABLE


def test_file_status_enum_removes_fuzzy_member() -> None:
    assert not hasattr(FileStatus, "MAYBE_AVALIABLE")
    assert "fuzzy" not in {member.value for member in FileStatus}


def test_xml_seriesgroup_excludes_original_parody() -> None:
    gallery = make_test_gallery(940301, title="Original Parody Test", language="english")
    gallery["tags"] = [
        {"id": 1, "type": "language", "name": "english", "slug": "english", "url": "", "count": 1},
        {"id": 2, "type": "parody", "name": "original", "slug": "original", "url": "", "count": 1},
    ]
    writer = XMLIOWriter()
    writer.from_gallery_info(gallery, folder="orig-test")  # type: ignore[arg-type]
    parsed = ComicInfoXML.from_string(writer.to_string()).to_dict()
    assert parsed["series_group"] == []

    mixed = make_test_gallery(940302, title="Mixed Parody Test", language="english")
    mixed["tags"] = [
        {"id": 1, "type": "language", "name": "english", "slug": "english", "url": "", "count": 1},
        {"id": 2, "type": "parody", "name": "Original", "slug": "original", "url": "", "count": 1},
        {"id": 3, "type": "parody", "name": "touhou project", "slug": "touhou-project", "url": "", "count": 1},
    ]
    mixed_writer = XMLIOWriter()
    mixed_writer.from_gallery_info(mixed, folder="mixed-test")  # type: ignore[arg-type]
    mixed_parsed = ComicInfoXML.from_string(mixed_writer.to_string()).to_dict()
    assert mixed_parsed["series_group"] == ["touhou project"]


async def test_make_gallery_path_matches_exact_english_title_series() -> None:
    root = Path(Config.gallery_path)
    yue_dir = root / "english" / "komagitsune no yue"
    try:
        write_test_cbz(
            yue_dir / "464859.cbz",
            make_comic_info_xml("Yue the Guardian Fox", yue_dir.name, number=1),
            {"1.jpg": b"a"},
        )
        write_test_cbz(
            yue_dir / "532027.cbz",
            make_comic_info_xml("Yue the Guardian Fox", yue_dir.name, number=2),
            {"1.jpg": b"b"},
        )
        GalleryScanner.clear_gallery_dirs()
        await GalleryScanner.scan(root)

        parsed_ch3 = {
            "main_title": "Komagitsune no Yue San",
            "chapter_number": 3,
            "chapter_title": "Yue the Guardian Fox",
            "english_title": "Yue the Guardian Fox",
        }
        matched_path = await make_gallery_path(gallery_title=parsed_ch3, gallery_language="english")
        assert matched_path.name == yue_dir.name

        parsed_other = {
            "main_title": "Komagitsune no Yue San",
            "chapter_number": 3,
            "chapter_title": "Completely Different Series",
            "english_title": "Completely Different Series",
        }
        other_path = await make_gallery_path(gallery_title=parsed_other, gallery_language="english")
        assert other_path.name == "komagitsune no yue san"
    finally:
        shutil.rmtree(yue_dir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()


def test_clean_and_parse_title_strips_allowlisted_counters_only() -> None:
    parsed_2 = clean_and_parse_title(
        "(C99) [Dot Eito (Sawayaka Samehada)] Vikala-chan to Ichaicha suru Hon 2-satsume (Granblue Fantasy) [English]"
    )
    assert parsed_2["main_title"] == "Vikala-chan to Ichaicha suru Hon"
    assert parsed_2["chapter_number"] == 2

    parsed_4 = clean_and_parse_title(
        "(C101) [Dot Eito (Sawayaka Samehada)] Vikala-chan to Ichaicha Suru Hon 4 Satsume (Granblue Fantasy)"
    )
    assert parsed_4["main_title"] == "Vikala-chan to Ichaicha Suru Hon"
    assert parsed_4["chapter_number"] == 4

    parsed_dai = clean_and_parse_title(
        "Yowai 200 Chai Okitsune-chan to Oshidori Fuufu Seikatsu. Dai 4 Wa | "
        "200 Year Old Fox Girl and Her Happily Married Life. Part 4"
    )
    assert parsed_dai["main_title"] == "Yowai 200 Chai Okitsune-chan to Oshidori Fuufu Seikatsu."
    assert parsed_dai["chapter_number"] == 4

    parsed_shame = clean_and_parse_title("Isekai Kita node Sukebe Skill de Zenryoku Ouka Shiyou to Omou 10Shame")
    assert parsed_shame["main_title"] == "Isekai Kita node Sukebe Skill de Zenryoku Ouka Shiyou to Omou"
    assert parsed_shame["chapter_number"] == 10

    parsed_vol = clean_and_parse_title("Loli & Futa Vol. 11 [English]")
    assert parsed_vol["main_title"] == "Loli & Futa"
    assert parsed_vol["chapter_number"] == 11

    parsed_ch = clean_and_parse_title("Geinou Katsudou wa Yuri Ecchi no Ato de Ch. 2")
    assert parsed_ch["main_title"] == "Geinou Katsudou wa Yuri Ecchi no Ato de"
    assert parsed_ch["chapter_number"] == 2

    parsed_sono = clean_and_parse_title("Kawaii Otouto wa Onii-chan no Tame ni Imouto ni Narubeki! Sono 2")
    assert parsed_sono["main_title"] == "Kawaii Otouto wa Onii-chan no Tame ni Imouto ni Narubeki!"
    assert parsed_sono["chapter_number"] == 2

    # non-counter suffixes must remain intact inside main_title
    for title in (
        "Kokona-chan 11-sai",
        "Ero Enma to Shokushu 10000-biki",
        "Myrtle to Shikyuu Ecchi 12p",
        "Hacka Doll 3-gou",
    ):
        parsed_keep = clean_and_parse_title(title)
        assert parsed_keep["main_title"] == title
        assert parsed_keep["chapter_number"] == 1


async def test_make_gallery_path_matches_legacy_counter_folder() -> None:
    root = Path(Config.gallery_path)
    legacy_dir = root / "english" / "vikalachan to ichaicha suru hon 2satsume"
    try:
        write_test_cbz(
            legacy_dir / "389175.cbz",
            make_comic_info_xml("Vikala-chan to Ichaicha suru Hon 2-satsume", legacy_dir.name, number=1),
            {"1.jpg": b"a"},
        )
        GalleryScanner.clear_gallery_dirs()
        await GalleryScanner.scan(root)

        parsed_3 = clean_and_parse_title(
            "(C100) [Dot Eito (Sawayaka Samehada)] Vikala-chan to Ichaicha suru Hon 3-satsume (Granblue Fantasy)"
        )
        matched = await make_gallery_path(gallery_title=parsed_3, gallery_language="english")
        assert matched.name == legacy_dir.name
    finally:
        shutil.rmtree(legacy_dir, ignore_errors=True)
        GalleryScanner.clear_gallery_dirs()
