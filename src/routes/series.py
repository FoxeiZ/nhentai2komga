from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse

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
    Sort,
)
from ..client.nhentai import NhentaiClient
from ..manga import clean_and_parse_title
from ..utils.cache import GalleryInfoCache
from ..utils.logger import get_logger

if TYPE_CHECKING:
    from .._types.nhentai import GalleryDetailResponse, GalleryListItem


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


# ---------------------------------------------------------
# REUSABLE MOCK OBJECTS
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


def gallery_to_series_dto(gallery: GalleryDetailResponse) -> SeriesDto:
    try:
        created_dt = datetime.fromtimestamp(gallery["upload_date"], UTC)
        created_iso = created_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        release_date = created_dt.strftime("%Y-%m-%d")
    except Exception:
        created_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        release_date = datetime.now(UTC).strftime("%Y-%m-%d")

    tags_list = gallery.get("tags", [])
    artists = [t["name"] for t in tags_list if t.get("type") == "artist"]
    writers = [t["name"] for t in tags_list if t.get("type") == "group"]
    tags = [t["name"] for t in tags_list if t.get("type") == "tag"]

    languages = [t["name"] for t in tags_list if t.get("type") == "language" and t.get("name") != "translated"]
    language = languages[0] if languages else "english"

    authors: list[AuthorDto] = [{"name": artist, "role": "writer"} for artist in artists]
    authors.extend({"name": writer, "role": "writer"} for writer in writers)

    if not authors:
        authors.append({"name": "Unknown", "role": "writer"})

    lang_map = {
        "english": "en",
        "japanese": "ja",
        "chinese": "zh",
    }
    lang_code = lang_map.get(language.lower(), "en")

    title_dict = gallery.get("title", {})
    raw_title = title_dict.get("english") or title_dict.get("japanese") or title_dict.get("pretty") or ""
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
        summary=f"Extracted from nHentai tags. Uploaded on {created_iso}.",
        summaryLock=True,
        readingDirection="RIGHT_TO_LEFT",
        readingDirectionLock=True,
        publisher=gallery.get("scanlator") or "",
        publisherLock=True,
        ageRating=18,
        ageRatingLock=True,
        language=lang_code,
        languageLock=True,
        genres=["doujinshi"],
        genresLock=True,
        tags=tags,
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
        authors=authors,
        tags=tags,
        releaseDate=release_date,
        summary="",
        summaryNumber="",
        created=created_iso,
        lastModified=created_iso,
    )

    return SeriesDto(
        id=str(gallery["id"]),
        libraryId="virtual-nhentai-lib",
        name=series_title,
        created=created_iso,
        lastModified=created_iso,
        fileLastModified=created_iso,
        booksCount=1,
        deleted=False,
        oneshot=True,
        url=f"/api/v1/series/{gallery['id']}",
        metadata=metadata,
        booksMetadata=books_metadata,
    )


def list_item_to_series_dto(item: GalleryListItem) -> SeriesDto:
    created_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    release_date = datetime.now(UTC).strftime("%Y-%m-%d")

    authors: list[AuthorDto] = [{"name": "Unknown", "role": "writer"}]

    tag_ids = item.get("tag_ids", [])
    if 6346 in tag_ids:
        lang_code = "ja"
    elif 29963 in tag_ids:
        lang_code = "zh"
    else:
        lang_code = "en"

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
    )

    return SeriesDto(
        id=str(item["id"]),
        libraryId="virtual-nhentai-lib",
        name=series_title,
        created=created_iso,
        lastModified=created_iso,
        fileLastModified=created_iso,
        booksCount=1,
        deleted=False,
        oneshot=True,
        url=f"/api/v1/series/{item['id']}",
        metadata=metadata,
        booksMetadata=books_metadata,
    )


def gallery_to_book_dto(gallery: GalleryDetailResponse, media_status: MediaStatus) -> BookDto:
    try:
        created_dt = datetime.fromtimestamp(gallery["upload_date"], UTC)
        created_iso = created_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        release_date = created_dt.strftime("%Y-%m-%d")
    except Exception:
        created_iso = "2024-06-01T00:00:00Z"
        release_date = "2024-06-01"

    tags_list = gallery.get("tags", [])
    artists = [t["name"] for t in tags_list if t.get("type") == "artist"]
    writers = [t["name"] for t in tags_list if t.get("type") == "group"]
    tags = [t["name"] for t in tags_list if t.get("type") == "tag"]

    authors: list[AuthorDto] = [{"name": artist, "role": "writer"} for artist in artists]
    authors.extend({"name": writer, "role": "writer"} for writer in writers)

    if not authors:
        authors.append({"name": "Unknown", "role": "writer"})

    title_dict = gallery.get("title", {})
    raw_title = title_dict.get("english") or title_dict.get("japanese") or title_dict.get("pretty") or ""
    parsed_title = clean_and_parse_title(raw_title)
    series_title = parsed_title.get("english_title") or parsed_title.get("main_title") or "Unknown Gallery"

    return BookDto(
        id=f"{gallery['id']}-1",
        seriesId=str(gallery["id"]),
        seriesTitle=series_title,
        name="Oneshot",
        number=1.0,
        created=created_iso,
        lastModified=created_iso,
        fileLastModified=created_iso,
        sizeBytes=0,
        size="0 B",
        media=MediaDto(
            status=media_status.value,
            mediaType="application/zip",
            pagesCount=gallery["num_pages"],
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
            releaseDate=release_date,
            releaseDateLock=True,
            authors=authors,
            authorsLock=True,
            tags=tags,
            tagsLock=True,
        ),
    )


