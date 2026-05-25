from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query

from ..client.nhentai import NhentaiClientWithCache
from ..utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(
    prefix="/publishers",
    tags=["publishers"],
)


@router.get("", response_model=list[str])
async def get_publishers(
    library_id: Annotated[list[str] | None, Query()] = None,
    collection_id: Annotated[str | None, Query()] = None,
) -> list[str]:
    """list publishers from dynamic persistent cache or taxonomy api fallback"""
    client = NhentaiClientWithCache()
    publishers = await client.get_all_tags_by_type("group", minimum_count=200)
    return [p["name"] for p in publishers]
