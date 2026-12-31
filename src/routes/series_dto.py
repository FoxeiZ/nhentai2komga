from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, TypedDict

from fastapi import HTTPException

from .._types.komga import (
    AuthorDto,
    BookDto,
    BookMetadataAggregationDto,
    BookMetadataDto,
    MediaDto,
    SeriesDto,
    SeriesMetadata,
)
from ..client.nhentai import NhentaiClientWithCache
from ..manga import (
    SUPPORTED_LANGUAGES,
    GalleryCbzFile,
    GalleryScanner,
    clean_and_parse_title,
    format_bytes,
)
from ..utils.library_state import get_read_progress
from ..utils.logger import get_logger
from ..utils.xml import LANGUAGE_ISO_MAP, ComicInfoDict

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from .._types.nhentai import GalleryDetailResponse, GalleryListItem, ParsedMangaTitle

    class ParserResult(TypedDict):
        created_iso: str
        release_date: str
        authors: list[AuthorDto]
        tags: list[str]
        genres: list[str]
        lang_code: str
        series_title: str
        parsed_title: ParsedMangaTitle
        raw_title: str


logger = get_logger(__name__)


class MediaStatus(StrEnum):
    UNKNOWN = "UNKNOWN"
    ERROR = "ERROR"
    READY = "READY"
    UNSUPPORTED = "UNSUPPORTED"
    OUTDATED = "OUTDATED"


VIRTUAL_LIBRARY_ID = "virtual-nhentai-lib"
OFFLINE_COLLECTION_ID = "offline"
OFFLINE_COLLECTION_NAME = "Downloaded (Offline)"
UNKNOWN_TIMESTAMP_ISO = "1970-01-01T00:00:00Z"
UNKNOWN_RELEASE_DATE = "1970-01-01"
VALID_SORT_VALUES = ("date", "popular", "popular-today", "popular-week", "popular-month")
VALID_READ_STATUSES = ("UNREAD", "READ", "IN_PROGRESS")
# deterministic fallback mapping for nhentai list results; extended from cached Language table at request time
KNOWN_LANGUAGE_TAG_IDS: dict[int, str] = {
    6346: "ja",
    29963: "zh",
}
WHITELISTED_TAGS_FILTER = ("tag", "artist", "parody", "language", "character")


def resolve_list_item_language(tag_ids: list[int], language_id_map: Mapping[int, str] | None = None) -> str:
    for tag_id in tag_ids:
        if language_id_map and tag_id in language_id_map:
            lang_name = language_id_map[tag_id]
            iso = LANGUAGE_ISO_MAP.get(lang_name.lower(), "")
            if iso:
                return iso
        if tag_id in KNOWN_LANGUAGE_TAG_IDS:
            return KNOWN_LANGUAGE_TAG_IDS[tag_id]
    return ""


def parse_library_filters(library_id: list[str]) -> tuple[list[str], str]:
    languages: list[str] = []
    sort_type = "date"
    raw_entries: list[str] = []
    for entry in library_id:
        raw_entries.extend(part.strip() for part in entry.split(","))

    for lib_id in raw_entries:
        if not lib_id:
            continue
        if "-" not in lib_id:
            raise HTTPException(status_code=400, detail=f"Invalid library_id format: {lib_id}")
        prefix, value = lib_id.split("-", maxsplit=1)
        if not prefix or not value:
            raise HTTPException(status_code=400, detail=f"Invalid library_id format: {lib_id}")
        if prefix == "lang":
            lang = value.lower()
            if lang not in SUPPORTED_LANGUAGES:
                raise HTTPException(status_code=400, detail=f"Unsupported language library: {lib_id}")
            languages.append(lang)
        elif prefix == "sort":
            if value not in VALID_SORT_VALUES:
                raise HTTPException(status_code=400, detail=f"Unsupported sort library: {lib_id}")
            sort_type = value
        else:
            raise HTTPException(status_code=400, detail=f"Unknown library_id prefix: {lib_id}")
    return languages, sort_type


