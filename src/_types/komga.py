from typing import TypedDict, TypeVar

T = TypeVar("T")


class Sort(TypedDict):
    empty: bool
    sorted: bool
    unsorted: bool


class Pageable(TypedDict):
    offset: int
    pageNumber: int
    pageSize: int
    paged: bool
    sort: Sort
    unpaged: bool


class PageWrapperDto[T](TypedDict):
    content: list[T]
    empty: bool
    first: bool
    last: bool
    number: int
    numberOfElements: int
    size: int
    totalElements: int
    totalPages: int
    pageable: Pageable
    sort: Sort


class AuthorDto(TypedDict):
    name: str
    role: str


# ---------------------------------------------------------
# SERIES SCHEMAS
# ---------------------------------------------------------
class SeriesMetadataAlternateTitle(TypedDict):
    label: str
    title: str


class SeriesMetadataLink(TypedDict):
    label: str
    url: str


class SeriesMetadata(TypedDict):
    status: str
    statusLock: bool
    created: str | None
    lastModified: str | None
    title: str
    titleLock: bool
    titleSort: str
    titleSortLock: bool
    summary: str
    summaryLock: bool
    readingDirection: str
    readingDirectionLock: bool
    publisher: str
    publisherLock: bool
    ageRating: int | None
    ageRatingLock: bool
    language: str
    languageLock: bool
    genres: list[str]
    genresLock: bool
    tags: list[str]
    tagsLock: bool
    totalBookCount: int | None
    totalBookCountLock: bool
    sharingLabels: list[str]
    sharingLabelsLock: bool
    links: list[SeriesMetadataLink]
    linksLock: bool
    alternateTitles: list[SeriesMetadataAlternateTitle]
    alternateTitlesLock: bool


class BookMetadataAggregationDto(TypedDict):
    authors: list[AuthorDto]
    tags: list[str]
    releaseDate: str | None
    summary: str
    summaryNumber: str
    created: str
    lastModified: str


class SeriesDto(TypedDict):
    id: str
    libraryId: str
    name: str
    created: str | None
    lastModified: str | None
    fileLastModified: str
    booksCount: int
    metadata: SeriesMetadata
    booksMetadata: BookMetadataAggregationDto
    deleted: bool
    oneshot: bool
    url: str


# ---------------------------------------------------------
# BOOK SCHEMAS
# ---------------------------------------------------------
class MediaDto(TypedDict):
    status: str
    mediaType: str
    pagesCount: int
    mediaProfile: str
    epubDivinaCompatible: bool


class BookMetadataDto(TypedDict):
    title: str
    titleLock: bool
    summary: str
    summaryLock: bool
    number: str
    numberLock: bool
    numberSort: float
    numberSortLock: bool
    releaseDate: str | None
    releaseDateLock: bool
    authors: list[AuthorDto]
    authorsLock: bool
    tags: list[str]
    tagsLock: bool


class BookDto(TypedDict):
    id: str
    seriesId: str
    seriesTitle: str
    name: str
    number: float
    created: str | None
    lastModified: str | None
    fileLastModified: str
    sizeBytes: int
    size: str
    media: MediaDto
    metadata: BookMetadataDto


# ---------------------------------------------------------
# PAGE SCHEMAS
# ---------------------------------------------------------
class PageDto(TypedDict):
    number: int
    fileName: str
    mediaType: str


# ---------------------------------------------------------
# STUB SCHEMAS (For Filter Initialization)
# ---------------------------------------------------------
class LibraryDto(TypedDict):
    id: str
    name: str


class CollectionDto(TypedDict):
    id: str
    name: str
    ordered: bool
    seriesIds: list[str]
    createdDate: str
    lastModifiedDate: str
    filtered: bool
