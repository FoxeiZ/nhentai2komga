from __future__ import annotations

import asyncio
import json
import re
import shutil
from datetime import UTC, datetime
from enum import StrEnum
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, TypedDict

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, StreamingResponse

from .._types.komga import (
    AuthorDto,
    BookDto,
    BookMetadataAggregationDto,
    BookMetadataDto,
    MediaDto,
    Pageable,
    PageWrapperDto,
    SeriesDto,
    SeriesMetadata,
    SeriesSearchDto,
    Sort,
)
from ..client.nhentai import NhentaiClientWithCache, UpstreamUnavailableError
from ..config import Config
from ..downloader import DownloadPool
from ..enums import DownloadStatus, FileStatus, Permission
from ..manga import (
    SUPPORTED_IMAGE_TYPES,
    SUPPORTED_LANGUAGES,
    GalleryCbzFile,
    GalleryScanner,
    check_file_status,
    check_file_status_gallery,
    clean_and_parse_title,
    format_bytes,
    make_gallery_path,
    rewrite_cbz_comic_info,
)
from ..utils.auth import AuthUser, get_current_user, get_current_user_id, require_permission
from ..utils.cache import MetadataCacheManager
from ..utils.library_state import (
    apply_read_progress_to_series,
    get_read_progress,
    get_read_progress_map,
    list_read_progress,
)
from ..utils.logger import get_logger
from ..utils.series_search import ParsedSeriesSearch, parse_series_search
from ..utils.xml import LANGUAGE_ISO_MAP, ComicInfoDict

if TYPE_CHECKING:
    from collections.abc import Mapping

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

router = APIRouter(
    prefix="/series",
    tags=["series"],
)


class MediaStatus(StrEnum):
    UNKNOWN = "UNKNOWN"
    ERROR = "ERROR"
    READY = "READY"
    UNSUPPORTED = "UNSUPPORTED"
    OUTDATED = "OUTDATED"


VIRTUAL_LIBRARY_ID = "virtual-nhentai-lib"
OFFLINE_COLLECTION_ID = "offline"
OFFLINE_COLLECTION_NAME = "Downloaded (Offline)"
VALID_SUGGESTION_TIERS = ("all", "trending", "active", "declined", "hidden", "mine", "history")
UNKNOWN_TIMESTAMP_ISO = "1970-01-01T00:00:00Z"
UNKNOWN_RELEASE_DATE = "1970-01-01"
VALID_SORT_VALUES = ("date", "popular", "popular-today", "popular-week", "popular-month")
VALID_READ_STATUSES = ("UNREAD", "READ", "IN_PROGRESS")
# deterministic fallback mapping for nhentai list results; extended from cached Language table at request time
KNOWN_LANGUAGE_TAG_IDS: dict[int, str] = {
    6346: "ja",
    29963: "zh",
}
EMPTY_SORT: Sort = {"empty": True, "sorted": False, "unsorted": True}
WHITELISTED_TAGS_FILTER = ("tag", "artist", "parody", "language", "character")
TAGS_PARSE_REGEX = rf"({'|'.join(WHITELISTED_TAGS_FILTER)}):\s*(\S+(?: (?!{':|'.join(WHITELISTED_TAGS_FILTER)}:)\S+)*)"


def _make_pageable(page: int, size: int, *, paged: bool = True) -> Pageable:
    return {
        "offset": page * size if paged else 0,
        "pageNumber": page,
        "pageSize": size,
        "paged": paged,
        "sort": EMPTY_SORT,
        "unpaged": not paged,
    }


def _empty_series_page(page: int = 0, size: int = 25) -> PageWrapperDto[SeriesDto]:
    return PageWrapperDto[SeriesDto](
        content=[],
        empty=True,
        first=page == 0,
        last=True,
        number=page,
        numberOfElements=0,
        size=size,
        totalElements=0,
        totalPages=0,
        pageable=_make_pageable(page, size),
        sort=EMPTY_SORT,
    )


def _resolve_list_item_language(tag_ids: list[int], language_id_map: Mapping[int, str] | None = None) -> str:
    for tag_id in tag_ids:
        if language_id_map and tag_id in language_id_map:
            lang_name = language_id_map[tag_id]
            iso = LANGUAGE_ISO_MAP.get(lang_name.lower(), "")
            if iso:
                return iso
        if tag_id in KNOWN_LANGUAGE_TAG_IDS:
            return KNOWN_LANGUAGE_TAG_IDS[tag_id]
    return ""


def _parse_library_filters(library_id: list[str]) -> tuple[list[str], str]:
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


def _parser(gallery: GalleryDetailResponse) -> ParserResult:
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


def _split_csv_names(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in value.split(",") if part.strip()]


