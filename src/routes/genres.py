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
    """list genres from dynamic persistent cache or taxonomy api fallback"""
    client = NhentaiClientWithCache()
    logger.info("genres cache cold or expired, querying popular categories from api")
    tags = await client.get_all_tags_by_type("category", minimum_count=200)
    if tags:
        genres_list = [t["name"] for t in tags]
        return genres_list

    return ["doujinshi", "manga"]
