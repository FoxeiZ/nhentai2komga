from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from ..enums import Permission
from ..utils.auth import require_permission
from ..utils.maintenance import prune_disk_cache, refresh_stale_offline_metadata

router = APIRouter(
    prefix="/maintenance",
    tags=["maintenance"],
    dependencies=[Depends(require_permission(Permission.ADMIN))],
)


@router.post("/prune-cache")
async def trigger_prune_cache(
    max_age_seconds: int | None = Query(default=None, ge=0, description="Optional max file age in seconds"),
) -> dict[str, int]:
    return await prune_disk_cache(max_age_seconds=max_age_seconds)


@router.post("/refresh-metadata")
async def trigger_refresh_metadata(
    max_age_seconds: int = Query(default=604800, ge=0, description="Refresh series older than this age"),
    limit: int = Query(default=10, ge=1, le=100, description="Maximum series to refresh in one batch"),
    delay_seconds: float = Query(default=1.0, ge=0.0, le=30.0, description="Delay between upstream requests"),
) -> dict[str, Any]:
    return await refresh_stale_offline_metadata(
        max_age_seconds=max_age_seconds,
        limit=limit,
        delay_seconds=delay_seconds,
    )
