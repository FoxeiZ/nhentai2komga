from __future__ import annotations

import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, TypedDict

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
from ..client.nhentai import NhentaiClientWithCache
from ..manga import clean_and_parse_title
from ..utils.logger import get_logger

if TYPE_CHECKING:
    from .._types.nhentai import GalleryDetailResponse, GalleryListItem, ParsedMangaTitle

    class ParserResult(TypedDict):
        created_iso: str
        release_date: str
        authors: list[AuthorDto]
        tags: list[str]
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
WHITELISTED_TAGS_FILTER = ("tag", "artist", "parody", "language", "character")
TAGS_PARSE_REGEX = rf"({'|'.join(WHITELISTED_TAGS_FILTER)}):\s*(\S+(?: (?!{':|'.join(WHITELISTED_TAGS_FILTER)}:)\S+)*)"


def _parser(gallery: GalleryDetailResponse) -> ParserResult:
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
    tags: list[str] = [
        f"{t['type'].lower()}: {t['name'].strip()}"
        for t in tags_list
        if t.get("type") in WHITELISTED_TAGS_FILTER
        and not (t.get("type") == "language" and t.get("name") == "translated")
    ]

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

    return {
        "created_iso": created_iso,
        "release_date": release_date,
        "authors": authors,
        "tags": tags,
        "lang_code": lang_code,
        "series_title": series_title,
        "parsed_title": parsed_title,
        "raw_title": raw_title,
    }


def gallery_to_series_dto(gallery: GalleryDetailResponse) -> SeriesDto:
    parsed_data = _parser(gallery)
    metadata = SeriesMetadata(
        status="ENDED",
        statusLock=True,
        created=parsed_data["created_iso"],
        lastModified=parsed_data["created_iso"],
        title=parsed_data["parsed_title"]["main_title"],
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
        genres=["doujinshi"],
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
    )

    return SeriesDto(
        id=str(gallery["id"]),
        libraryId="virtual-nhentai-lib",
        name=parsed_data["series_title"],
        created=parsed_data["created_iso"],
        lastModified=parsed_data["created_iso"],
        fileLastModified=parsed_data["created_iso"],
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
    parsed_data = _parser(gallery)
    return BookDto(
        id=f"{gallery['id']}",
        seriesId=str(gallery["id"]),
        seriesTitle=parsed_data["series_title"],
        name="Oneshot",
        number=1.0,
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
            releaseDate=parsed_data["release_date"],
            releaseDateLock=True,
            authors=parsed_data["authors"],
            authorsLock=True,
            tags=parsed_data["tags"],
            tagsLock=True,
        ),
    )


@router.get("/")
async def get_series(
    search: str = "",
    library_id: Annotated[list[str] | None, Query()] = None,
    collection_id: Annotated[str | None, Query()] = None,
    page: int = 0,
    deleted: bool = False,
    sort: Annotated[list[str] | None, Query()] = None,
    genre: Annotated[list[str] | None, Query()] = None,
    tag: Annotated[list[str] | None, Query()] = None,
    author: Annotated[list[str] | None, Query()] = None,
    read_status: Annotated[list[str] | None, Query()] = None,
) -> PageWrapperDto[SeriesDto]:
    """facade for nHentai search/list, supporting dynamic query translation"""
    _client = NhentaiClientWithCache()

    tag_list = tag or []
    author_list = author or []
    query_parts: list[str] = []

    search = search.strip()
    if search:
        for match in re.finditer(TAGS_PARSE_REGEX, search, re.IGNORECASE | re.MULTILINE | re.DOTALL):
            key: str = match.group(1).lower()
            value: str = match.group(2).strip()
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

    # query_parts.extend(f'tag:"{g}"' for g in genre_list)
    query_parts.extend(f'tag:"{t}"' for t in tag_list)
    query_parts.extend(f'artist:"{a}"' for a in author_list)

    sort_type = "date"
    if "language" not in query_parts:
        if library_id:
            if len(library_id) == 1 and "," in library_id[0]:
                library_id = library_id[0].split(",")

            for lib_id in library_id:
                lt, lv = lib_id.split("-", maxsplit=1)
                if lt == "lang":
                    query_parts.append(f'language:"{lv}"')
                elif lt == "sort":
                    sort_type = lv
        # else:
        #     query_parts.append('language:"english"')

    query_str = " ".join(query_parts)

    if query_str:
        list_items = await _client.search(query_str, sort_type, page + 1)
    elif sort_type != "date":
        list_items = await _client.search(" ", sort_type, page + 1)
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
    _client = NhentaiClientWithCache()

    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    gallery = await _client.get_gallery(gallery_id)
    if not gallery:
        raise HTTPException(status_code=404, detail="Series not found")
    return gallery_to_series_dto(gallery)


@router.get("/{series_id}/thumbnail")
async def get_series_thumbnail(series_id: str):
    """stream the cover image from nHentai CDN dynamically"""
    _client = NhentaiClientWithCache()

    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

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
    unpaged: bool = True,
    media_status: MediaStatus = MediaStatus.READY,
    deleted: bool = False,
) -> PageWrapperDto[BookDto]:
    """hallucinate the single Book layer required by Komga clients"""
    _client = NhentaiClientWithCache()

    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    gallery_id = int(series_id)

    gallery = await _client.get_gallery(gallery_id)
    if not gallery:
        raise HTTPException(status_code=404, detail="Series not found")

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