def parse_gallery(gallery: GalleryDetailResponse) -> ParserResult:
    try:
        created_dt = datetime.fromtimestamp(gallery["upload_date"], UTC)
        created_iso = created_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        release_date = created_dt.strftime("%Y-%m-%d")
    except Exception:
        created_iso = UNKNOWN_TIMESTAMP_ISO
        release_date = UNKNOWN_RELEASE_DATE

    tags_list = gallery.get("tags", [])
    artists = [t["name"] for t in tags_list if t.get("type") == "artist"]
    writers = [t["name"] for t in tags_list if t.get("type") == "group"]
    categories = [t["name"] for t in tags_list if t.get("type") == "category"]
    tags: list[str] = [
        f"{t['type'].lower()}: {t['name'].strip()}"
        for t in tags_list
        if t.get("type") in WHITELISTED_TAGS_FILTER
        and not (t.get("type") == "language" and t.get("name") == "translated")
    ]

    languages = [t["name"] for t in tags_list if t.get("type") == "language" and t.get("name") != "translated"]
    language = languages[0] if languages else "english"

    authors: list[AuthorDto] = [{"name": artist, "role": "penciller"} for artist in artists]
    authors.extend({"name": writer, "role": "writer"} for writer in writers)

    if not authors:
        authors.append({"name": "Unknown", "role": "writer"})

    lang_code = LANGUAGE_ISO_MAP.get(language.lower(), "")

    title_dict = gallery.get("title", {})
    raw_title = title_dict.get("english") or title_dict.get("japanese") or title_dict.get("pretty") or ""
    parsed_title = clean_and_parse_title(raw_title)
    series_title = parsed_title.get("english_title") or parsed_title.get("main_title") or "Unknown Series"

    return {
        "created_iso": created_iso,
        "release_date": release_date,
        "authors": authors,
        "tags": tags,
        "genres": categories or ["doujinshi"],
        "lang_code": lang_code,
        "series_title": series_title,
        "parsed_title": parsed_title,
        "raw_title": raw_title,
    }


def split_csv_names(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in value.split(",") if part.strip()]


