from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from .._types.komga import CollectionDto, PageWrapperDto, SeriesDto
from ..utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(
    prefix="/collections",
    tags=["collections"],
)


@router.get("")
def get_collections(page: int = 0, size: int = 20, unpaged: bool = False) -> PageWrapperDto[CollectionDto]:
    """collections are not implemented in this bridge; always returns an empty page"""
    if page < 0 or size < 1:
        raise HTTPException(status_code=400, detail="page must be >= 0 and size must be >= 1")
    return PageWrapperDto[CollectionDto](
        content=[],
        empty=True,
        first=page == 0,
        last=True,
        number=page,
        numberOfElements=0,
        size=size,
        totalElements=0,
        totalPages=0,
        pageable={
            "offset": 0 if unpaged else page * size,
            "pageNumber": page,
            "pageSize": size,
            "paged": not unpaged,
            "sort": {"empty": True, "sorted": False, "unsorted": True},
            "unpaged": unpaged,
        },
        sort={"empty": True, "sorted": False, "unsorted": True},
    )


@router.get("/{collection_id}/series")
async def get_collection_series(
    collection_id: str,
    library_id: Annotated[list[str] | None, Query()] = None,
    status: Annotated[list[str] | None, Query()] = None,
    read_status: Annotated[list[str] | None, Query()] = None,
    publisher: Annotated[list[str] | None, Query()] = None,
    language: Annotated[list[str] | None, Query()] = None,
    genre: Annotated[list[str] | None, Query()] = None,
    tag: Annotated[list[str] | None, Query()] = None,
    age_rating: Annotated[list[str] | None, Query()] = None,
    release_year: Annotated[list[str] | None, Query()] = None,
    deleted: bool = False,
    complete: bool = False,
    unpaged: bool = False,
    page: int = 0,
    size: int = 20,
    author: Annotated[list[str] | None, Query()] = None,
) -> PageWrapperDto[SeriesDto]:
    """collections are not implemented in this bridge; always returns an empty page"""
    if page < 0 or size < 1:
        raise HTTPException(status_code=400, detail="page must be >= 0 and size must be >= 1")
    logger.debug("fetching series for collection %s (unimplemented, returning empty page)", collection_id)
    return PageWrapperDto[SeriesDto](
        content=[],
        empty=True,
        first=page == 0,
        last=True,
        number=page,
        numberOfElements=0,
        size=size,
        totalElements=0,
        totalPages=0,
        pageable={
            "offset": 0 if unpaged else page * size,
            "pageNumber": page,
            "pageSize": size,
            "paged": not unpaged,
            "sort": {"empty": True, "sorted": False, "unsorted": True},
            "unpaged": unpaged,
        },
        sort={"empty": True, "sorted": False, "unsorted": True},
    )
