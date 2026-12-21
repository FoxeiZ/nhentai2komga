from fastapi import APIRouter, HTTPException

from .._types.komga import LibraryDto
from ..config import Config

router = APIRouter(
    prefix="/libraries",
    tags=["libraries"],
)


def _make_library(library_id: str, name: str) -> LibraryDto:
    return {
        "id": library_id,
        "name": name,
        "root": Config.gallery_path,
        "analyzeDimensions": False,
        "convertToCbz": False,
        "emptyTrashAfterScan": False,
        "hashFiles": False,
        "hashKoreader": False,
        "hashPages": False,
        "importBarcodeIsbn": False,
        "importComicInfoBook": False,
        "importComicInfoCollection": False,
        "importComicInfoReadList": False,
        "importComicInfoSeries": False,
        "importComicInfoSeriesAppendVolume": False,
        "importEpubBook": False,
        "importEpubSeries": False,
        "importLocalArtwork": False,
        "importMylarSeries": False,
        "repairExtensions": False,
        "scanCbx": False,
        "scanDirectoryExclusions": [],
        "scanEpub": False,
        "scanForceModifiedTime": False,
        "scanInterval": "DISABLED",
        "scanOnStartup": False,
        "scanPdf": False,
        "seriesCover": "FIRST",
        "unavailable": False,
    }


DEFAULT_LANGS_LIBRARY: list[LibraryDto] = [
    _make_library(f"lang-{lang.lower()}", f"Language: {lang.title()}")
    for lang in ["english", "japanese", "chinese", "korean"]
]
DEFAULT_SORTING: list[LibraryDto] = [
    _make_library("sort-date", "Sorting: Recent"),
    _make_library("sort-popular-today", "Sorting: Today"),
    _make_library("sort-popular-week", "Sorting: Week"),
    _make_library("sort-popular-month", "Sorting: Month"),
    _make_library("sort-popular", "Sorting: All Time"),
]
DEFAULT_LIBRARY = DEFAULT_LANGS_LIBRARY + DEFAULT_SORTING


@router.get("")
async def get_libraries() -> list[LibraryDto]:
    return DEFAULT_LIBRARY


@router.get("/{library_id}")
async def get_library(library_id: str) -> LibraryDto:
    for library in DEFAULT_LIBRARY:
        if library["id"] == library_id:
            return library
    raise HTTPException(status_code=404, detail="Library not found")
