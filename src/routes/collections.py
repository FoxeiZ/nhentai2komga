from typing import Annotated

from fastapi import APIRouter, Query

from .._types.komga import CollectionDto, PageWrapperDto, SeriesDto
from ..utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(
    prefix="/collections",
    tags=["collections"],
)


@router.get("/")
def get_collections() -> PageWrapperDto[CollectionDto]:
    return PageWrapperDto[CollectionDto](
        content=[
            # {
            #     "createdDate": "2024-06-05T00:00:00Z",
            #     "lastModifiedDate": "2024-06-05T00:00:00Z",
            #     "id": lang,
            #     "name": lang.title(),
            #     "filtered": False,
            #     "ordered": False,
            #     "seriesIds": [],
            # }
            # for lang in ["english", "japanese", "chinese", "korean"]
        ],
        empty=True,
        first=True,
        last=True,
        number=0,
        numberOfElements=0,
        size=20,
        totalElements=0,
        totalPages=0,
        pageable={
            "offset": 0,
            "pageNumber": 0,
            "pageSize": 20,
            "paged": True,
            "sort": {"empty": True, "sorted": False, "unsorted": True},
            "unpaged": False,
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
    logger.debug("fetching series for collection %s", collection_id)
    return PageWrapperDto[SeriesDto](
        content=[],
        empty=True,
        first=True,
        last=True,
        number=page,
        numberOfElements=0,
        size=size,
        totalElements=0,
        totalPages=0,
        pageable={
            "offset": 0,
            "pageNumber": page,
            "pageSize": size,
            "paged": not unpaged,
            "sort": {"empty": True, "sorted": False, "unsorted": True},
            "unpaged": unpaged,
        },
        sort={"empty": True, "sorted": False, "unsorted": True},
    )
