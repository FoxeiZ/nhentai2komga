from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query

from ..client.nhentai import NhentaiClientWithCache
from ..utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(
    prefix="/tags",
    tags=["tags"],
)


@router.get("/", response_model=list[str])
async def get_tags(
    library_id: Annotated[list[str] | None, Query()] = None,
    collection_id: Annotated[str | None, Query()] = None,
) -> list[str]:
    """list popular tags from nhentai"""
    client = NhentaiClientWithCache()
    tags = await client.get_all_tags_by_type("tag", minimum_count=200)
    return [t["name"] for t in tags]


@router.get("/book", response_model=list[str])
async def get_book_tags(
    series_id: Annotated[str | None, Query()] = None,
    readlist_id: Annotated[str | None, Query()] = None,
    library_id: Annotated[list[str] | None, Query()] = None,
) -> list[str]:
    """list book tags from nhentai"""
    client = NhentaiClientWithCache()
    tags = await client.get_all_tags_by_type("tag", minimum_count=200)
    return [t["name"] for t in tags]


@router.get("/series", response_model=list[str])
async def get_series_tags(
    library_id: Annotated[str | None, Query()] = None,
    collection_id: Annotated[str | None, Query()] = None,
) -> list[str]:
    """list series tags from nhentai"""
    client = NhentaiClientWithCache()
    tags = await client.get_all_tags_by_type("tag", minimum_count=200)
    return [t["name"] for t in tags]