def _format_mtime_iso(path: Path) -> str:
    try:
        mtime = path.stat().st_mtime
        return datetime.fromtimestamp(mtime, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        return UNKNOWN_TIMESTAMP_ISO


def _get_cbz_file_stats(path: Path) -> tuple[int, str, str]:
    try:
        st = path.stat()
        mtime_iso = datetime.fromtimestamp(st.st_mtime, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return st.st_size, format_bytes(st.st_size), mtime_iso
    except OSError:
        return 0, "0 B", UNKNOWN_TIMESTAMP_ISO


async def _read_cbz_info_safe(cbz: GalleryCbzFile) -> ComicInfoDict:
    try:
        info: ComicInfoDict = await cbz.get_info()
        return info
    except Exception as e:
        logger.warning("skipping unreadable CBZ metadata for %s: %s", cbz.path, e)
        return {}


async def _get_local_cbz_book_metrics(cbz: GalleryCbzFile) -> tuple[int, str, str, int]:
    size_bytes, size_str, file_mtime_iso = await asyncio.to_thread(_get_cbz_file_stats, cbz.path)
    pages_count = 0
    try:
        pages_count = len(await cbz.get_page_manifest())
    except Exception as e:
        logger.warning("failed to read page manifest count for %s: %s", cbz.path, e)
    return size_bytes, size_str, file_mtime_iso, pages_count


def _cbz_authors_and_tags(info: ComicInfoDict) -> tuple[list[AuthorDto], list[str], bool]:
    authors: list[AuthorDto] = [{"name": name, "role": "penciller"} for name in _split_csv_names(info.get("penciller"))]
    authors.extend({"name": name, "role": "writer"} for name in _split_csv_names(info.get("writer")))
    has_real_authors = bool(authors)
    if not authors:
        authors.append({"name": "Unknown", "role": "writer"})

    tags = [f"tag: {t}" for t in info.get("tags", [])]
    tags.extend(f"character: {c}" for c in info.get("characters", []))
    tags.extend(f"parody: {p}" for p in info.get("series_group", []))
    return authors, tags, has_real_authors


def _enrich_list_dto_from_cbz(
    dto: SeriesDto,
    info: ComicInfoDict,
    *,
    file_mtime_iso: str,
) -> SeriesDto:
    authors, tags, has_real_authors = _cbz_authors_and_tags(info)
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


def _cbz_library_id(cbz: GalleryCbzFile) -> str:
    lang_dir = cbz.path.parent.parent.name.lower()
    if lang_dir in SUPPORTED_LANGUAGES:
        return f"lang-{lang_dir}"
    return VIRTUAL_LIBRARY_ID


def cbz_to_series_dto(cbz: GalleryCbzFile, info: ComicInfoDict, *, file_mtime_iso: str) -> SeriesDto:
    series_title = info.get("series") or info.get("title") or str(cbz.id)
    authors, tags, _ = _cbz_authors_and_tags(info)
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
        libraryId=_cbz_library_id(cbz),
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


def _matches_offline_filters(
    dto: SeriesDto,
    *,
    search: str,
    requested_languages: list[str],
    language_codes: list[str],
    genres: list[str],
    tags: list[str],
    authors: list[str],
    publishers: list[str],
) -> bool:
    if search:
        needle = search.lower()
        haystack = " ".join(
            [
                dto["name"],
                dto["id"],
                *dto["metadata"]["tags"],
                *dto["metadata"]["genres"],
                *(a["name"] for a in dto["booksMetadata"]["authors"]),
            ]
        ).lower()
        if needle not in haystack:
            return False

    if requested_languages:
        allowed_iso = {LANGUAGE_ISO_MAP.get(lang.lower(), "") for lang in requested_languages}
        if dto["metadata"]["language"].lower() not in allowed_iso:
            return False

    if language_codes:
        allowed_codes = {code.strip().lower() for code in language_codes if code.strip()}
        if allowed_codes and dto["metadata"]["language"].lower() not in allowed_codes:
            return False

    if genres:
        dto_genres = {g.lower() for g in dto["metadata"]["genres"]}
        if not any(g.strip().lower() in dto_genres for g in genres if g.strip()):
            return False

    if tags:
        dto_tags_raw = {t.lower() for t in dto["metadata"]["tags"]}
        dto_tags_bare = {t.split(":", maxsplit=1)[1].strip() for t in dto_tags_raw if ":" in t}
        for req_tag in tags:
            normalized = req_tag.strip().lower()
            if not normalized:
                continue
            if normalized not in dto_tags_raw and normalized not in dto_tags_bare:
                return False

    if authors:
        dto_authors = {a["name"].lower() for a in dto["booksMetadata"]["authors"]}
        if not any(a.strip().lower() in dto_authors for a in authors if a.strip()):
            return False

    if publishers:
        dto_publisher = dto["metadata"]["publisher"].lower()
        if not any(p.strip().lower() == dto_publisher for p in publishers if p.strip()):
            return False

    return True


def _series_read_status(dto: SeriesDto) -> str:
    if dto["booksReadCount"] > 0:
        return "READ"
    if dto["booksInProgressCount"] > 0:
        return "IN_PROGRESS"
    return "UNREAD"


def _resolve_sort_params(sort: list[str] | None) -> tuple[str | None, tuple[str, bool] | None]:
    """parse Komga/Spring sort params into (upstream_sort_type, (dto_field_key, reverse))"""
    if not sort:
        return None, None
    upstream_sort: str | None = None
    dto_sort: tuple[str, bool] | None = None
    field_map = {
        "metadata.titlesort": "title_sort",
        "title": "title_sort",
        "name": "name",
        "createddate": "created",
        "created": "created",
        "lastmodifieddate": "last_modified",
        "lastmodified": "last_modified",
        "metadata.releasedate": "release_date",
    }
    for raw in sort:
        for token in raw.split(";"):
            cleaned = token.strip()
            if not cleaned:
                continue
            parts = [p.strip() for p in cleaned.split(",", maxsplit=1)]
            key = parts[0].lower()
            direction = parts[1].lower() if len(parts) > 1 else "asc"
            reverse = direction == "desc"
            if key in VALID_SORT_VALUES and upstream_sort is None:
                upstream_sort = key
            elif key in field_map and dto_sort is None:
                dto_sort = (field_map[key], reverse)
    return upstream_sort, dto_sort


def _apply_dto_sort(dtos: list[SeriesDto], dto_sort: tuple[str, bool] | None) -> Sort:
    if dto_sort is None:
        return EMPTY_SORT
    field_key, reverse = dto_sort

    def _sort_key(dto: SeriesDto) -> str:
        if field_key == "title_sort":
            return dto["metadata"]["titleSort"].lower()
        if field_key == "name":
            return dto["name"].lower()
        if field_key == "created":
            return dto["created"] or ""
        if field_key == "last_modified":
            return dto["lastModified"] or ""
        return dto["metadata"].get("releaseDate") or ""

    dtos.sort(key=_sort_key, reverse=reverse)
    return {"empty": False, "sorted": True, "unsorted": False}


def _paginate_series_dtos(
    dtos: list[SeriesDto],
    *,
    page: int,
    size: int,
    unpaged: bool,
    sort_meta: Sort = EMPTY_SORT,
) -> PageWrapperDto[SeriesDto]:
    total_elements = len(dtos)
    if unpaged:
        page_size = total_elements if total_elements > 0 else size
        page_items = dtos
        total_pages = 1 if total_elements > 0 else 0
        is_last = True
    else:
        page_size = size
        start = page * page_size
        page_items = dtos[start : start + page_size]
        total_pages = (total_elements + page_size - 1) // page_size if total_elements > 0 else 0
        is_last = page + 1 >= total_pages if total_pages > 0 else True

    return PageWrapperDto[SeriesDto](
        content=page_items,
        empty=len(page_items) == 0,
        first=page == 0,
        last=is_last,
        number=page,
        numberOfElements=len(page_items),
        size=page_size,
        totalElements=total_elements,
        totalPages=total_pages,
        pageable=_make_pageable(page, page_size, paged=not unpaged),
        sort=sort_meta,
    )


def _matches_any_of_branches(
    dto: SeriesDto,
    branches: list[ParsedSeriesSearch],
    *,
    requested_languages: list[str],
) -> bool:
    for branch in branches:
        if branch.empty_read_status:
            continue
        if branch.read_statuses and _series_read_status(dto) not in branch.read_statuses:
            continue
        if _matches_offline_filters(
            dto,
            search=branch.search,
            requested_languages=requested_languages,
            language_codes=branch.languages,
            genres=branch.genres,
            tags=branch.tags,
            authors=branch.authors,
            publishers=[],
        ):
            return True
    return False


async def build_offline_series_page(
    *,
    page: int = 0,
    size: int = 20,
    unpaged: bool = False,
    search: str = "",
    requested_languages: list[str] | None = None,
    language_codes: list[str] | None = None,
    genres: list[str] | None = None,
    tags: list[str] | None = None,
    authors: list[str] | None = None,
    publishers: list[str] | None = None,
    include_cached_sqlite: bool = False,
    user_id: str = "default",
    read_statuses: set[str] | None = None,
    any_of_branches: list[ParsedSeriesSearch] | None = None,
    dto_sort: tuple[str, bool] | None = None,
) -> PageWrapperDto[SeriesDto]:
    cbz_files = await GalleryScanner.get_all_chapter_files()
    dtos: list[SeriesDto] = []
    seen_ids: set[str] = set()
    for cbz in cbz_files:
        info = await _read_cbz_info_safe(cbz)
        file_mtime_iso = await asyncio.to_thread(_format_mtime_iso, cbz.path)
        dto = cbz_to_series_dto(cbz, info, file_mtime_iso=file_mtime_iso)
        seen_ids.add(dto["id"])
        if _matches_offline_filters(
            dto,
            search=search.strip(),
            requested_languages=requested_languages or [],
            language_codes=language_codes or [],
            genres=genres or [],
            tags=tags or [],
            authors=authors or [],
            publishers=publishers or [],
        ):
            dtos.append(dto)

    if include_cached_sqlite:
        cached_series = await MetadataCacheManager().list_series(limit=200)
        for detail in cached_series:
            sid = str(detail["id"])
            if sid in seen_ids:
                continue
            seen_ids.add(sid)
            dto = gallery_to_series_dto(detail)
            if _matches_offline_filters(
                dto,
                search=search.strip(),
                requested_languages=requested_languages or [],
                language_codes=language_codes or [],
                genres=genres or [],
                tags=tags or [],
                authors=authors or [],
                publishers=publishers or [],
            ):
                dtos.append(dto)

    if dtos:
        progress_map = await get_read_progress_map([d["id"] for d in dtos], user_id=user_id)
        for dto in dtos:
            apply_read_progress_to_series(dto, progress_map.get(dto["id"]))
        if read_statuses:
            dtos = [d for d in dtos if _series_read_status(d) in read_statuses]
        if any_of_branches:
            dtos = [
                d
                for d in dtos
                if _matches_any_of_branches(d, any_of_branches, requested_languages=requested_languages or [])
            ]

    sort_meta = _apply_dto_sort(dtos, dto_sort)
    return _paginate_series_dtos(dtos, page=page, size=size, unpaged=unpaged, sort_meta=sort_meta)


async def build_tracked_series_page(
    *,
    user_id: str,
    read_statuses: set[str],
    page: int = 0,
    size: int = 25,
    unpaged: bool = False,
    search: str = "",
    requested_languages: list[str] | None = None,
    genres: list[str] | None = None,
    tags: list[str] | None = None,
    authors: list[str] | None = None,
) -> PageWrapperDto[SeriesDto]:
    progress_by_book = await list_read_progress(user_id=user_id)
    matching_entries: list[tuple[str, str]] = []
    for book_id, progress in progress_by_book.items():
        status_label = "READ" if progress["completed"] else "IN_PROGRESS"
        if status_label in read_statuses:
            matching_entries.append((book_id, progress["lastModified"]))
    if not matching_entries:
        return _empty_series_page(page=page, size=size)

    # show most recently read entries first
    matching_entries.sort(key=lambda pair: pair[1], reverse=True)
    nh_client = NhentaiClientWithCache()
    dtos: list[SeriesDto] = []
    for book_id, _ in matching_entries:
        if not book_id.isdigit():
            continue
        gid = int(book_id)
        cbz_file = await GalleryScanner.get_chapter_file(gid)
        if cbz_file is not None:
            info = await _read_cbz_info_safe(cbz_file)
            file_mtime_iso = await asyncio.to_thread(_format_mtime_iso, cbz_file.path)
            dto = cbz_to_series_dto(cbz_file, info, file_mtime_iso=file_mtime_iso)
        else:
            gallery = await nh_client.get_gallery(gid)
            if not gallery:
                continue
            dto = gallery_to_series_dto(gallery)
        apply_read_progress_to_series(dto, progress_by_book.get(book_id))
        if _matches_offline_filters(
            dto,
            search=search.strip(),
            requested_languages=requested_languages or [],
            language_codes=[],
            genres=genres or [],
            tags=tags or [],
            authors=authors or [],
            publishers=[],
        ):
            dtos.append(dto)

    return _paginate_series_dtos(dtos, page=page, size=size, unpaged=unpaged)


async def build_single_book_dto(
    gallery_id: int,
    *,
    media_status: MediaStatus = MediaStatus.READY,
    user_id: str = "default",
) -> BookDto | None:
    """build a Komga BookDto for a gallery id from upstream/cache and local CBZ"""
    gallery = await NhentaiClientWithCache().get_gallery(gallery_id)
    cbz_file = await GalleryScanner.get_chapter_file(gallery_id)
    if not gallery and cbz_file is None:
        return None

    if not gallery and cbz_file is not None:
        info = await _read_cbz_info_safe(cbz_file)
        size_bytes, size_str, file_mtime_iso, pages_count = await _get_local_cbz_book_metrics(cbz_file)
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
            size_bytes, size_str, file_mtime_iso, pages_count = await _get_local_cbz_book_metrics(cbz_file)
            book_dto["sizeBytes"] = size_bytes
            book_dto["size"] = size_str
            book_dto["fileLastModified"] = file_mtime_iso
            if pages_count > 0:
                book_dto["media"]["pagesCount"] = pages_count

    read_progress = await get_read_progress(str(gallery_id), user_id=user_id)
    if read_progress is not None:
        book_dto["readProgress"] = read_progress
    return book_dto


def gallery_to_series_dto(gallery: GalleryDetailResponse) -> SeriesDto:
    parsed_data = _parser(gallery)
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
    lang_code = _resolve_list_item_language(tag_ids, language_id_map)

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
    authors, tags, _ = _cbz_authors_and_tags(info)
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
        libraryId=_cbz_library_id(cbz),
        oneshot=True,
        url=f"/api/v1/books/{cbz.id}",
    )


def gallery_to_book_dto(gallery: GalleryDetailResponse, media_status: MediaStatus) -> BookDto:
    parsed_data = _parser(gallery)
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


async def _query_series_page(
    *,
    user_id: str,
    search: str = "",
    library_id: list[str] | None = None,
    collection_id: str | None = None,
    page: int = 0,
    size: int = 25,
    unpaged: bool = False,
    sort: list[str] | None = None,
    deleted: bool = False,
    genre: list[str] | None = None,
    tag: list[str] | None = None,
    author: list[str] | None = None,
    languages: list[str] | None = None,
    normalized_read_statuses: set[str] | None = None,
    any_of_branches: list[ParsedSeriesSearch] | None = None,
) -> PageWrapperDto[SeriesDto]:
    if page < 0:
        raise HTTPException(status_code=400, detail="page must be >= 0")
    if size < 1 or size > 200:
        raise HTTPException(status_code=400, detail="size must be between 1 and 200")

    requested_languages: list[str] = []
    sort_type = "date"
    if library_id:
        requested_languages, sort_type = _parse_library_filters(library_id)

    upstream_sort, dto_sort = _resolve_sort_params(sort)
    if upstream_sort is not None:
        sort_type = upstream_sort

    if deleted:
        return _empty_series_page(page=page, size=size)

    if collection_id == OFFLINE_COLLECTION_ID:
        return await build_offline_series_page(
            page=page,
            size=size,
            unpaged=unpaged,
            search=search,
            requested_languages=requested_languages,
            language_codes=languages,
            genres=genre,
            tags=tag,
            authors=author,
            user_id=user_id,
            read_statuses=normalized_read_statuses,
            any_of_branches=any_of_branches,
            dto_sort=dto_sort,
        )

    if collection_id:
        return _empty_series_page(page=page, size=size)

    if normalized_read_statuses and "UNREAD" not in normalized_read_statuses:
        tracked = await build_tracked_series_page(
            user_id=user_id,
            read_statuses=normalized_read_statuses,
            page=page,
            size=size,
            unpaged=unpaged,
            search=search,
            requested_languages=requested_languages,
            genres=genre,
            tags=tag,
            authors=author,
        )
        if dto_sort is not None or any_of_branches:
            items = list(tracked["content"])
            if any_of_branches:
                items = [
                    item
                    for item in items
                    if _matches_any_of_branches(item, any_of_branches, requested_languages=requested_languages)
                ]
            sort_meta = _apply_dto_sort(items, dto_sort)
            return _paginate_series_dtos(items, page=page, size=size, unpaged=unpaged, sort_meta=sort_meta)
        return tracked

    if any_of_branches:
        logger.warning("upstream search cannot express multi-branch anyOf; applying first branch only")
        first = any_of_branches[0]
        if not search and first.search:
            search = first.search
        genre = list(genre or []) + first.genres
        tag = list(tag or []) + first.tags
        author = list(author or []) + first.authors
        languages = list(languages or []) + first.languages

    _client = NhentaiClientWithCache()

    genre_list = genre or []
    tag_list = tag or []
    author_list = author or []
    query_parts: list[str] = []

    search = search.strip()
    if search:
        for match in re.finditer(TAGS_PARSE_REGEX, search, re.IGNORECASE | re.MULTILINE | re.DOTALL):
            key: str = match.group(1).lower()
            value: str = match.group(2).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            if key == "tag":
                query_parts.append(f'tag:"{value}"')
            elif key == "artist":
                author_list.append(value)
            elif key == "parody":
                query_parts.append(f'parody:"{value}"')
            elif key == "language":
                query_parts.append(f'language:"{value}"')
            elif key == "character":
                query_parts.append(f'character:"{value}"')

        extra_query = re.sub(TAGS_PARSE_REGEX, "", search, flags=re.IGNORECASE | re.MULTILINE | re.DOTALL)
        extra_query = re.sub(r"\s+", " ", extra_query).strip()
        if extra_query:
            query_parts.append(extra_query)

    query_parts.extend(f'category:"{g}"' for g in genre_list)
    query_parts.extend(f'tag:"{t}"' for t in tag_list)
    query_parts.extend(f'artist:"{a}"' for a in author_list)
    if languages:
        query_parts.extend(f'language:"{lang}"' for lang in languages)

    has_language_filter = any(part.startswith("language:") for part in query_parts)
    if not has_language_filter and requested_languages:
        query_parts.extend(f'language:"{lang}"' for lang in requested_languages)

    query_str = " ".join(query_parts)

    try:
        if query_str:
            page_data = await _client.search_paginated(query_str, sort_type, page + 1, raise_on_error=True)
        elif sort_type != "date":
            page_data = await _client.search_paginated(" ", sort_type, page + 1, raise_on_error=True)
        else:
            page_data = await _client.get_homepage_paginated(page + 1, raise_on_error=True)
    except UpstreamUnavailableError as exc:
        logger.warning("upstream listing failed (%s), falling back to local CBZ and SQLite cache", exc)
        return await build_offline_series_page(
            page=page,
            size=size,
            unpaged=unpaged,
            search=search,
            requested_languages=requested_languages,
            language_codes=languages,
            genres=genre_list,
            tags=tag_list,
            authors=author_list,
            include_cached_sqlite=True,
            user_id=user_id,
            read_statuses=normalized_read_statuses,
            any_of_branches=any_of_branches,
            dto_sort=dto_sort,
        )

    list_items = page_data.get("result", [])
    language_id_map = await MetadataCacheManager().get_language_tag_map() if list_items else None
    local_chapters = await GalleryScanner.chapter_files() if list_items else {}
    content: list[SeriesDto] = []
    for item in list_items:
        dto = list_item_to_series_dto(item, language_id_map=language_id_map)
        cbz_file = local_chapters.get(item["id"])
        if cbz_file is not None:
            info = await _read_cbz_info_safe(cbz_file)
            file_mtime_iso = await asyncio.to_thread(_format_mtime_iso, cbz_file.path)
            _enrich_list_dto_from_cbz(dto, info, file_mtime_iso=file_mtime_iso)
        content.append(dto)

    if content:
        progress_map = await get_read_progress_map([item["id"] for item in content], user_id=user_id)
        for item in content:
            apply_read_progress_to_series(item, progress_map.get(item["id"]))
        if normalized_read_statuses:
            content = [item for item in content if _series_read_status(item) in normalized_read_statuses]

    sort_meta = _apply_dto_sort(content, dto_sort)
    if upstream_sort is not None and sort_meta == EMPTY_SORT:
        sort_meta: Sort = {"empty": False, "sorted": True, "unsorted": False}

    raw_per_page = page_data.get("per_page")
    upstream_page_size = raw_per_page if isinstance(raw_per_page, int) and raw_per_page > 0 else 25
    if unpaged:
        page_size = len(content) if content else size
    elif size < len(content):
        content = content[:size]
        page_size = size
    else:
        page_size = upstream_page_size if size == 25 else size

    raw_num_pages = page_data.get("num_pages", 0)
    total_pages = max(raw_num_pages, 0)
    if not content and total_pages == 0:
        total_elements = 0
    else:
        raw_total = page_data.get("total")
        if isinstance(raw_total, int) and raw_total >= 0:
            total_elements = raw_total
        elif total_pages > 0:
            total_elements = total_pages * upstream_page_size
        else:
            total_elements = page * upstream_page_size + len(content)
            total_pages = page + 1
    is_last = True if unpaged else (page + 1 >= total_pages if total_pages > 0 else True)

    return PageWrapperDto[SeriesDto](
        content=content,
        empty=len(content) == 0,
        first=page == 0,
        last=is_last,
        number=page,
        numberOfElements=len(content),
        size=page_size,
        totalElements=total_elements,
        totalPages=total_pages,
        pageable=_make_pageable(page, page_size, paged=not unpaged),
        sort=sort_meta,
    )


@router.get("")
async def get_series(
    user_id: Annotated[str, Depends(get_current_user_id)],
    search: str = "",
    library_id: Annotated[list[str] | None, Query()] = None,
    collection_id: Annotated[str | None, Query()] = None,
    page: int = 0,
    size: int = 25,
    unpaged: bool = False,
    deleted: bool = False,
    sort: Annotated[list[str] | None, Query()] = None,
    genre: Annotated[list[str] | None, Query()] = None,
    tag: Annotated[list[str] | None, Query()] = None,
    author: Annotated[list[str] | None, Query()] = None,
    read_status: Annotated[list[str] | None, Query()] = None,
) -> PageWrapperDto[SeriesDto]:
    """facade for nHentai search/list, supporting dynamic query translation"""
    normalized_read_statuses: set[str] | None = None
    if read_status:
        parsed_statuses = {status.strip().upper() for status in read_status if status.strip()}
        invalid_statuses = parsed_statuses - set(VALID_READ_STATUSES)
        if invalid_statuses:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported read_status value(s): {', '.join(sorted(invalid_statuses))}",
            )
        if parsed_statuses:
            normalized_read_statuses = parsed_statuses

    return await _query_series_page(
        user_id=user_id,
        search=search,
        library_id=library_id,
        collection_id=collection_id,
        page=page,
        size=size,
        unpaged=unpaged,
        sort=sort,
        deleted=deleted,
        genre=genre,
        tag=tag,
        author=author,
        normalized_read_statuses=normalized_read_statuses,
    )


