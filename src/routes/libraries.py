from fastapi import APIRouter, HTTPException

from .._types.komga import LibraryDto

router = APIRouter(
    prefix="/libraries",
    tags=["libraries"],
)

# Initialize the mock library that encapsulates the entire nHentai Tor bridge
DEFAULT_LIBRARY: LibraryDto = {
    "id": "virtual-nhentai-lib",
    "name": "nHentai Bridge",
}


@router.get("/")
async def get_libraries() -> list[LibraryDto]:
    return [DEFAULT_LIBRARY]


@router.get("/{library_id}")
async def get_library(library_id: str) -> LibraryDto:
    if library_id != DEFAULT_LIBRARY["id"]:
        raise HTTPException(status_code=404, detail="Library not found")
    return DEFAULT_LIBRARY
