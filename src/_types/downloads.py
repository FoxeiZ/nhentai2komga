from typing import NotRequired, TypedDict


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
    staleRefreshAttempts: NotRequired[int]


class DownloadRetryFailedResponse(TypedDict):
    retriedIds: list[str]
    skippedIds: list[str]
    errors: dict[str, str]


class DownloadQueueResponse(TypedDict):
    items: list[DownloadQueueItemDto]
    activeCount: int
    historyCount: int
    queuePaused: NotRequired[bool]