@router.post("/list")
async def post_series_list(
    user_id: Annotated[str, Depends(get_current_user_id)],
    body: SeriesSearchDto | None = None,
    page: int = 0,
    size: int = 25,
    unpaged: bool = False,
    sort: Annotated[list[str] | None, Query()] = None,
) -> PageWrapperDto[SeriesDto]:
    """Komga 1.19+ series search endpoint used by newer Mihon/Tachiyomi clients"""
    parsed = parse_series_search(dict(body) if body is not None else None)
    if parsed.empty_read_status:
        return _empty_series_page(page=page, size=size)
    return await _query_series_page(
        user_id=user_id,
        search=parsed.search,
        library_id=parsed.library_ids or None,
        collection_id=parsed.collection_id,
        page=page,
        size=size,
        unpaged=unpaged,
        sort=sort,
        deleted=parsed.deleted,
        genre=parsed.genres or None,
        tag=parsed.tags or None,
        author=parsed.authors or None,
        languages=parsed.languages or None,
        normalized_read_statuses=parsed.read_statuses,
        any_of_branches=parsed.any_of_branches or None,
    )


_MAX_BATCH_STATUS_ITEMS = 100


class BatchStatusItemDto(TypedDict):
    id: int
    title: str
    language: str


class BatchStatusRequestDto(TypedDict):
    items: list[BatchStatusItemDto]


