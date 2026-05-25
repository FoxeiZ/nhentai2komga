from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query

from ..client.nhentai import NhentaiClient
from ..utils.cache import MetadataCacheManager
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
    cache_manager = MetadataCacheManager()
    publishers = cache_manager.get_publishers()
    if publishers is not None:
        return publishers

    logger.info("publishers cache cold or expired, querying popular groups from api")
    client = NhentaiClient()
    tags = await client.get_tags_by_type("group")
    if tags:
        publishers_list = [t["name"] for t in tags]
        cache_manager.set_publishers(publishers_list)
        return publishers_list

    return []
