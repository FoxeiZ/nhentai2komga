from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query

from .._types.komga import DownloadQueueResponse
from ..client.nhentai import NhentaiClientWithCache
from ..downloader import DownloadPool
from ..enums import Permission
from ..utils.auth import require_permission

router = APIRouter(
    prefix="/downloads",
    tags=["downloads"],
)

_ALLOWED_STATUSES = frozenset({"pending", "downloading", "completed", "partial", "failed", "cancelled"})


def _parse_series_id(series_id: str) -> int:
    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    return int(series_id)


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

    items, active_count, history_count = await DownloadPool().list_progress(
        status=status,
        include_history=include_history,
    )
    return {
        "items": items,
        "activeCount": active_count,
        "historyCount": history_count,
    }


@router.post("/{series_id}/cancel", dependencies=[Depends(require_permission(Permission.DOWNLOAD))])
async def cancel_download(series_id: str) -> dict[str, object]:
    gallery_id = _parse_series_id(series_id)
    cancelled = await DownloadPool().cancel(gallery_id, wait=True)
    return {"seriesId": str(gallery_id), "cancelled": cancelled}


@router.post("/{series_id}/retry", dependencies=[Depends(require_permission(Permission.DOWNLOAD))])
async def retry_download(series_id: str) -> dict[str, str]:
    gallery_id = _parse_series_id(series_id)
    pool = DownloadPool()
    if await pool.is_active(gallery_id):
        raise HTTPException(status_code=409, detail="Download is already active for this series")

    gallery = await NhentaiClientWithCache().get_gallery(gallery_id)
    if gallery is None:
        raise HTTPException(status_code=404, detail="Series not found")

    result = await pool.add(gallery)
    if result == "started":
        return {"status": "started", "message": "download started"}
    if result == "already_downloaded":
        return {"status": "already_downloaded", "message": "gallery already downloaded"}
    if result == "converted":
        return {"status": "converted", "message": "gallery converted to cbz"}
    if result == "already_downloading":
        raise HTTPException(status_code=409, detail="Download is already active for this series")
    if result in ("no_pages", "no_images"):
        raise HTTPException(status_code=422, detail=f"Cannot download gallery: {result}")
    if result == "unsupported_language":
        raise HTTPException(status_code=400, detail="Unsupported gallery language")
    return {"status": result, "message": result}