class BatchStatusEntryDto(TypedDict):
    fileStatus: str
    downloadStatus: str | None
    downloaded: int | None
    failed: int
    total: int | None
    progress: float


class BatchStatusResponseDto(TypedDict):
    permissions: list[str]
    statuses: dict[str, BatchStatusEntryDto]


@router.post("/status", response_model=BatchStatusResponseDto)
async def post_series_status(
    body: BatchStatusRequestDto,
    user: Annotated[AuthUser, Depends(get_current_user)],
) -> BatchStatusResponseDto:
    """check local library and download queue status for a batch of galleries without upstream calls"""
    items = body["items"]
    if len(items) > _MAX_BATCH_STATUS_ITEMS:
        raise HTTPException(status_code=400, detail=f"Too many items (max {_MAX_BATCH_STATUS_ITEMS})")

    pool = DownloadPool()
    statuses: dict[str, BatchStatusEntryDto] = {}
    for item in items:
        gallery_id = item["id"]
        if isinstance(gallery_id, bool) or gallery_id <= 0:
            raise HTTPException(status_code=400, detail="Each item id must be a positive integer")

        raw_title = str(item.get("title") or "")
        language = str(item.get("language") or "english").strip().lower() or "english"
        parsed_title = clean_and_parse_title(raw_title)

        try:
            if await GalleryScanner.get_chapter_file(gallery_id) is not None:
                file_status_value = FileStatus.CONVERTED.value
            else:
                file_status = await check_file_status(
                    gallery_id=gallery_id,
                    gallery_title=parsed_title,
                    gallery_language=language,
                )
                file_status_value = file_status.value
        except ValueError:
            file_status_value = FileStatus.NOT_FOUND.value

        download_status: str | None = None
        downloaded: int | None = None
        failed = 0
        total: int | None = None
        progress = 100.0 if file_status_value in (FileStatus.CONVERTED.value, FileStatus.COMPLETED.value) else 0.0

        progress_ctx = await pool.get_progress(gallery_id)
        if progress_ctx is not None:
            async with progress_ctx.context_lock() as p:
                download_status = "partial" if p.status == DownloadStatus.MISSING else p.status.value
                downloaded = p.downloaded_images
                failed = p.failed_images
                total = p.total_images
                progress = p.progress_percentage

        statuses[str(gallery_id)] = {
            "fileStatus": file_status_value,
            "downloadStatus": download_status,
            "downloaded": downloaded,
            "failed": failed,
            "total": total,
            "progress": progress,
        }

    return {
        "permissions": sorted(perm.value for perm in user.permissions),
        "statuses": statuses,
    }


