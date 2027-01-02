from typing import NotRequired, TypedDict, TypeVar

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


class WebLinkDto(TypedDict):
    label: str
    url: str


class NotableEntityDto(TypedDict):
    kind: str
    name: str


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
    notableEntities: list[NotableEntityDto]


class SeriesDto(TypedDict):
    id: str
    libraryId: str
    name: str
    created: str | None
    lastModified: str | None
    fileLastModified: str
    booksCount: int
    booksInProgressCount: int
    booksReadCount: int
    booksUnreadCount: int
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
    comment: str
    epubDivinaCompatible: bool
    epubIsKepub: bool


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
    created: str
    isbn: str
    isbnLock: bool
    lastModified: str
    links: list[WebLinkDto]
    linksLock: bool
    notableEntities: list[NotableEntityDto]
    notableEntitiesLock: bool


class ReadProgressDto(TypedDict):
    completed: bool
    created: str
    deviceId: str
    deviceName: str
    lastModified: str
    page: int
    readDate: str


class ReadProgressUpdateDto(TypedDict, total=False):
    completed: bool
    page: int


class BookDto(TypedDict):
    id: str
    seriesId: str
    seriesTitle: str
    name: str
    number: int
    created: str | None
    lastModified: str | None
    fileLastModified: str
    sizeBytes: int
    size: str
    media: MediaDto
    metadata: BookMetadataDto
    deleted: bool
    fileHash: str
    libraryId: str
    oneshot: bool
    url: str
    readProgress: NotRequired[ReadProgressDto]


# ---------------------------------------------------------
# PAGE SCHEMAS
# ---------------------------------------------------------
class PageDto(TypedDict):
    number: int
    fileName: str
    mediaType: str
    size: str
    width: NotRequired[int]
    height: NotRequired[int]
    sizeBytes: NotRequired[int]


# ---------------------------------------------------------
# LIBRARY SCHEMAS
# ---------------------------------------------------------
class LibraryDto(TypedDict):
    id: str
    name: str
    root: str
    analyzeDimensions: bool
    convertToCbz: bool
    emptyTrashAfterScan: bool
    hashFiles: bool
    hashKoreader: bool
    hashPages: bool
    importBarcodeIsbn: bool
    importComicInfoBook: bool
    importComicInfoCollection: bool
    importComicInfoReadList: bool
    importComicInfoSeries: bool
    importComicInfoSeriesAppendVolume: bool
    importEpubBook: bool
    importEpubSeries: bool
    importLocalArtwork: bool
    importMylarSeries: bool
    repairExtensions: bool
    scanCbx: bool
    scanDirectoryExclusions: list[str]
    scanEpub: bool
    scanForceModifiedTime: bool
    scanInterval: str
    scanOnStartup: bool
    scanPdf: bool
    seriesCover: str
    unavailable: bool


class CollectionDto(TypedDict):
    id: str
    name: str
    ordered: bool
    seriesIds: list[str]
    createdDate: str
    lastModifiedDate: str
    filtered: bool


class DownloadQueueItemDto(TypedDict):
    seriesId: str
    title: str
    status: str
    totalImages: int
    downloadedImages: int
    failedImages: int
    progressPercentage: float
    active: bool
    error: str | None
    updatedAt: float
    startedAt: NotRequired[float | None]
    finishedAt: NotRequired[float | None]
    bytesDownloaded: NotRequired[int]
    speedBps: NotRequired[float]
    etaSeconds: NotRequired[float | None]
    retryCount: NotRequired[int]
    failoverCount: NotRequired[int]
    rateLimitHits: NotRequired[int]


class DownloadRetryFailedResponse(TypedDict):
    retriedIds: list[str]
    skippedIds: list[str]
    errors: dict[str, str]


class DownloadQueueResponse(TypedDict):
    items: list[DownloadQueueItemDto]
    activeCount: int
    historyCount: int
    queuePaused: NotRequired[bool]


class ReadListDto(TypedDict):
    id: str
    name: str
    summary: str
    ordered: bool
    bookIds: list[str]
    createdDate: str
    lastModifiedDate: str
    filtered: bool


class ReadListCreationDto(TypedDict):
    name: str
    summary: str
    ordered: bool
    bookIds: list[str]


class ReadListUpdateDto(TypedDict, total=False):
    name: str
    summary: str
    ordered: bool
    bookIds: list[str]


class UserDto(TypedDict):
    id: str
    email: str
    roles: list[str]
    sharedAllLibraries: bool
    sharedLibrariesIds: list[str]
    labelsAllow: list[str]
    labelsExclude: list[str]


class TachiyomiReadProgressDto(TypedDict):
    booksCount: int
    booksInProgressCount: int
    booksReadCount: int
    booksUnreadCount: int
    lastReadContinuousIndex: int


class TachiyomiReadProgressUpdateDto(TypedDict):
    lastBookRead: int


class TachiyomiReadProgressV2Dto(TypedDict):
    booksCount: int
    booksInProgressCount: int
    booksReadCount: int
    booksUnreadCount: int
    lastReadContinuousNumberSort: float
    maxNumberSort: float


class TachiyomiReadProgressUpdateV2Dto(TypedDict):
    lastBookNumberSortRead: float


class SeriesSearchDto(TypedDict, total=False):
    condition: dict[str, object] | None
    fullTextSearch: str | None


class ApiKeyDto(TypedDict):
    id: str
    userId: str
    key: str
    comment: str
    createdDate: str
    lastModifiedDate: str


class ApiKeyRequestDto(TypedDict):
    comment: str


class ManagedUserDto(TypedDict):
    id: str
    email: str
    roles: list[str]
    createdAt: str
    updatedAt: str


class CreateUserRequestDto(TypedDict):
    username: str
    password: str
    email: NotRequired[str]
    role: NotRequired[str]
    roles: NotRequired[list[str]]


class UpdateUserRolesRequestDto(TypedDict):
    roles: list[str]


class ResetPasswordRequestDto(TypedDict):
    newPassword: str


class ChangePasswordRequestDto(TypedDict):
    currentPassword: str
    newPassword: str
