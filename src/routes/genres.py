from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query

from ..client.nhentai import NhentaiClientWithCache
from ..utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(
    prefix="/genres",
    tags=["genres"],
)


@router.get("", response_model=list[str])
async def get_genres(
    library_id: Annotated[list[str] | None, Query()] = None,
    collection_id: Annotated[str | None, Query()] = None,
) -> list[str]:
    """list popular genres from the kv-cached taxonomy catalog"""
    if collection_id:
        return []
    client = NhentaiClientWithCache()
    tags = await client.get_all_tags_by_type("category", minimum_count=200)
    if tags:
        return [t["name"] for t in tags]
    return ["doujinshi", "manga"]
