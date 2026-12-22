import asyncio
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query

from .._types.komga import CollectionDto, PageWrapperDto, SeriesDto
from ..manga import GalleryScanner
from ..utils.auth import get_current_user_id
from ..utils.logger import get_logger
from .series import (
    EMPTY_SORT,
    OFFLINE_COLLECTION_ID,
    OFFLINE_COLLECTION_NAME,
    UNKNOWN_TIMESTAMP_ISO,
    VALID_READ_STATUSES,
    _empty_series_page,
    _make_pageable,
    _parse_library_filters,
    build_offline_series_page,
)

logger = get_logger(__name__)

router = APIRouter(
    prefix="/collections",
    tags=["collections"],
)


def _latest_mtime_iso(paths_mtimes: list[float]) -> str:
    if not paths_mtimes:
        return UNKNOWN_TIMESTAMP_ISO
    return datetime.fromtimestamp(max(paths_mtimes), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _build_offline_collection_dto() -> CollectionDto:
    cbz_files = await GalleryScanner.get_all_chapter_files()

    def _collect_mtimes() -> list[float]:
        mtimes: list[float] = []
        for cbz in cbz_files:
            try:
                mtimes.append(cbz.path.stat().st_mtime)
            except OSError:
                continue
        return mtimes

    mtimes = await asyncio.to_thread(_collect_mtimes)
    return CollectionDto(
        id=OFFLINE_COLLECTION_ID,
        name=OFFLINE_COLLECTION_NAME,
        ordered=False,
        seriesIds=[str(cbz.id) for cbz in cbz_files],
        createdDate=UNKNOWN_TIMESTAMP_ISO,
        lastModifiedDate=_latest_mtime_iso(mtimes),
        filtered=False,
    )


@router.get("")
async def get_collections(page: int = 0, size: int = 20, unpaged: bool = False) -> PageWrapperDto[CollectionDto]:
    """return virtual collections including the local offline CBZ collection"""
    if page < 0 or size < 1:
        raise HTTPException(status_code=400, detail="page must be >= 0 and size must be >= 1")

    offline_collection = await _build_offline_collection_dto()
    all_collections = [offline_collection]
    total_elements = len(all_collections)

    if unpaged:
        page_items = all_collections
        page_size = total_elements
        total_pages = 1
        is_last = True
    else:
        page_size = size
        start = page * page_size
        page_items = all_collections[start : start + page_size]
        total_pages = (total_elements + page_size - 1) // page_size
        is_last = page + 1 >= total_pages

    return PageWrapperDto[CollectionDto](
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
        sort=EMPTY_SORT,
    )


@router.get("/{collection_id}")
async def get_collection(collection_id: str) -> CollectionDto:
    if collection_id == OFFLINE_COLLECTION_ID:
        return await _build_offline_collection_dto()
    raise HTTPException(status_code=404, detail="Collection not found")


@router.get("/{collection_id}/series")
async def get_collection_series(
    collection_id: str,
    user_id: Annotated[str, Depends(get_current_user_id)],
    library_id: Annotated[list[str] | None, Query()] = None,
    status: Annotated[list[str] | None, Query()] = None,
    read_status: Annotated[list[str] | None, Query()] = None,
    publisher: Annotated[list[str] | None, Query()] = None,
    language: Annotated[list[str] | None, Query()] = None,
    genre: Annotated[list[str] | None, Query()] = None,
    tag: Annotated[list[str] | None, Query()] = None,
    age_rating: Annotated[list[str] | None, Query()] = None,
    release_year: Annotated[list[str] | None, Query()] = None,
    deleted: bool = False,
    complete: bool = False,
    unpaged: bool = False,
    page: int = 0,
    size: int = 20,
    author: Annotated[list[str] | None, Query()] = None,
) -> PageWrapperDto[SeriesDto]:
    """serve locally downloaded CBZ galleries for the 'offline' collection"""
    if page < 0 or size < 1:
        raise HTTPException(status_code=400, detail="page must be >= 0 and size must be >= 1")

    if collection_id != OFFLINE_COLLECTION_ID:
        logger.debug("fetching series for unknown collection %s (returning empty page)", collection_id)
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
            pageable=_make_pageable(page, size, paged=not unpaged),
            sort=EMPTY_SORT,
        )

    if deleted:
        return _empty_series_page(page=page, size=size)

    requested_languages: list[str] = []
    if library_id:
        requested_languages, _ = _parse_library_filters(library_id)

    normalized_read_statuses: set[str] | None = None
    if read_status:
        parsed_statuses = {entry.strip().upper() for entry in read_status if entry.strip()}
        invalid_statuses = parsed_statuses - set(VALID_READ_STATUSES)
        if invalid_statuses:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported read_status value(s): {', '.join(sorted(invalid_statuses))}",
            )
        if parsed_statuses:
            normalized_read_statuses = parsed_statuses

    return await build_offline_series_page(
        page=page,
        size=size,
        unpaged=unpaged,
        requested_languages=requested_languages,
        language_codes=language,
        genres=genre,
        tags=tag,
        authors=author,
        publishers=publisher,
        user_id=user_id,
        read_statuses=normalized_read_statuses,
    )