def format_mtime_iso(path: Path) -> str:
    try:
        mtime = path.stat().st_mtime
        return datetime.fromtimestamp(mtime, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        return UNKNOWN_TIMESTAMP_ISO


def get_cbz_file_stats(path: Path) -> tuple[int, str, str]:
    try:
        st = path.stat()
        mtime_iso = datetime.fromtimestamp(st.st_mtime, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return st.st_size, format_bytes(st.st_size), mtime_iso
    except OSError:
        return 0, "0 B", UNKNOWN_TIMESTAMP_ISO


async def read_cbz_info_safe(cbz: GalleryCbzFile) -> ComicInfoDict:
    try:
        info: ComicInfoDict = await cbz.get_info()
        return info
    except Exception as e:
        logger.warning("skipping unreadable CBZ metadata for %s: %s", cbz.path, e)
        return {}


async def get_local_cbz_book_metrics(cbz: GalleryCbzFile) -> tuple[int, str, str, int]:
    size_bytes, size_str, file_mtime_iso = await asyncio.to_thread(get_cbz_file_stats, cbz.path)
    pages_count = 0
    try:
        pages_count = len(await cbz.get_page_manifest())
    except Exception as e:
        logger.warning("failed to read page manifest count for %s: %s", cbz.path, e)
    return size_bytes, size_str, file_mtime_iso, pages_count


def cbz_authors_and_tags(info: ComicInfoDict) -> tuple[list[AuthorDto], list[str], bool]:
    authors: list[AuthorDto] = [{"name": name, "role": "penciller"} for name in split_csv_names(info.get("penciller"))]
    authors.extend({"name": name, "role": "writer"} for name in split_csv_names(info.get("writer")))
    has_real_authors = bool(authors)
    if not authors:
        authors.append({"name": "Unknown", "role": "writer"})

    tags = [f"tag: {t}" for t in info.get("tags", [])]
    tags.extend(f"character: {c}" for c in info.get("characters", []))
    tags.extend(f"parody: {p}" for p in info.get("series_group", []))
    return authors, tags, has_real_authors


def enrich_list_dto_from_cbz(
    dto: SeriesDto,
    info: ComicInfoDict,
    *,
    file_mtime_iso: str,
) -> SeriesDto:
    authors, tags, has_real_authors = cbz_authors_and_tags(info)
    dto["fileLastModified"] = file_mtime_iso
    if genres := info.get("genre"):
        dto["metadata"]["genres"] = genres
    if lang_code := info.get("language"):
        dto["metadata"]["language"] = lang_code
    if tags:
        dto["metadata"]["tags"] = tags
        dto["booksMetadata"]["tags"] = tags
    if has_real_authors:
        dto["booksMetadata"]["authors"] = authors
    return dto


def cbz_library_id(cbz: GalleryCbzFile) -> str:
    lang_dir = cbz.path.parent.parent.name.lower()
    if lang_dir in SUPPORTED_LANGUAGES:
        return f"lang-{lang_dir}"
    return VIRTUAL_LIBRARY_ID


def cbz_to_series_dto(cbz: GalleryCbzFile, info: ComicInfoDict, *, file_mtime_iso: str) -> SeriesDto:
    series_title = info.get("series") or info.get("title") or str(cbz.id)
    authors, tags, _ = cbz_authors_and_tags(info)
    genres = info.get("genre") or ["doujinshi"]
    lang_code = info.get("language") or ""
    release_date = file_mtime_iso[:10] if len(file_mtime_iso) >= 10 else UNKNOWN_RELEASE_DATE
    web_url = info.get("web") or f"https://nhentai.net/g/{cbz.id}/"

    metadata = SeriesMetadata(
        status="ENDED",
        statusLock=True,
        created=file_mtime_iso,
        lastModified=file_mtime_iso,
        title=series_title,
        titleLock=True,
        titleSort=series_title,
        titleSortLock=True,
        summary="Stored locally as CBZ.",
        summaryLock=True,
        readingDirection="RIGHT_TO_LEFT",
        readingDirectionLock=True,
        publisher=info.get("translator") or "",
        publisherLock=True,
        ageRating=18,
        ageRatingLock=True,
        language=lang_code,
        languageLock=True,
        genres=genres,
        genresLock=True,
        tags=tags,
        tagsLock=True,
        totalBookCount=1,
        totalBookCountLock=True,
        sharingLabels=[],
        sharingLabelsLock=True,
        links=[{"label": "nHentai", "url": web_url}],
        linksLock=True,
        alternateTitles=[],
        alternateTitlesLock=True,
    )

    books_metadata = BookMetadataAggregationDto(
        authors=authors,
        tags=tags,
        releaseDate=release_date,
        summary="",
        summaryNumber="",
        created=file_mtime_iso,
        lastModified=file_mtime_iso,
        notableEntities=[],
    )

    return SeriesDto(
        id=str(cbz.id),
        libraryId=cbz_library_id(cbz),
        name=series_title,
        created=file_mtime_iso,
        lastModified=file_mtime_iso,
        fileLastModified=file_mtime_iso,
        booksCount=1,
        booksInProgressCount=0,
        booksReadCount=0,
        booksUnreadCount=1,
        deleted=False,
        oneshot=True,
        url=f"/api/v1/series/{cbz.id}",
        metadata=metadata,
        booksMetadata=books_metadata,
    )


async def build_single_book_dto(
    gallery_id: int,
    *,
    media_status: MediaStatus = MediaStatus.READY,
    user_id: str = "default",
    include_progress: bool = True,
) -> BookDto | None:
    """build a Komga BookDto for a gallery id from upstream/cache and local CBZ"""
    gallery = await NhentaiClientWithCache().get_gallery(gallery_id)
    cbz_file = await GalleryScanner.get_chapter_file(gallery_id)
    if not gallery and cbz_file is None:
        return None

    if not gallery and cbz_file is not None:
        info = await read_cbz_info_safe(cbz_file)
        size_bytes, size_str, file_mtime_iso, pages_count = await get_local_cbz_book_metrics(cbz_file)
        book_dto = cbz_to_book_dto(
            cbz_file,
            info,
            media_status=media_status,
            size_bytes=size_bytes,
            size_str=size_str,
            file_mtime_iso=file_mtime_iso,
            pages_count=pages_count,
        )
    else:
        assert gallery is not None
        book_dto = gallery_to_book_dto(gallery, media_status)
        if cbz_file is not None:
            size_bytes, size_str, file_mtime_iso, pages_count = await get_local_cbz_book_metrics(cbz_file)
            book_dto["sizeBytes"] = size_bytes
            book_dto["size"] = size_str
            book_dto["fileLastModified"] = file_mtime_iso
            if pages_count > 0:
                book_dto["media"]["pagesCount"] = pages_count

    if include_progress:
        read_progress = await get_read_progress(str(gallery_id), user_id=user_id)
        if read_progress is not None:
            book_dto["readProgress"] = read_progress
    return book_dto


def gallery_to_series_dto(gallery: GalleryDetailResponse) -> SeriesDto:
    parsed_data = parse_gallery(gallery)
    metadata = SeriesMetadata(
        status="ENDED",
        statusLock=True,
        created=parsed_data["created_iso"],
        lastModified=parsed_data["created_iso"],
        title=parsed_data["series_title"],
        titleLock=True,
        titleSort=parsed_data["series_title"],
        titleSortLock=True,
        summary=f"Extracted from nHentai tags. Uploaded on {parsed_data['created_iso']}.",
        summaryLock=True,
        readingDirection="RIGHT_TO_LEFT",
        readingDirectionLock=True,
        publisher=gallery.get("scanlator") or "",
        publisherLock=True,
        ageRating=18,
        ageRatingLock=True,
        language=parsed_data["lang_code"],
        languageLock=True,
        genres=parsed_data["genres"],
        genresLock=True,
        tags=parsed_data["tags"],
        tagsLock=True,
        totalBookCount=1,
        totalBookCountLock=True,
        sharingLabels=[],
        sharingLabelsLock=True,
        links=[{"label": "nHentai", "url": f"https://nhentai.net/g/{gallery['id']}/"}],
        linksLock=True,
        alternateTitles=[],
        alternateTitlesLock=True,
    )

    books_metadata = BookMetadataAggregationDto(
        authors=parsed_data["authors"],
        tags=parsed_data["tags"],
        releaseDate=parsed_data["release_date"],
        summary="",
        summaryNumber="",
        created=parsed_data["created_iso"],
        lastModified=parsed_data["created_iso"],
        notableEntities=[],
    )

    return SeriesDto(
        id=str(gallery["id"]),
        libraryId=VIRTUAL_LIBRARY_ID,
        name=parsed_data["series_title"],
        created=parsed_data["created_iso"],
        lastModified=parsed_data["created_iso"],
        fileLastModified=parsed_data["created_iso"],
        booksCount=1,
        booksInProgressCount=0,
        booksReadCount=0,
        booksUnreadCount=1,
        deleted=False,
        oneshot=True,
        url=f"/api/v1/series/{gallery['id']}",
        metadata=metadata,
        booksMetadata=books_metadata,
    )


def list_item_to_series_dto(
    item: GalleryListItem,
    language_id_map: Mapping[int, str] | None = None,
) -> SeriesDto:
    # GalleryListItem from nhentai API v2 omits upload_date; emit stable epoch timestamps
    created_iso = UNKNOWN_TIMESTAMP_ISO
    release_date = UNKNOWN_RELEASE_DATE

    authors: list[AuthorDto] = [{"name": "Unknown", "role": "writer"}]

    tag_ids = item.get("tag_ids", [])
    lang_code = resolve_list_item_language(tag_ids, language_id_map)

    raw_title = item.get("english_title") or item.get("japanese_title") or ""
    parsed_title = clean_and_parse_title(raw_title)
    series_title = parsed_title.get("english_title") or parsed_title.get("main_title") or "Unknown Gallery"

    metadata = SeriesMetadata(
        status="ENDED",
        statusLock=True,
        created=created_iso,
        lastModified=created_iso,
        title=parsed_title["main_title"],
        titleLock=True,
        titleSort=series_title,
        titleSortLock=True,
        summary="Extracted from nHentai list results.",
        summaryLock=True,
        readingDirection="RIGHT_TO_LEFT",
        readingDirectionLock=True,
        publisher="",
        publisherLock=True,
        ageRating=18,
        ageRatingLock=True,
        language=lang_code,
        languageLock=True,
        genres=["doujinshi"],
        genresLock=True,
        tags=[],
        tagsLock=True,
        totalBookCount=1,
        totalBookCountLock=True,
        sharingLabels=[],
        sharingLabelsLock=True,
        links=[{"label": "nHentai", "url": f"https://nhentai.net/g/{item['id']}/"}],
        linksLock=True,
        alternateTitles=[],
        alternateTitlesLock=True,
    )

    books_metadata = BookMetadataAggregationDto(
        authors=authors,
        tags=[],
        releaseDate=release_date,
        summary="",
        summaryNumber="",
        created=created_iso,
        lastModified=created_iso,
        notableEntities=[],
    )

    return SeriesDto(
        id=str(item["id"]),
        libraryId=VIRTUAL_LIBRARY_ID,
        name=series_title,
        created=created_iso,
        lastModified=created_iso,
        fileLastModified=created_iso,
        booksCount=1,
        booksInProgressCount=0,
        booksReadCount=0,
        booksUnreadCount=1,
        deleted=False,
        oneshot=True,
        url=f"/api/v1/series/{item['id']}",
        metadata=metadata,
        booksMetadata=books_metadata,
    )


def cbz_to_book_dto(
    cbz: GalleryCbzFile,
    info: ComicInfoDict,
    *,
    media_status: MediaStatus,
    size_bytes: int,
    size_str: str,
    file_mtime_iso: str,
    pages_count: int,
) -> BookDto:
    series_title = info.get("series") or info.get("title") or str(cbz.id)
    authors, tags, _ = cbz_authors_and_tags(info)
    release_date = file_mtime_iso[:10] if len(file_mtime_iso) >= 10 else UNKNOWN_RELEASE_DATE
    web_url = info.get("web") or f"https://nhentai.net/g/{cbz.id}/"
    resolved_pages = pages_count if pages_count > 0 else (info.get("page_count") or 0)

    return BookDto(
        id=str(cbz.id),
        seriesId=str(cbz.id),
        seriesTitle=series_title,
        name="Oneshot",
        number=1,
        created=file_mtime_iso,
        lastModified=file_mtime_iso,
        fileLastModified=file_mtime_iso,
        sizeBytes=size_bytes,
        size=size_str,
        media=MediaDto(
            status=media_status.value,
            mediaType="application/zip",
            pagesCount=resolved_pages,
            mediaProfile="DIVINA",
            comment="",
            epubDivinaCompatible=False,
            epubIsKepub=False,
        ),
        metadata=BookMetadataDto(
            title="Oneshot",
            titleLock=True,
            summary="",
            summaryLock=True,
            number="1",
            numberLock=True,
            numberSort=1.0,
            numberSortLock=True,
            releaseDate=release_date,
            releaseDateLock=True,
            authors=authors,
            authorsLock=True,
            tags=tags,
            tagsLock=True,
            created=file_mtime_iso,
            isbn="",
            isbnLock=True,
            lastModified=file_mtime_iso,
            links=[{"label": "nHentai", "url": web_url}],
            linksLock=True,
            notableEntities=[],
            notableEntitiesLock=True,
        ),
        deleted=False,
        fileHash="",
        libraryId=cbz_library_id(cbz),
        oneshot=True,
        url=f"/api/v1/books/{cbz.id}",
    )


def gallery_to_book_dto(gallery: GalleryDetailResponse, media_status: MediaStatus) -> BookDto:
    parsed_data = parse_gallery(gallery)
    return BookDto(
        id=f"{gallery['id']}",
        seriesId=str(gallery["id"]),
        seriesTitle=parsed_data["series_title"],
        name="Oneshot",
        number=1,
        created=parsed_data["created_iso"],
        lastModified=parsed_data["created_iso"],
        fileLastModified=parsed_data["created_iso"],
        sizeBytes=0,
        size="0 B",
        media=MediaDto(
            status=media_status.value,
            mediaType="application/zip",
            pagesCount=gallery["num_pages"],
            mediaProfile="DIVINA",
            comment="",
            epubDivinaCompatible=False,
            epubIsKepub=False,
        ),
        metadata=BookMetadataDto(
            title="Oneshot",
            titleLock=True,
            summary="",
            summaryLock=True,
            number="1",
            numberLock=True,
            numberSort=1.0,
            numberSortLock=True,
            releaseDate=parsed_data["release_date"],
            releaseDateLock=True,
            authors=parsed_data["authors"],
            authorsLock=True,
            tags=parsed_data["tags"],
            tagsLock=True,
            created=parsed_data["created_iso"],
            isbn="",
            isbnLock=True,
            lastModified=parsed_data["created_iso"],
            links=[{"label": "nHentai", "url": f"https://nhentai.net/g/{gallery['id']}/"}],
            linksLock=True,
            notableEntities=[],
            notableEntitiesLock=True,
        ),
        deleted=False,
        fileHash="",
        libraryId=VIRTUAL_LIBRARY_ID,
        oneshot=True,
        url=f"/api/v1/books/{gallery['id']}",
    )
