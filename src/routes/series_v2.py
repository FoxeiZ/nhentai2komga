from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response

from .._types.komga import TachiyomiReadProgressUpdateV2Dto, TachiyomiReadProgressV2Dto
from ..utils.auth import get_current_user_id
from ..utils.library_state import (
    delete_read_progress,
    get_series_tachiyomi_progress,
    set_read_progress,
)
from ._common import resolve_total_pages as _resolve_total_pages

router = APIRouter(
    prefix="/series",
    tags=["mihon"],
)


def _parse_series_id(series_id: str) -> int:
    if not series_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid series ID")
    return int(series_id)


@router.get("/{series_id}/read-progress/tachiyomi", response_model=TachiyomiReadProgressV2Dto)
async def get_series_read_progress_tachiyomi(
    series_id: str,
    user_id: Annotated[str, Depends(get_current_user_id)],
) -> TachiyomiReadProgressV2Dto:
    gallery_id = _parse_series_id(series_id)
    return await get_series_tachiyomi_progress(str(gallery_id), user_id=user_id)


@router.put("/{series_id}/read-progress/tachiyomi", status_code=204)
async def update_series_read_progress_tachiyomi(
    series_id: str,
    body: TachiyomiReadProgressUpdateV2Dto,
    user_id: Annotated[str, Depends(get_current_user_id)],
) -> Response:
    gallery_id = _parse_series_id(series_id)
    last_sort = body["lastBookNumberSortRead"]
    if last_sort < 0:
        raise HTTPException(status_code=400, detail="lastBookNumberSortRead must be >= 0")
    if last_sort >= 1.0:
        total_pages = await _resolve_total_pages(gallery_id)
        await set_read_progress(str(gallery_id), user_id=user_id, completed=True, total_pages=total_pages)
    else:
        await delete_read_progress(str(gallery_id), user_id=user_id)
    return Response(status_code=204)
