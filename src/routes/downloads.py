from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query

from .._types.downloads import DownloadQueueResponse, DownloadRetryFailedResponse
from ..client.nhentai import NhentaiClientWithCache
from ..downloader import DownloadPool
from ..enums import Permission
from ..utils.auth import require_permission
from ._common import parse_series_id

router = APIRouter(
    prefix="/downloads",
    tags=["downloads"],
)

_ALLOWED_STATUSES = frozenset({"pending", "downloading", "paused", "completed", "partial", "failed", "cancelled"})


@router.get("", response_model=DownloadQueueResponse)
async def list_downloads(
    status: str | None = Query(default=None, description="Filter by queue status"),
    include_history: bool = Query(default=True, description="Include recently finished downloads"),
) -> DownloadQueueResponse:
    if status is not None and status.strip().lower() not in _ALLOWED_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status filter. Allowed: {', '.join(sorted(_ALLOWED_STATUSES))}",
        )

    pool = DownloadPool()
    items, active_count, history_count = await pool.list_progress(
        status=status,
        include_history=include_history,
    )
    return {
        "items": items,
        "activeCount": active_count,
        "historyCount": history_count,
        "queuePaused": pool.is_queue_paused(),
    }


@router.post("/pause-all", dependencies=[Depends(require_permission(Permission.DOWNLOAD))])
async def pause_all_downloads() -> dict[str, int | bool]:
    paused_count = await DownloadPool().pause_all()
    return {"pausedCount": paused_count, "queuePaused": True}


@router.post("/resume-all", dependencies=[Depends(require_permission(Permission.DOWNLOAD))])
async def resume_all_downloads() -> dict[str, int | bool]:
    resumed_count = await DownloadPool().resume_all()
    return {"resumedCount": resumed_count, "queuePaused": False}


@router.post("/cancel-all", dependencies=[Depends(require_permission(Permission.DOWNLOAD))])
async def cancel_all_downloads(
    delete_artifacts: bool = Query(default=False, description="Delete partial download artifacts"),
) -> dict[str, list[str]]:
    cancelled_ids = await DownloadPool().cancel_all(wait=True, delete_artifacts=delete_artifacts)
    return {"cancelledIds": [str(gid) for gid in cancelled_ids]}


@router.post(
    "/retry-failed",
    response_model=DownloadRetryFailedResponse,
    dependencies=[Depends(require_permission(Permission.DOWNLOAD))],
)
async def retry_failed_downloads(
    bypass_cache: bool = Query(default=False, description="Bypass cached gallery metadata"),
) -> DownloadRetryFailedResponse:
    pool = DownloadPool()
    failed_ids = await pool.get_failed_history_ids()
    retried_ids: list[str] = []
    skipped_ids: list[str] = []
    errors: dict[str, str] = {}
    client = NhentaiClientWithCache()

    for gallery_id in failed_ids:
        if await pool.is_active(gallery_id):
            skipped_ids.append(str(gallery_id))
            continue
        gallery = await client.get_gallery(gallery_id, bypass_cache=bypass_cache)
        if gallery is None:
            errors[str(gallery_id)] = "series not found"
            continue
        result = await pool.add(gallery)
        if result in ("started", "converting"):
            retried_ids.append(str(gallery_id))
        elif result == "already_downloaded":
            skipped_ids.append(str(gallery_id))
        elif result == "queue_full":
            errors[str(gallery_id)] = "queue_full"
            break
        else:
            errors[str(gallery_id)] = result

    return {"retriedIds": retried_ids, "skippedIds": skipped_ids, "errors": errors}


@router.delete("/history", dependencies=[Depends(require_permission(Permission.DOWNLOAD))])
async def clear_download_history() -> dict[str, int]:
    cleared_count = await DownloadPool().clear_history_async()
    return {"clearedCount": cleared_count}


@router.post("/{series_id}/pause", dependencies=[Depends(require_permission(Permission.DOWNLOAD))])
async def pause_download(series_id: str) -> dict[str, object]:
    gallery_id = parse_series_id(series_id)
    paused = await DownloadPool().pause(gallery_id)
    return {"seriesId": str(gallery_id), "paused": paused}


@router.post("/{series_id}/resume", dependencies=[Depends(require_permission(Permission.DOWNLOAD))])
async def resume_download(series_id: str) -> dict[str, object]:
    gallery_id = parse_series_id(series_id)
    pool = DownloadPool()
    if pool.is_queue_paused():
        raise HTTPException(status_code=409, detail="Queue is globally paused; call resume-all first")
    resumed = await pool.resume(gallery_id)
    return {"seriesId": str(gallery_id), "resumed": resumed}


@router.post("/{series_id}/cancel", dependencies=[Depends(require_permission(Permission.DOWNLOAD))])
async def cancel_download(
    series_id: str,
    delete_artifacts: bool = Query(default=False, description="Delete partial download artifacts"),
) -> dict[str, object]:
    gallery_id = parse_series_id(series_id)
    cancelled = await DownloadPool().cancel(gallery_id, wait=True, delete_artifacts=delete_artifacts)
    return {"seriesId": str(gallery_id), "cancelled": cancelled}


@router.post("/{series_id}/retry", dependencies=[Depends(require_permission(Permission.DOWNLOAD))])
async def retry_download(
    series_id: str,
    bypass_cache: bool = Query(default=False, description="Bypass cached gallery metadata"),
) -> dict[str, str]:
    gallery_id = parse_series_id(series_id)
    pool = DownloadPool()
    if await pool.is_active(gallery_id):
        raise HTTPException(status_code=409, detail="Download is already active for this series")

    gallery = await NhentaiClientWithCache().get_gallery(gallery_id, bypass_cache=bypass_cache)
    if gallery is None:
        raise HTTPException(status_code=404, detail="Series not found")

    result = await pool.add(gallery)
    if result == "started":
        return {"status": "started", "message": "download started"}
    if result == "already_downloaded":
        return {"status": "already_downloaded", "message": "gallery already downloaded"}
    if result == "converted":
        return {"status": "converted", "message": "gallery converted to cbz"}
    if result == "converting":
        return {"status": "converting", "message": "gallery conversion started"}
    if result == "already_downloading":
        raise HTTPException(status_code=409, detail="Download is already active for this series")
    if result == "cancelled":
        raise HTTPException(status_code=409, detail="Download cancelled")
    if result == "queue_full":
        raise HTTPException(status_code=429, detail="Download queue is full")
    if result in ("no_pages", "no_images"):
        raise HTTPException(status_code=422, detail=f"Cannot download gallery: {result}")
    if result == "unsupported_language":
        raise HTTPException(status_code=400, detail="Unsupported gallery language")
    return {"status": result, "message": result}
