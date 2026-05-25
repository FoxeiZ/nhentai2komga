from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import StreamingResponse

from .._types.komga import PageDto
from ..client.nhentai import NhentaiClient
from ..utils.cache import GalleryInfoCache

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


@router.get("/")
def get_books() -> Response:
    return Response(status_code=404, content="Won't be implemented")


@router.get("/{book_id}/pages")
async def get_book_pages(book_id: str) -> list[PageDto]:
    """
    returns the page manifest for the fabricated book.
    nHentai provides page dimensions and extensions in their gallery metadata (images.pages).
    """
    _gallery_cache = GalleryInfoCache()
    _client = NhentaiClient()

    gallery_id = _get_gallery_id_from_book_id(book_id)
    gallery = _gallery_cache.get(gallery_id)
    if not gallery:
        gallery = await _client.get_gallery(gallery_id)
        if not gallery:
            raise HTTPException(status_code=404, detail="Book not found")
        _gallery_cache.put(gallery_id, gallery)

    pages = gallery.get("pages", [])
    page_dtos: list[PageDto] = []
    for i, page_data in enumerate(pages, start=1):
        ext = page_data["path"].split(".")[-1].lower() if page_data.get("path") else "jpg"
        mime = IMAGE_MIME_MAPPING.get(f"{ext}", "image/jpeg")
        page_dtos.append(
            PageDto(
                number=i,
                fileName=f"{i}.{ext}",
                mediaType=mime,
            )
        )
    return page_dtos


@router.get("/{book_id}/pages/{page_number}")
async def get_book_page(
    book_id: str,
    page_number: int,
    convert: str | None = None,
) -> StreamingResponse:
    _gallery_cache = GalleryInfoCache()
    _client = NhentaiClient()

    gallery_id = _get_gallery_id_from_book_id(book_id)
    gallery = _gallery_cache.get(gallery_id)
    if not gallery:
        gallery = await _client.get_gallery(gallery_id)
        if not gallery:
            raise HTTPException(status_code=404, detail="Book not found")
        _gallery_cache.put(gallery_id, gallery)

    pages = gallery.get("pages", [])
    if page_number < 1 or page_number > len(pages):
        raise HTTPException(status_code=404, detail="Page not found")

    page_data = pages[page_number - 1]
    page_path = page_data.get("path")
    ext = page_path.split(".")[-1].lower() if page_path else "jpg"
    mime = IMAGE_MIME_MAPPING.get(f"{ext}", "image/jpeg")

    stream = _client.get_page_image_stream(page_path)
    return StreamingResponse(stream, media_type=mime)