@router.get("/{series_id}", response_model=None)
async def get_series_by_id(
    series_id: str,
    request: Request,
    user_id: Annotated[str, Depends(get_current_user_id)],
) -> SeriesDto | HTMLResponse:
    """fetch metadata for a single gallery dynamically"""
    _client = NhentaiClientWithCache()

    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    gallery = await _client.get_gallery(gallery_id)
    accept = request.headers.get("accept", "")
    if not gallery:
        cbz_file = await GalleryScanner.get_chapter_file(gallery_id)
        if cbz_file is None:
            raise HTTPException(status_code=404, detail="Series not found")
        info = await _read_cbz_info_safe(cbz_file)
        if "text/html" in accept:
            return HTMLResponse(content=render_local_html_page(cbz_file, info, series_id))
        file_mtime_iso = await asyncio.to_thread(_format_mtime_iso, cbz_file.path)
        dto = cbz_to_series_dto(cbz_file, info, file_mtime_iso=file_mtime_iso)
        return apply_read_progress_to_series(dto, await get_read_progress(str(gallery_id), user_id=user_id))

    if "text/html" in accept:
        return HTMLResponse(content=render_html_page(gallery, series_id))

    dto = gallery_to_series_dto(gallery)
    return apply_read_progress_to_series(dto, await get_read_progress(str(gallery_id), user_id=user_id))


