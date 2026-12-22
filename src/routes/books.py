from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import StreamingResponse

from .._types.komga import BookDto, PageDto, ReadProgressUpdateDto
from ..client.nhentai import NhentaiClientWithCache
from ..manga import GalleryScanner, format_bytes
from ..utils.auth import get_current_user_id
from ..utils.library_state import delete_read_progress, set_read_progress
from ..utils.logger import get_logger
from .series import MediaStatus, build_single_book_dto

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


@router.get("/{book_id}", response_model=BookDto)
async def get_book_by_id(
    book_id: str,
    user_id: Annotated[str, Depends(get_current_user_id)],
) -> BookDto:
    gallery_id = _get_gallery_id_from_book_id(book_id)
    book_dto = await build_single_book_dto(gallery_id, media_status=MediaStatus.READY, user_id=user_id)
    if book_dto is None:
        raise HTTPException(status_code=404, detail="Book not found")
    return book_dto


@router.get("/{book_id}/pages")
async def get_book_pages(book_id: str) -> list[PageDto]:
    """
    returns the page manifest for the fabricated book.
    when a local CBZ exists, populates real entry sizes and MIME types from the ZIP central directory.
    """
    _client = NhentaiClientWithCache()

    gallery_id = _get_gallery_id_from_book_id(book_id)
    cbz_file = await GalleryScanner.get_chapter_file(gallery_id)
    gallery = await _client.get_gallery(gallery_id)

    cbz_manifest = None
    if cbz_file is not None:
        try:
            cbz_manifest = await cbz_file.get_page_manifest()
        except Exception as e:
            logger.warning("failed to read page manifest from CBZ for book %s: %s", book_id, e)

    if cbz_manifest:
        upstream_pages = gallery.get("pages", []) if gallery else []
        page_dtos: list[PageDto] = []
        for entry in cbz_manifest:
            page_dto: PageDto = {
                "number": entry.page,
                "fileName": entry.file_name,
                "mediaType": entry.media_type,
                "size": format_bytes(entry.size_bytes),
                "sizeBytes": entry.size_bytes,
            }
            if 1 <= entry.page <= len(upstream_pages):
                upstream_page = upstream_pages[entry.page - 1]
                page_dto["width"] = upstream_page["width"]
                page_dto["height"] = upstream_page["height"]
            page_dtos.append(page_dto)
        return page_dtos

    if not gallery:
        raise HTTPException(status_code=404, detail="Book not found")

    pages = gallery.get("pages", [])
    page_dtos = []
    for i, page_data in enumerate(pages, start=1):
        ext = page_data["path"].split(".")[-1].lower() if page_data.get("path") else "jpg"
        mime = IMAGE_MIME_MAPPING.get(f"{ext}", "image/jpeg")
        page_dto = {
            "number": i,
            "fileName": f"{i}.{ext}",
            "mediaType": mime,
            "size": "0 B",
            "width": page_data["width"],
            "height": page_data["height"],
        }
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


async def _resolve_total_pages(gallery_id: int) -> int | None:
    cbz_file = await GalleryScanner.get_chapter_file(gallery_id)
    if cbz_file is not None:
        try:
            manifest = await cbz_file.get_page_manifest()
            if manifest:
                return len(manifest)
        except Exception as exc:
            logger.debug("failed to read local CBZ page count for gallery %d: %s", gallery_id, exc)
    gallery = await NhentaiClientWithCache().get_gallery(gallery_id)
    if gallery:
        pages = gallery.get("pages", [])
        if pages:
            return len(pages)
        num_pages = gallery.get("num_pages")
        if num_pages and num_pages > 0:
            return num_pages
    return None


@router.patch("/{book_id}/read-progress", status_code=204)
async def mark_book_read_progress(
    book_id: str,
    body: ReadProgressUpdateDto,
    user_id: Annotated[str, Depends(get_current_user_id)],
) -> Response:
    gallery_id = _get_gallery_id_from_book_id(book_id)
    page = body.get("page")
    completed = body.get("completed")
    if page is None and completed is None:
        raise HTTPException(status_code=400, detail="Either 'page' or 'completed' must be provided")
    if page is not None and page < 1:
        raise HTTPException(status_code=400, detail="page must be >= 1")

    total_pages = await _resolve_total_pages(gallery_id)
    await set_read_progress(
        str(gallery_id),
        user_id=user_id,
        page=page,
        completed=completed,
        total_pages=total_pages,
    )
    return Response(status_code=204)


@router.delete("/{book_id}/read-progress", status_code=204)
async def delete_book_read_progress(
    book_id: str,
    user_id: Annotated[str, Depends(get_current_user_id)],
) -> Response:
    gallery_id = _get_gallery_id_from_book_id(book_id)
    await delete_read_progress(str(gallery_id), user_id=user_id)
    return Response(status_code=204)