@router.get("/")
async def get_series(
    search: str = "",
    page: int = 0,
    deleted: bool = False,
    sort: Annotated[list[str] | None, Query()] = None,
    genre: Annotated[list[str] | None, Query()] = None,
    tag: Annotated[list[str] | None, Query()] = None,
    author: Annotated[list[str] | None, Query()] = None,
    read_status: Annotated[list[str] | None, Query()] = None,
) -> PageWrapperDto[SeriesDto]:
    """facade for nHentai search/list, supporting dynamic query translation"""
    _gallery_cache = GalleryInfoCache()
    _client = NhentaiClient()

    genre_list = genre or []
    tag_list = tag or []
    author_list = author or []

    query_parts: list[str] = []
    if search:
        query_parts.append(search)
    query_parts.extend(f'tag:"{g}"' for g in genre_list)
    query_parts.extend(f'tag:"{t}"' for t in tag_list)
    query_parts.extend(f'artist:"{a}"' for a in author_list)

    query_str = " ".join(query_parts)

    if query_str:
        list_items = await _client.search(query_str, page + 1)
    else:
        list_items = await _client.get_homepage(page + 1)

    content = [list_item_to_series_dto(item) for item in list_items]

    return PageWrapperDto[SeriesDto](
        content=content,
        empty=len(content) == 0,
        first=page == 0,
        last=len(content) < 25,
        number=page,
        numberOfElements=len(content),
        size=25,
        totalElements=len(content) + (25 if len(content) >= 25 else 0),
        totalPages=page + 1 + (1 if len(content) >= 25 else 0),
        pageable=MOCK_PAGEABLE,
        sort=MOCK_SORT,
    )


@router.get("/{series_id}")
async def get_series_by_id(series_id: str) -> SeriesDto:
    """fetch metadata for a single gallery dynamically"""
    _gallery_cache = GalleryInfoCache()
    _client = NhentaiClient()

    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    gallery = _gallery_cache.get(gallery_id)
    if not gallery:
        gallery = await _client.get_gallery(gallery_id)
        if not gallery:
            raise HTTPException(status_code=404, detail="Series not found")
        _gallery_cache.put(gallery_id, gallery)

    return gallery_to_series_dto(gallery)


@router.get("/{series_id}/thumbnail")
async def get_series_thumbnail(series_id: str):
    """stream the cover image from nHentai CDN dynamically"""
    _gallery_cache = GalleryInfoCache()
    _client = NhentaiClient()

    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    gallery = _gallery_cache.get(gallery_id)
    if not gallery:
        gallery = await _client.get_gallery(gallery_id)
        if not gallery:
            raise HTTPException(status_code=404, detail="Series not found")
        _gallery_cache.put(gallery_id, gallery)

    cover = gallery.get("cover", {})
    cover_path = cover.get("path", "cover.jpg")
    ext = cover_path.split(".")[-1].lower()

    stream = NhentaiClient().get_thumbnail_image_stream(cover_path)
    mime = f"image/{ext}"
    if ext == "jpg":
        mime = "image/jpeg"

    return StreamingResponse(stream, media_type=mime)


@router.get("/{series_id}/books")
async def get_series_books(
    series_id: str,
    unpaged: bool = True,
    media_status: MediaStatus = MediaStatus.READY,
    deleted: bool = False,
) -> PageWrapperDto[BookDto]:
    """hallucinate the single Book layer required by Komga clients"""
    _gallery_cache = GalleryInfoCache()
    _client = NhentaiClient()

    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    gallery = _gallery_cache.get(gallery_id)
    if not gallery:
        gallery = await _client.get_gallery(gallery_id)
        if not gallery:
            raise HTTPException(status_code=404, detail="Series not found")
        _gallery_cache.put(gallery_id, gallery)

    book_dto = gallery_to_book_dto(gallery, media_status)

    return PageWrapperDto[BookDto](
        content=[book_dto],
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
