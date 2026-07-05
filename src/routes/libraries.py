from fastapi import APIRouter, HTTPException

from .._types.komga import LibraryDto

router = APIRouter(
    prefix="/libraries",
    tags=["libraries"],
)

DEFAULT_LANGS_LIBRARY: list[LibraryDto] = [
    {
        "id": f"lang-{lang.lower()}",
        "name": f"Language: {lang.title()}",
    }
    for lang in ["english", "japanese", "chinese", "korean"]
]
DEFAULT_SORTING: list[LibraryDto] = [
    {
        "id": "sort-date",
        "name": "Sorting: Recent",
    },
    {
        "id": "sort-popular-today",
        "name": "Sorting: Today",
    },
    {
        "id": "sort-popular-week",
        "name": "Sorting: Week",
    },
    {
        "id": "sort-popular-month",
        "name": "Sorting: Month",
    },
    {
        "id": "sort-popular",
        "name": "Sorting: All Time",
    },
]
DEFAULT_LIBRARY = DEFAULT_LANGS_LIBRARY + DEFAULT_SORTING


@router.get("/")
async def get_libraries() -> list[LibraryDto]:
    return DEFAULT_LIBRARY


@router.get("/{library_id}")
async def get_library(library_id: str) -> LibraryDto:
    for library in DEFAULT_LIBRARY:
        if library["id"] == library_id:
            return library
    raise HTTPException(status_code=404, detail="Library not found")
