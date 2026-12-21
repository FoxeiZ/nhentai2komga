from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from ..client.nhentai import NhentaiClientWithCache
from ..utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(
    prefix="/tags",
    tags=["tags"],
)


@router.get("", response_model=list[str])
async def get_tags(
    library_id: Annotated[list[str] | None, Query()] = None,
    collection_id: Annotated[str | None, Query()] = None,
) -> list[str]:
    """list popular tags from nhentai; returns empty when filtered by unimplemented collection_id"""
    if collection_id:
        return []
    client = NhentaiClientWithCache()
    tags = await client.get_all_tags_by_type("tag", minimum_count=200)
    return [t["name"] for t in tags]


@router.get("/book", response_model=list[str])
async def get_book_tags(
    series_id: Annotated[str | None, Query()] = None,
    readlist_id: Annotated[str | None, Query()] = None,
    library_id: Annotated[list[str] | None, Query()] = None,
) -> list[str]:
    """list tags for a specific series when series_id is provided, otherwise popular nhentai tags"""
    if readlist_id:
        return []
    client = NhentaiClientWithCache()
    if series_id is not None:
        if not series_id.isdigit():
            raise HTTPException(status_code=400, detail="Invalid series ID")
        gallery = await client.get_gallery(int(series_id))
        if not gallery:
            raise HTTPException(status_code=404, detail="Series not found")
        return [t["name"] for t in gallery.get("tags", []) if t.get("type") == "tag"]
    tags = await client.get_all_tags_by_type("tag", minimum_count=200)
    return [t["name"] for t in tags]


@router.get("/series", response_model=list[str])
async def get_series_tags(
    library_id: Annotated[str | None, Query()] = None,
    collection_id: Annotated[str | None, Query()] = None,
) -> list[str]:
    """list popular nhentai tags for series; returns empty when filtered by unimplemented collection_id"""
    if collection_id:
        return []
    client = NhentaiClientWithCache()
    tags = await client.get_all_tags_by_type("tag", minimum_count=200)
    return [t["name"] for t in tags]
