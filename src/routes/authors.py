from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query

from .._types.komga import AuthorDto
from ..client.nhentai import NhentaiClientWithCache
from ..utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(
    prefix="/authors",
    tags=["authors"],
)


@router.get("", response_model=list[AuthorDto])
async def get_authors(
    search: Annotated[str | None, Query()] = None,
    library_id: Annotated[str | None, Query()] = None,
    collection_id: Annotated[str | None, Query()] = None,
    series_id: Annotated[str | None, Query()] = None,
) -> list[AuthorDto]:
    client = NhentaiClientWithCache()
    if search:
        artists = await client.search_tags(search, tag_type="artist")
        groups = await client.search_tags(search, tag_type="group")
        tags = artists + groups
    else:
        tags = await client.get_all_tags_by_type("artist")

    return [{"name": t["name"], "role": "writer"} for t in tags]


@router.get("/names", response_model=list[str])
async def get_author_names(
    search: Annotated[str | None, Query()] = None,
) -> list[str]:
    client = NhentaiClientWithCache()
    if search:
        artists = await client.search_tags(search, tag_type="artist")
        groups = await client.search_tags(search, tag_type="group")
        tags = artists + groups
    else:
        tags = await client.get_all_tags_by_type("artist")

    return [t["name"] for t in tags]


@router.get("/roles", response_model=list[str])
async def get_author_roles() -> list[str]:
    return ["writer", "penciller", "inker", "colorist", "letterer", "coverArtist", "editor", "translator"]
