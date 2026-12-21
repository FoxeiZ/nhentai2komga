from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import StreamingResponse

from .._types.komga import PageDto
from ..client.nhentai import NhentaiClientWithCache
from ..manga import GalleryScanner
from ..utils.logger import get_logger

logger = get_logger(__name__)

IMAGE_MIME_MAPPING = {
    "jpg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "gif": "image/gif",
}

router = APIRouter(
    prefix="/books",
    tags=["books"],
)


def _get_gallery_id_from_book_id(book_id: str) -> int:
    gallery_id_str = book_id.split("-", maxsplit=1)[0] if "-" in book_id else book_id
    if not gallery_id_str.isdigit():
        raise HTTPException(status_code=400, detail="Invalid book ID")
    return int(gallery_id_str)


@router.get("")
def get_books() -> Response:
    """intentional stub: top-level book listing is not supported by this bridge"""
    return Response(status_code=404, content="Won't be implemented")


@router.get("/{book_id}/pages")
async def get_book_pages(book_id: str) -> list[PageDto]:
    """
    returns the page manifest for the fabricated book.
    nHentai provides page dimensions and extensions in their gallery metadata (images.pages).
    """
    _client = NhentaiClientWithCache()

    gallery_id = _get_gallery_id_from_book_id(book_id)
    gallery = await _client.get_gallery(gallery_id)
    if not gallery:
        raise HTTPException(status_code=404, detail="Book not found")

    pages = gallery.get("pages", [])
    page_dtos: list[PageDto] = []
    for i, page_data in enumerate(pages, start=1):
        ext = page_data["path"].split(".")[-1].lower() if page_data.get("path") else "jpg"
        mime = IMAGE_MIME_MAPPING.get(f"{ext}", "image/jpeg")
        page_dto: PageDto = {
            "number": i,
            "fileName": f"{i}.{ext}",
            "mediaType": mime,
            "size": "0 B",
        }
        page_dto["width"] = page_data["width"]
        page_dto["height"] = page_data["height"]
        page_dtos.append(page_dto)
    return page_dtos


@router.get("/{book_id}/pages/{page_number}")
async def get_book_page(
    book_id: str,
    page_number: int,
    convert: str | None = None,
) -> StreamingResponse:
    _client = NhentaiClientWithCache()

    gallery_id = _get_gallery_id_from_book_id(book_id)

    # check if CBZ exists
    cbz_file = await GalleryScanner.get_chapter_file(gallery_id)
    if cbz_file is not None:
        try:
            logger.info("serving page %d of book %s from local CBZ", page_number, book_id)
            cbz_page = await cbz_file.read_page(page_number)

            async def stream_cbz_page():
                yield cbz_page.data

            return StreamingResponse(stream_cbz_page(), media_type=cbz_page.mime)
        except Exception as e:
            logger.error("failed to read page %d from CBZ: %s", page_number, e)

    gallery = await _client.get_gallery(gallery_id)
    if not gallery:
        raise HTTPException(status_code=404, detail="Book not found")

    pages = gallery.get("pages", [])
    if page_number < 1 or page_number > len(pages):
        raise HTTPException(status_code=404, detail="Page not found")

    page_data = pages[page_number - 1]
    page_path = page_data.get("path")
    if not page_path:
        raise HTTPException(status_code=404, detail="Page path not available")
    ext = page_path.split(".")[-1].lower()
    mime = IMAGE_MIME_MAPPING.get(f"{ext}", "image/jpeg")

    stream = _client.get_page_image_cache(page_number, str(gallery_id), page_path)
    return StreamingResponse(stream, media_type=mime)
