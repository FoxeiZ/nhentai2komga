from __future__ import annotations

import asyncio
import re
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, NotRequired, TypedDict

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse

from .._types.komga import (
    BookDto,
    PageWrapperDto,
    SeriesDto,
    SeriesSearchDto,
    Sort,
)
from ..client.nhentai import NhentaiClientWithCache, UpstreamUnavailableError
from ..config import Config
from ..downloader import DownloadPool
from ..enums import FileStatus, Permission
from ..manga import (
    SUPPORTED_IMAGE_TYPES,
    SUPPORTED_LANGUAGES,
    GalleryScanner,
    SeriesMatchResult,
    check_file_status_gallery,
    clean_and_parse_title,
    make_gallery_path,
    rewrite_cbz_comic_info,
)
from ..utils.auth import AuthUser, get_current_user, get_current_user_id, require_permission
from ..utils.cache import MetadataCacheManager
from ..utils.komga_link import KomgaLinkResolver
from ..utils.library_state import (
    apply_read_progress_to_series,
    get_read_progress,
    get_read_progress_map,
    list_read_progress,
)
from ..utils.logger import get_logger
from ..utils.series_search import ParsedSeriesSearch, parse_series_search
from ..utils.xml import LANGUAGE_ISO_MAP
from ._common import (
    EMPTY_SORT,
    open_cdn_streaming_response,
    parse_series_id,
)
from ._common import (
    make_pageable as _make_pageable,
)
from ._common import (
    paginate_items as _paginate_series_dtos,
)
from .series_dto import (
    OFFLINE_COLLECTION_ID,
    OFFLINE_COLLECTION_NAME,
    UNKNOWN_RELEASE_DATE,
    UNKNOWN_TIMESTAMP_ISO,
    VALID_READ_STATUSES,
    VALID_SORT_VALUES,
    VIRTUAL_LIBRARY_ID,
    WHITELISTED_TAGS_FILTER,
    MediaStatus,
    build_single_book_dto,
    cbz_to_book_dto,
    cbz_to_series_dto,
    gallery_to_book_dto,
    gallery_to_series_dto,
    list_item_to_series_dto,
)
from .series_dto import (
    enrich_list_dto_from_cbz as _enrich_list_dto_from_cbz,
)
from .series_dto import (
    format_mtime_iso as _format_mtime_iso,
)
from .series_dto import (
    parse_gallery as _parser,
)
from .series_dto import (
    parse_library_filters as _parse_library_filters,
)
from .series_dto import (
    read_cbz_info_safe as _read_cbz_info_safe,
)
from .series_html import (
    render_html_page,
    render_local_html_page,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

__all__ = [
    "EMPTY_SORT",
    "OFFLINE_COLLECTION_ID",
    "OFFLINE_COLLECTION_NAME",
    "UNKNOWN_RELEASE_DATE",
    "UNKNOWN_TIMESTAMP_ISO",
    "VALID_READ_STATUSES",
    "VALID_SORT_VALUES",
    "VIRTUAL_LIBRARY_ID",
    "WHITELISTED_TAGS_FILTER",
    "MediaStatus",
    "_parser",
    "build_single_book_dto",
    "cbz_to_book_dto",
    "cbz_to_series_dto",
    "delete_series",
    "gallery_to_book_dto",
    "gallery_to_series_dto",
    "list_item_to_series_dto",
    "render_html_page",
    "render_local_html_page",
    "router",
]

logger = get_logger(__name__)

router = APIRouter(
    prefix="/series",
    tags=["series"],
)

VALID_SUGGESTION_TIERS = ("all", "trending", "active", "declined", "hidden", "mine", "history")
TAGS_PARSE_REGEX = rf"({'|'.join(WHITELISTED_TAGS_FILTER)}):\s*(\S+(?: (?!{':|'.join(WHITELISTED_TAGS_FILTER)}:)\S+)*)"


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
        if not (book_id.isascii() and book_id.isdigit()):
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
    komgaUrl: str | None
    seriesMatch: SeriesMatchResult | None
    otherLanguageIds: dict[str, int]
    error: NotRequired[str | None]
    updatedAt: NotRequired[float | None]


class BatchStatusResponseDto(TypedDict):
    permissions: list[str]
    komgaEnabled: bool
    statuses: dict[str, BatchStatusEntryDto]


class KomgaUrlResponseDto(TypedDict):
    enabled: bool
    url: str | None


async def _resolve_komga_url_for_local(gallery_id: int) -> str | None:
    if not Config.komga_enabled:
        return None
    cbz_file = await GalleryScanner.get_chapter_file(gallery_id)
    if cbz_file is None:
        return None
    info = await _read_cbz_info_safe(cbz_file)
    title = info.get("series") or info.get("title") or None
    return await KomgaLinkResolver.get_instance().resolve_series_url(
        gallery_id,
        title=title,
        file_path=cbz_file.path,
    )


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
    resolver = KomgaLinkResolver.get_instance()
    komga_enabled = Config.komga_enabled
    statuses: dict[str, BatchStatusEntryDto] = {}
    for item in items:
        gallery_id = item["id"]
        if isinstance(gallery_id, bool) or gallery_id <= 0:
            raise HTTPException(status_code=400, detail="Each item id must be a positive integer")

        raw_title = str(item.get("title") or "")
        language = str(item.get("language") or "english").strip().lower() or "english"
        parsed_title = clean_and_parse_title(raw_title)

        file_status, series_match, other_language_ids = await GalleryScanner.resolve_status_and_series_match(
            gallery_id=gallery_id,
            gallery_title=parsed_title,
            gallery_language=language,
        )
        file_status_value = file_status.value

        komga_url = (
            resolver.get_cached_series_url(gallery_id)
            if komga_enabled and file_status_value in (FileStatus.CONVERTED.value, FileStatus.COMPLETED.value)
            else None
        )

        if file_status_value not in (FileStatus.NOT_FOUND.value, FileStatus.IN_DIFF_LANG.value):
            series_match = None

        entry: BatchStatusEntryDto = {
            "fileStatus": file_status_value,
            "downloadStatus": None,
            "downloaded": None,
            "failed": 0,
            "total": None,
            "progress": 100.0 if file_status_value in (FileStatus.CONVERTED.value, FileStatus.COMPLETED.value) else 0.0,
            "komgaUrl": komga_url,
            "seriesMatch": series_match,
            "otherLanguageIds": other_language_ids,
        }

        latest = await pool.get_latest_status(gallery_id)
        if latest is not None:
            if latest["active"]:
                entry["downloadStatus"] = latest["status"]
                entry["downloaded"] = latest["downloadedImages"]
                entry["failed"] = latest["failedImages"]
                entry["total"] = latest["totalImages"]
                entry["progress"] = round(latest["progressPercentage"], 2)
                entry["error"] = latest["error"]
                entry["updatedAt"] = latest["updatedAt"]
            elif latest["status"] in ("failed", "cancelled") and file_status_value not in (
                FileStatus.CONVERTED.value,
                FileStatus.COMPLETED.value,
            ):
                entry["downloadStatus"] = latest["status"]
                entry["failed"] = latest["failedImages"]
                entry["error"] = latest["error"]
                entry["updatedAt"] = latest["updatedAt"]

        statuses[str(gallery_id)] = entry

    return {
        "permissions": sorted(perm.value for perm in user.permissions),
        "komgaEnabled": komga_enabled,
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

    gallery_id = parse_series_id(series_id)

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

    gallery_id = parse_series_id(series_id)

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

    gallery_id = parse_series_id(series_id)

    # check if CBZ exists and serve its thumbnail
    cbz_file = await GalleryScanner.get_chapter_file(gallery_id)
    if cbz_file is not None:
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

    return await open_cdn_streaming_response(stream, media_type=mime)


@router.get("/{series_id}/books")
async def get_series_books(
    series_id: str,
    user_id: Annotated[str, Depends(get_current_user_id)],
    unpaged: bool = True,
    media_status: MediaStatus = MediaStatus.READY,
    deleted: bool = False,
) -> PageWrapperDto[BookDto]:
    """hallucinate the single Book layer required by Komga clients"""
    gallery_id = parse_series_id(series_id)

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


@router.get("/{series_id}/komga-url", response_model=KomgaUrlResponseDto)
async def get_series_komga_url(series_id: str) -> KomgaUrlResponseDto:
    gallery_id = parse_series_id(series_id)
    if not Config.komga_enabled:
        return {"enabled": False, "url": None}
    url = await _resolve_komga_url_for_local(gallery_id)
    return {"enabled": True, "url": url}


@router.get("/{series_id}/open-komga", response_class=RedirectResponse)
async def open_series_in_komga(series_id: str) -> RedirectResponse:
    gallery_id = parse_series_id(series_id)
    url = await _resolve_komga_url_for_local(gallery_id)
    if not url:
        raise HTTPException(status_code=404, detail="Series not found in standalone Komga")
    return RedirectResponse(url=url, status_code=302)


def _count_downloaded_images(img_dir: Path) -> int:
    if not img_dir.exists() or not img_dir.is_dir():
        return 0
    count = 0
    for entry in img_dir.iterdir():
        if entry.is_file() and entry.suffix.lower().lstrip(".") in SUPPORTED_IMAGE_TYPES:
            count += 1
    return count


def _queue_item_to_download_status_payload(
    item_status: str,
    downloaded: int,
    failed: int,
    total: int,
    progress: float,
    error: str | None,
    updated_at: float,
) -> dict[str, object]:
    return {
        "status": item_status,
        "downloaded": downloaded,
        "failed": failed,
        "total": total,
        "progress": round(progress, 2),
        "error": error,
        "updatedAt": updated_at,
        "komgaUrl": None,
    }


@router.get("/{series_id}/download-status")
async def get_download_status(series_id: str):
    gallery_id = parse_series_id(series_id)

    latest = await DownloadPool().get_latest_status(gallery_id)
    if latest is not None and latest["active"]:
        return _queue_item_to_download_status_payload(
            latest["status"],
            latest["downloadedImages"],
            latest["failedImages"],
            latest["totalImages"],
            latest["progressPercentage"],
            latest["error"],
            latest["updatedAt"],
        )

    cbz_file = await GalleryScanner.get_chapter_file(gallery_id)
    if cbz_file is not None:
        total_pages = await cbz_file.get_page_count()
        komga_url = await _resolve_komga_url_for_local(gallery_id)
        return {
            "status": "completed",
            "downloaded": total_pages,
            "failed": 0,
            "total": total_pages,
            "progress": 100.0,
            "komgaUrl": komga_url,
        }

    if latest is not None and latest["status"] in ("failed", "cancelled"):
        return _queue_item_to_download_status_payload(
            latest["status"],
            latest["downloadedImages"],
            latest["failedImages"],
            latest["totalImages"],
            latest["progressPercentage"],
            latest["error"],
            latest["updatedAt"],
        )

    _client = NhentaiClientWithCache()
    gallery = await _client.get_gallery(gallery_id)
    if not gallery:
        raise HTTPException(status_code=404, detail="Series not found")

    try:
        file_status = await check_file_status_gallery(gallery)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    pages = gallery.get("pages", [])
    total_pages = len(pages) if pages else int(gallery.get("num_pages") or 0)

    if file_status in (FileStatus.CONVERTED, FileStatus.COMPLETED):
        komga_url = await _resolve_komga_url_for_local(gallery_id)
        return {
            "status": "completed",
            "downloaded": total_pages,
            "failed": 0,
            "total": total_pages,
            "progress": 100.0,
            "komgaUrl": komga_url,
        }
    if file_status == FileStatus.MISSING:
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
        downloaded = await asyncio.to_thread(_count_downloaded_images, img_dir)
        return {
            "status": "partial",
            "downloaded": downloaded,
            "failed": 0,
            "total": total_pages,
            "progress": round((downloaded / total_pages * 100.0), 2) if total_pages > 0 else 0.0,
            "komgaUrl": None,
        }
    return {
        "status": "not_downloaded",
        "downloaded": 0,
        "failed": 0,
        "total": total_pages,
        "progress": 0.0,
        "komgaUrl": None,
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


def _build_start_download_response(result: str) -> dict[str, str]:
    if result == "no_pages":
        raise HTTPException(status_code=422, detail="Gallery has no pages metadata")
    if result == "no_images":
        raise HTTPException(status_code=422, detail="No supported image files found for gallery")
    if result == "unsupported_language":
        raise HTTPException(status_code=400, detail="Unsupported gallery language")
    if result == "already_downloading":
        raise HTTPException(status_code=409, detail="Download is already active for this series")
    if result == "cancelled":
        raise HTTPException(status_code=409, detail="Download cancelled")
    if result == "queue_full":
        raise HTTPException(status_code=429, detail="Download queue is full")

    messages = {
        "started": "download started",
        "converted": "gallery converted to CBZ",
        "converting": "gallery conversion started",
        "already_downloaded": "gallery already downloaded",
    }
    return {"status": result, "message": messages.get(result, result)}


@asynccontextmanager
async def _hold_cancelled_reservation(
    pool: DownloadPool,
    gallery_id: int,
    attempts: int = 3,
) -> AsyncGenerator[bool, None]:
    # retry cancel then reserve in case a concurrent add slips into the gap
    for _ in range(attempts):
        await pool.cancel(gallery_id, wait=True)
        async with pool.reserve(gallery_id) as reserved:
            if reserved:
                yield True
                return
    yield False


async def _delete_series_artifacts(gallery_id: int) -> None:
    errors: list[str] = []
    affected_dirs: set[tuple[str, str]] = set()

    cbz_file = await GalleryScanner.get_chapter_file(gallery_id)
    if cbz_file is not None:
        cbz_dir = cbz_file.path.parent
        affected_dirs.add((cbz_dir.parent.name.lower(), cbz_dir.name))
        try:
            await asyncio.to_thread(_remove_cbz_artifacts, gallery_id, cbz_file.path, cbz_file._info_file)
        except Exception as e:
            logger.error("failed to delete CBZ file: %s", e)
            errors.append(f"cbz: {e}")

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
            affected_dirs.add((gallery_path.parent.name.lower(), gallery_path.name))
            img_dir = gallery_path / str(gallery_id)
            await asyncio.to_thread(_remove_dir_if_exists, img_dir)
        except ValueError as e:
            logger.warning("skipping raw directory cleanup for gallery %d: %s", gallery_id, e)
        except Exception as e:
            logger.error("failed to delete raw directory: %s", e)
            errors.append(f"raw_dir: {e}")

    cache_dir = Path(Config.cache_path) / "galleries" / str(gallery_id)
    try:
        await asyncio.to_thread(_remove_dir_if_exists, cache_dir)
    except Exception as e:
        logger.error("failed to delete cache directory: %s", e)
        errors.append(f"cache_dir: {e}")

    if GalleryScanner._gallery_dirs:
        for lang, dir_name in sorted(affected_dirs):
            if lang in SUPPORTED_LANGUAGES:
                await GalleryScanner.scan_gallery_dir(lang, dir_name)
    KomgaLinkResolver.get_instance().invalidate(gallery_id)

    if errors:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to delete series artifacts: {'; '.join(errors)}",
        )


@router.post("/{series_id}/download", dependencies=[Depends(require_permission(Permission.DOWNLOAD))])
async def start_download(series_id: str):
    gallery_id = parse_series_id(series_id)

    _client = NhentaiClientWithCache()
    gallery = await _client.get_gallery(gallery_id)
    if not gallery:
        raise HTTPException(status_code=404, detail="Series not found")

    pool = DownloadPool()
    result = await pool.add(gallery)
    return _build_start_download_response(result)


@router.post("/{series_id}/delete", dependencies=[Depends(require_permission(Permission.DELETE))])
async def delete_series(series_id: str):
    gallery_id = parse_series_id(series_id)

    pool = DownloadPool()
    async with _hold_cancelled_reservation(pool, gallery_id) as reserved:
        if not reserved:
            raise HTTPException(status_code=409, detail="Download is still active for this series")
        await _delete_series_artifacts(gallery_id)
    return {"message": "deleted"}


@router.post(
    "/{series_id}/redownload",
    dependencies=[
        Depends(require_permission(Permission.DELETE)),
        Depends(require_permission(Permission.DOWNLOAD)),
    ],
)
async def redownload_series(series_id: str):
    gallery_id = parse_series_id(series_id)

    pool = DownloadPool()
    async with _hold_cancelled_reservation(pool, gallery_id) as reserved:
        if not reserved:
            raise HTTPException(status_code=409, detail="Download is still active for this series")
        await _delete_series_artifacts(gallery_id)
        _client = NhentaiClientWithCache()
        gallery = await _client.get_gallery(gallery_id)
        if not gallery:
            raise HTTPException(status_code=404, detail="Series not found")
        result = await pool.add(gallery, reservation_held=True)
        return _build_start_download_response(result)


@router.post("/{series_id}/refresh", dependencies=[Depends(require_permission(Permission.DOWNLOAD))])
async def refresh_series_metadata(series_id: str):
    """bypass metadata cache, refresh SQLite, and rewrite ComicInfo.xml for a local CBZ if present"""
    gallery_id = parse_series_id(series_id)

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
                await GalleryScanner.refresh_cbz_dir(cbz_file.path)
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
    gallery_id = parse_series_id(series_id)
    if tier not in VALID_SUGGESTION_TIERS:
        raise HTTPException(status_code=400, detail=f"Unsupported tier: {tier}")

    _client = NhentaiClientWithCache()
    data = await _client.get_gallery_suggestions(gallery_id, tier=tier, limit=limit)
    if data is None:
        raise HTTPException(status_code=502, detail="Failed to fetch suggestions from upstream")
    return data