@router.get("/{series_id}/html", response_class=HTMLResponse)
async def get_series_html(series_id: str, request: Request):
    _client = NhentaiClientWithCache()

    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    gallery = await _client.get_gallery(gallery_id)
    if not gallery:
        cbz_file = await GalleryScanner.get_chapter_file(gallery_id)
        if cbz_file is None:
            raise HTTPException(status_code=404, detail="Series not found")
        info = await _read_cbz_info_safe(cbz_file)
        return HTMLResponse(content=render_local_html_page(cbz_file, info, series_id))

    return HTMLResponse(content=render_html_page(gallery, series_id))


@router.get("/{series_id}/thumbnail")
async def get_series_thumbnail(series_id: str):
    """stream the cover image from nHentai CDN dynamically"""
    _client = NhentaiClientWithCache()

    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    # check if CBZ exists and serve its thumbnail
    cbz_file = await GalleryScanner.get_chapter_file(gallery_id)
    if cbz_file:
        try:
            thumb_path = await cbz_file.get_thumbnail()
            if await asyncio.to_thread(thumb_path.exists):
                logger.info("serving thumbnail of series %s from local CBZ", series_id)
                thumb_ext = thumb_path.suffix.lower().lstrip(".")
                thumb_mime = "image/jpeg" if thumb_ext in ("jpg", "jpeg") else f"image/{thumb_ext}"

                def stream_thumbnail():
                    with thumb_path.open("rb") as f:
                        while True:
                            chunk = f.read(8192)
                            if not chunk:
                                break
                            yield chunk

                return StreamingResponse(stream_thumbnail(), media_type=thumb_mime)
        except Exception as e:
            logger.error("failed to read thumbnail from CBZ: %s", e)

    # resolve cover path without making a full get_gallery call if possible
    cover_path = await _client.get_cover_path(gallery_id)
    if not cover_path:
        gallery = await _client.get_gallery(gallery_id)
        if not gallery:
            raise HTTPException(status_code=404, detail="Series not found")

        cover = gallery.get("cover", {})
        cover_path = cover.get("path", "cover.jpg")

    ext = cover_path.split(".")[-1].lower()

    stream = _client.get_thumbnail_image_cache(series_id, cover_path)
    mime = f"image/{ext}"
    if ext == "jpg":
        mime = "image/jpeg"

    return StreamingResponse(stream, media_type=mime)


@router.get("/{series_id}/books")
async def get_series_books(
    series_id: str,
    user_id: Annotated[str, Depends(get_current_user_id)],
    unpaged: bool = True,
    media_status: MediaStatus = MediaStatus.READY,
    deleted: bool = False,
) -> PageWrapperDto[BookDto]:
    """hallucinate the single Book layer required by Komga clients"""
    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    book_dto = await build_single_book_dto(gallery_id, media_status=media_status, user_id=user_id)
    if book_dto is None:
        raise HTTPException(status_code=404, detail="Series not found")

    page_size = 1 if unpaged else 20
    return PageWrapperDto[BookDto](
        content=[book_dto],
        empty=False,
        first=True,
        last=True,
        number=0,
        numberOfElements=1,
        size=page_size,
        totalElements=1,
        totalPages=1,
        pageable=_make_pageable(0, page_size, paged=not unpaged),
        sort=EMPTY_SORT,
    )


def render_local_html_page(cbz: GalleryCbzFile, info: ComicInfoDict, series_id: str) -> str:
    title = info.get("series") or info.get("title") or str(cbz.id)
    artists = info.get("penciller") or "Unknown"
    groups = info.get("writer") or "None"
    languages = info.get("language") or "Unknown"
    categories = ", ".join(info.get("genre", [])) or "None"
    pages = info.get("page_count") or 0
    return _build_html_page(
        series_id=series_id,
        title=title,
        artists=artists,
        groups=groups,
        categories=categories,
        languages=languages,
        pages=pages,
    )


def render_html_page(gallery: GalleryDetailResponse, series_id: str) -> str:
    parsed_data = _parser(gallery)
    title = parsed_data["raw_title"]
    pages = gallery.get("num_pages", 0)

    tags_list = gallery.get("tags", [])
    artists = ", ".join([t["name"] for t in tags_list if t.get("type") == "artist"]) or "Unknown"
    groups = ", ".join([t["name"] for t in tags_list if t.get("type") == "group"]) or "None"
    languages = ", ".join([t["name"] for t in tags_list if t.get("type") == "language"]) or "English"
    categories = ", ".join([t["name"] for t in tags_list if t.get("type") == "category"]) or "None"
    return _build_html_page(
        series_id=series_id,
        title=title,
        artists=artists,
        groups=groups,
        categories=categories,
        languages=languages,
        pages=pages,
    )


def _build_html_page(
    *,
    series_id: str,
    title: str,
    artists: str,
    groups: str,
    categories: str,
    languages: str,
    pages: int,
) -> str:

    safe_title = escape(title)
    safe_series_id = escape(series_id, quote=True)
    safe_series_id_js = json.dumps(series_id)
    safe_artists = escape(artists)
    safe_groups = escape(groups)
    safe_languages = escape(languages)
    safe_categories = escape(categories)
    safe_pages = escape(str(pages))

    html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{safe_title}</title>
