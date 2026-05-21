from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, Query

# Assuming your types file is saved as _types.py and contains the Python 3.12 Generic structures
from .._types.komga import (
    BookDto,
    BookMetadataAggregationDto,
    BookMetadataDto,
    MediaDto,
    Pageable,
    PageWrapperDto,
    SeriesDto,
    SeriesMetadata,
    Sort,
)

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


# ---------------------------------------------------------
# REUSABLE MOCK OBJECTS (To keep route handlers clean)
# ---------------------------------------------------------
MOCK_SORT: Sort = {"empty": True, "sorted": False, "unsorted": True}
MOCK_PAGEABLE: Pageable = {
    "offset": 0,
    "pageNumber": 0,
    "pageSize": 20,
    "paged": True,
    "sort": MOCK_SORT,
    "unpaged": False,
}


def generate_mock_series(series_id: str) -> SeriesDto:
    return SeriesDto(
        id=series_id,
        libraryId="nhentai-lib",
        name="[Mock Artist] Mock Doujin Title",
        created="2024-06-01T00:00:00Z",
        lastModified="2024-06-01T00:00:00Z",
        fileLastModified="2024-06-01T00:00:00Z",
        booksCount=1,
        deleted=False,
        oneshot=True,
        url=f"/api/v1/series/{series_id}",
        metadata=SeriesMetadata(
            status="ENDED",
            statusLock=True,
            created="2024-06-01T00:00:00Z",
            lastModified="2024-06-01T00:00:00Z",
            title="[Mock Artist] Mock Doujin Title",
            titleLock=True,
            titleSort="Mock Doujin Title",
            titleSortLock=True,
            summary="Extracted from nHentai tags",
            summaryLock=True,
            readingDirection="RIGHT_TO_LEFT",
            readingDirectionLock=True,
            publisher="",
            publisherLock=True,
            ageRating=18,
            ageRatingLock=True,
            language="en",
            languageLock=True,
            genres=["doujinshi"],
            genresLock=True,
            tags=["sole female"],
            tagsLock=True,
            totalBookCount=1,
            totalBookCountLock=True,
            sharingLabels=[],
            sharingLabelsLock=True,
            links=[],
            linksLock=True,
            alternateTitles=[],
            alternateTitlesLock=True,
        ),
        booksMetadata=BookMetadataAggregationDto(
            authors=[{"name": "Mock Artist", "role": "writer"}],
            tags=["sole female"],
            releaseDate="2024-06-01",
            summary="",
            summaryNumber="",
            created="2024-06-01T00:00:00Z",
            lastModified="2024-06-01T00:00:00Z",
        ),
    )


# ---------------------------------------------------------
# ROUTE HANDLERS
# ---------------------------------------------------------


@router.get("/")
def get_series(
    search: str = "",
    page: int = 0,
    deleted: bool = False,
    sort: Annotated[list[str], Query()] = [],
    genre: Annotated[list[str], Query()] = [],
    tag: Annotated[list[str], Query()] = [],
    author: Annotated[list[str], Query()] = [],
    read_status: Annotated[list[str], Query()] = [],
) -> PageWrapperDto[SeriesDto]:
    """
    Facade for nHentai search.
    Tachiyomi passes array parameters via multiple identical keys (e.g., ?genre=action&genre=comedy).
    FastAPI's Query() intercepts these natively into Python lists.
    """
    # In a real implementation, you would translate these params to the nHentai search string here.
    return PageWrapperDto[SeriesDto](
        content=[generate_mock_series("355028")],
        empty=False,
        first=page == 0,
        last=True,  # Calculate based on nHentai total pages
        number=page,
        numberOfElements=1,
        size=20,
        totalElements=1,
        totalPages=1,
        pageable=MOCK_PAGEABLE,
        sort=MOCK_SORT,
    )


@router.get("/{series_id}")
def get_series_by_id(series_id: str) -> SeriesDto:
    """Fetches metadata for a single gallery."""
    return generate_mock_series(series_id)


@router.get("/{series_id}/thumbnail")
def get_series_thumbnail(series_id: str):
    """
    Streams the cover image from nHentai CDN.
    Use StreamingResponse to pipe the bytes directly over Tor without loading fully into memory.
    """
    # Placeholder for upstream httpx stream logic


@router.get("/{series_id}/books")
def get_series_books(
    series_id: str,
    unpaged: bool = True,
    media_status: MediaStatus = MediaStatus.READY,
    deleted: bool = False,
) -> PageWrapperDto[BookDto]:
    book_id = f"{series_id}-1"

    mock_book = BookDto(
        id=book_id,
        seriesId=series_id,
        seriesTitle="Mock Doujin Title",
        name="Oneshot",
        number=1.0,
        created="2024-06-01T00:00:00Z",
        lastModified="2024-06-01T00:00:00Z",
        fileLastModified="2024-06-01T00:00:00Z",
        sizeBytes=0,
        size="0 B",
        media=MediaDto(
            status=media_status.value,
            mediaType="application/zip",
            pagesCount=24,
            mediaProfile="DIVINA",
            epubDivinaCompatible=False,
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
            releaseDate="2024-06-01",
            releaseDateLock=True,
            authors=[{"name": "Mock Artist", "role": "writer"}],
            authorsLock=True,
            tags=[],
            tagsLock=True,
        ),
    )

    return PageWrapperDto[BookDto](
        content=[mock_book],
        empty=False,
        first=True,
        last=True,
        number=0,
        numberOfElements=1,
        size=20,
        totalElements=1,
        totalPages=1,
        pageable=MOCK_PAGEABLE,
        sort=MOCK_SORT,
    )