<style>
  :root {{
    --bg-color: #ffffff;
    --text-color: #333333;
    --card-bg: #f5f5f5;
    --border-color: #cccccc;
    --accent-color: #0066cc;
    --danger-color: #cc0000;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --bg-color: #121212;
      --text-color: #e0e0e0;
      --card-bg: #1e1e1e;
      --border-color: #333333;
      --accent-color: #3700b3;
      --danger-color: #cf6679;
    }}
  }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background-color: var(--bg-color);
    color: var(--text-color);
    margin: 0;
    padding: 20px;
    display: flex;
    justify-content: center;
  }}
  .container {{
    max-width: 600px;
    width: 100%;
    background-color: var(--card-bg);
    border: 1px solid var(--border-color);
    border-radius: 8px;
    padding: 20px;
    box-sizing: border-box;
  }}
  .header {{
    display: flex;
    gap: 20px;
    margin-bottom: 20px;
  }}
  .cover {{
    width: 150px;
    height: auto;
    border-radius: 4px;
    border: 1px solid var(--border-color);
  }}
  .details {{
    flex: 1;
  }}
  h1 {{
    font-size: 1.3rem;
    margin-top: 0;
    margin-bottom: 10px;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    margin-bottom: 20px;
  }}
  th, td {{
    padding: 8px;
    text-align: left;
    border-bottom: 1px solid var(--border-color);
    font-size: 0.9rem;
  }}
  th {{
    width: 100px;
    font-weight: 600;
  }}
  .actions {{
    display: flex;
    gap: 10px;
    margin-top: 20px;
    flex-wrap: wrap;
  }}
  button {{
    padding: 10px 20px;
    font-size: 1rem;
    border-radius: 4px;
    border: none;
    cursor: pointer;
    font-weight: bold;
  }}
  .btn-primary {{
    background-color: var(--accent-color);
    color: white;
  }}
  .btn-danger {{
    background-color: var(--danger-color);
    color: white;
  }}
  .progress-container {{
    margin-top: 20px;
    display: none;
  }}
  .progress-bar {{
    width: 100%;
    background-color: var(--border-color);
    height: 20px;
    border-radius: 10px;
    overflow: hidden;
    margin-bottom: 5px;
  }}
  .progress-fill {{
    background-color: var(--accent-color);
    height: 100%;
    width: 0%;
    transition: width 0.3s ease;
  }}
  .status-text {{
    font-weight: bold;
    margin-bottom: 5px;
  }}
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <img class="cover" src="/api/v1/series/{safe_series_id}/thumbnail" alt="Cover">
    <div class="details">
      <h1>{safe_title}</h1>
      <table>
        <tr><th>ID</th><td>{safe_series_id}</td></tr>
        <tr><th>Artist</th><td>{safe_artists}</td></tr>
        <tr><th>Group</th><td>{safe_groups}</td></tr>
        <tr><th>Category</th><td>{safe_categories}</td></tr>
        <tr><th>Languages</th><td>{safe_languages}</td></tr>
        <tr><th>Pages</th><td>{safe_pages}</td></tr>
        <tr><th>Status</th><td id="status-val">Loading...</td></tr>
      </table>
    </div>
  </div>

  <div id="progress-sec" class="progress-container">
    <div class="status-text">Download Progress:</div>
    <div class="progress-bar">
      <div id="progress-fill" class="progress-fill"></div>
    </div>
    <div id="progress-text" style="font-size: 0.9rem;"></div>
  </div>

  <div class="actions">
    <button id="btn-download" class="btn-primary" onclick="performAction('download')" style="display:none;">Download</button>
    <button id="btn-delete" class="btn-danger" onclick="performAction('delete')" style="display:none;">Delete</button>
    <button id="btn-redownload" class="btn-primary" onclick="performAction('redownload')" style="display:none; background-color: gray;">Redownload</button>
    <button id="btn-refresh" class="btn-primary" onclick="performAction('refresh')" style="background-color: #2e7d32;">Refresh Metadata</button>
  </div>
</div>

<script>
  const seriesId = {safe_series_id_js};
  let pollTimer = null;
  let lastStatus = null;

  function isActiveStatus(status) {{
    return status === "downloading" || status === "pending";
  }}

  function stopPolling() {{
    if (pollTimer !== null) {{
      clearInterval(pollTimer);
      pollTimer = null;
    }}
  }}

  function startPolling() {{
    if (document.hidden || pollTimer !== null) return;
    pollTimer = setInterval(updateStatus, 2000);
  }}
  
  async function updateStatus() {{
    try {{
      const res = await fetch(`/api/v1/series/${{seriesId}}/download-status`);
      if (!res.ok) return;
      const data = await res.json();
      lastStatus = data.status;
      
      const statusEl = document.getElementById("status-val");
      const progressContainer = document.getElementById("progress-sec");
      const progressFill = document.getElementById("progress-fill");
      const progressText = document.getElementById("progress-text");
      
      statusEl.textContent = data.status.toUpperCase();
      
      if (data.status === "downloading" || data.status === "pending" || data.status === "partial") {{
        progressContainer.style.display = "block";
        progressFill.style.width = data.progress + "%";
        progressText.textContent = data.downloaded + " / " + data.total + " (" + Math.round(data.progress) + "%)";
      }} else {{
        progressContainer.style.display = "none";
      }}
      
      const btnDownload = document.getElementById("btn-download");
      const btnDelete = document.getElementById("btn-delete");
      const btnRedownload = document.getElementById("btn-redownload");
      
      if (data.status === "completed") {{
        btnDownload.style.display = "none";
        btnDelete.style.display = "inline-block";
        btnDelete.textContent = "Delete";
        btnDelete.dataset.action = "delete";
        btnRedownload.style.display = "inline-block";
      }} else if (data.status === "downloading" || data.status === "pending") {{
        btnDownload.style.display = "none";
        btnDelete.style.display = "inline-block";
        btnDelete.textContent = "Cancel";
        btnDelete.dataset.action = "cancel";
        btnRedownload.style.display = "none";
      }} else if (data.status === "partial") {{
        btnDownload.style.display = "inline-block";
        btnDownload.textContent = "Resume Download";
        btnDelete.style.display = "inline-block";
        btnDelete.textContent = "Delete";
        btnDelete.dataset.action = "delete";
        btnRedownload.style.display = "inline-block";
      }} else {{
        btnDownload.style.display = "inline-block";
        btnDownload.textContent = "Download";
        btnDelete.style.display = "none";
        btnDelete.dataset.action = "delete";
        btnRedownload.style.display = "none";
      }}

      if (isActiveStatus(data.status) && !document.hidden) {{
        startPolling();
      }} else {{
        stopPolling();
      }}
    }} catch (e) {{
      console.error(e);
      stopPolling();
    }}
  }}

  async function performAction(action) {{
    if (action === "delete") {{
      const btnDelete = document.getElementById("btn-delete");
      if (btnDelete && btnDelete.dataset.action === "cancel") {{
        action = "cancel";
      }}
    }}
    const url = action === "cancel"
      ? `/api/v1/downloads/${{seriesId}}/cancel`
      : `/api/v1/series/${{seriesId}}/` + action;
    try {{
      const res = await fetch(url, {{ method: "POST" }});
      if (res.ok) {{
        await updateStatus();
      }} else {{
        alert("Action failed: " + await res.text());
      }}
    }} catch (e) {{
      alert("Error: " + e);
    }}
  }}

  document.addEventListener("visibilitychange", () => {{
    if (document.hidden) {{
      stopPolling();
    }} else if (isActiveStatus(lastStatus)) {{
      updateStatus();
    }}
  }});
  window.addEventListener("pagehide", stopPolling);
  window.onload = updateStatus;
</script>
</body>
</html>
"""  # noqa: E501, W293
    return html


@router.get("/{series_id}/download-status")
async def get_download_status(series_id: str):
    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    pool = DownloadPool()
    progress_ctx = await pool.get_progress(gallery_id)
    if progress_ctx:
        async with progress_ctx.context_lock() as p:
            status = "partial" if p.status == DownloadStatus.MISSING else p.status.value
            return {
                "status": status,
                "downloaded": p.downloaded_images,
                "failed": p.failed_images,
                "total": p.total_images,
                "progress": p.progress_percentage,
            }

    _client = NhentaiClientWithCache()
    gallery = await _client.get_gallery(gallery_id)
    if not gallery:
        raise HTTPException(status_code=404, detail="Series not found")

    try:
        file_status = await check_file_status_gallery(gallery)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    total_pages = len(gallery.get("pages", []))

    if file_status in (FileStatus.CONVERTED, FileStatus.COMPLETED):
        return {
            "status": "completed",
            "downloaded": total_pages,
            "failed": 0,
            "total": total_pages,
            "progress": 100.0,
        }
    elif file_status == FileStatus.MISSING:
        raw_title = (
            gallery["title"].get("english") or gallery["title"].get("japanese") or gallery["title"].get("pretty") or ""
        )
        gallery_title = clean_and_parse_title(raw_title)
        languages = [
            t["name"] for t in gallery.get("tags", []) if t.get("type") == "language" and t.get("name") != "translated"
        ]
        gallery_language = languages[0] if languages else "english"

        gallery_path = await make_gallery_path(gallery_title=gallery_title, gallery_language=gallery_language)
        img_dir = gallery_path / str(gallery_id)
        downloaded = 0
        if img_dir.exists() and img_dir.is_dir():
            for entry in img_dir.iterdir():
                if entry.is_file() and entry.suffix.lower().lstrip(".") in SUPPORTED_IMAGE_TYPES:
                    downloaded += 1
        return {
            "status": "partial",
            "downloaded": downloaded,
            "failed": 0,
            "total": total_pages,
            "progress": (downloaded / total_pages * 100.0) if total_pages > 0 else 0.0,
        }
    else:
        return {
            "status": "not_downloaded",
            "downloaded": 0,
            "failed": 0,
            "total": total_pages,
            "progress": 0.0,
        }


def _remove_cbz_artifacts(gallery_id: int, cbz_path: Path, info_file: Path) -> None:
    if cbz_path.exists():
        cbz_path.unlink()
    if info_file.exists():
        info_file.unlink()
    thumb_dir = Path(Config.cache_path) / "thumbnails"
    for thumb in thumb_dir.glob(f"{gallery_id}.*"):
        thumb.unlink()


def _remove_dir_if_exists(target_dir: Path) -> None:
    if target_dir.exists() and target_dir.is_dir():
        shutil.rmtree(target_dir)


@router.post("/{series_id}/download", dependencies=[Depends(require_permission(Permission.DOWNLOAD))])
async def start_download(series_id: str):
    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    _client = NhentaiClientWithCache()
    gallery = await _client.get_gallery(gallery_id)
    if not gallery:
        raise HTTPException(status_code=404, detail="Series not found")

    pool = DownloadPool()
    result = await pool.add(gallery)
    if result == "no_pages":
        raise HTTPException(status_code=422, detail="Gallery has no pages metadata")
    if result == "no_images":
        raise HTTPException(status_code=422, detail="No supported image files found for gallery")
    if result == "unsupported_language":
        raise HTTPException(status_code=400, detail="Unsupported gallery language")
    if result == "cancelled":
        raise HTTPException(status_code=409, detail="Download cancelled")

    messages = {
        "started": "download started",
        "converted": "gallery converted to CBZ",
        "already_downloading": "download already in progress",
        "already_downloaded": "gallery already downloaded",
    }
    return {"status": result, "message": messages.get(result, result)}


@router.post("/{series_id}/delete", dependencies=[Depends(require_permission(Permission.DELETE))])
async def delete_series(series_id: str):
    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    pool = DownloadPool()
    await pool.cancel(gallery_id, wait=True)

    cbz_file = await GalleryScanner.get_chapter_file(gallery_id)
    if cbz_file:
        try:
            await asyncio.to_thread(_remove_cbz_artifacts, gallery_id, cbz_file.path, cbz_file._info_file)
        except Exception as e:
            logger.error("failed to delete CBZ file: %s", e)

    _client = NhentaiClientWithCache()
    gallery = await _client.get_gallery(gallery_id)
    if gallery:
        raw_title = (
            gallery["title"].get("english") or gallery["title"].get("japanese") or gallery["title"].get("pretty") or ""
        )
        gallery_title = clean_and_parse_title(raw_title)
        languages = [
            t["name"] for t in gallery.get("tags", []) if t.get("type") == "language" and t.get("name") != "translated"
        ]
        gallery_language = languages[0] if languages else "english"

        try:
            gallery_path = await make_gallery_path(gallery_title=gallery_title, gallery_language=gallery_language)
            img_dir = gallery_path / str(gallery_id)
            await asyncio.to_thread(_remove_dir_if_exists, img_dir)
        except ValueError as e:
            logger.warning("skipping raw directory cleanup for gallery %d: %s", gallery_id, e)
        except Exception as e:
            logger.error("failed to delete raw directory: %s", e)

    cache_dir = Path(Config.cache_path) / "galleries" / str(gallery_id)
    try:
        await asyncio.to_thread(_remove_dir_if_exists, cache_dir)
    except Exception as e:
        logger.error("failed to delete cache directory: %s", e)

    GalleryScanner.clear_gallery_dirs()
    return {"message": "deleted"}


@router.post(
    "/{series_id}/redownload",
    dependencies=[
        Depends(require_permission(Permission.DELETE)),
        Depends(require_permission(Permission.DOWNLOAD)),
    ],
)
async def redownload_series(series_id: str):
    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    await delete_series(series_id)
    return await start_download(series_id)


@router.post("/{series_id}/refresh", dependencies=[Depends(require_permission(Permission.DOWNLOAD))])
async def refresh_series_metadata(series_id: str):
    """bypass metadata cache, refresh SQLite, and rewrite ComicInfo.xml for a local CBZ if present"""
    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    pool = DownloadPool()
    async with pool.reserve(gallery_id) as reserved:
        if not reserved:
            raise HTTPException(status_code=409, detail="Cannot refresh metadata while download/save is active")

        _client = NhentaiClientWithCache()
        gallery = await _client.get_gallery(gallery_id, bypass_cache=True)
        if not gallery:
            raise HTTPException(status_code=404, detail="Series not found")

        cbz_updated = False
        cbz_file = await GalleryScanner.get_chapter_file(gallery_id)
        if cbz_file is not None:
            try:
                await asyncio.to_thread(rewrite_cbz_comic_info, cbz_file.path, gallery, cbz_file._info_file)
                cbz_file.invalidate_info_cache()
                await cbz_file.get_info()
                cbz_updated = True
            except Exception as e:
                logger.error("failed to rewrite ComicInfo.xml for gallery %d: %s", gallery_id, e)
                raise HTTPException(status_code=500, detail=f"Failed to update local CBZ metadata: {e}") from e

        return {
            "status": "refreshed",
            "seriesId": series_id,
            "tagsCount": len(gallery.get("tags", [])),
            "cbzUpdated": cbz_updated,
            "series": gallery_to_series_dto(gallery),
        }


@router.get("/{series_id}/suggestions")
async def get_series_suggestions(
    series_id: str,
    tier: str = "all",
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
):
    """list community tag-change proposals from nHentai API v2"""
    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    if tier not in VALID_SUGGESTION_TIERS:
        raise HTTPException(status_code=400, detail=f"Unsupported tier: {tier}")

    _client = NhentaiClientWithCache()
    data = await _client.get_gallery_suggestions(int(series_id), tier=tier, limit=limit)
    if data is None:
        raise HTTPException(status_code=502, detail="Failed to fetch suggestions from upstream")
    return data
