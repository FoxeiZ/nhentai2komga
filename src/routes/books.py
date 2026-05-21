# ruff: noqa: F401
from fastapi import APIRouter, Response
from fastapi.responses import StreamingResponse

from .._types.komga import PageDto

router = APIRouter(
    prefix="/books",
    tags=["books"],
)


@router.get("/")
def get_books():
    return Response(status_code=404, content="Won't be implemented")


@router.get("/{book_id}/pages")
def get_book_pages(book_id: str) -> list[PageDto]:
    """
    Returns the page manifest for the fabricated book.
    nHentai provides page dimensions and extensions in their gallery metadata (images.pages).
    """
    return [
        PageDto(number=1, fileName="1.jpg", mediaType="image/jpeg"),
        PageDto(number=2, fileName="2.png", mediaType="image/png"),
        PageDto(number=3, fileName="3.webp", mediaType="image/webp"),
    ]


@router.get("/{book_id}/pages/{page_number}")
def get_book_page(book_id: str, page_number: int, convert: str | None = None):
    """
    Streams the actual image bytes from the nHentai CDN via Tor.
    Tachiyomi might append ?convert=png if the format is natively unsupported by Android.
    Use StreamingResponse to pipe the upstream Tor request directly back to the client.
    """
    # Upstream httpx logic will go here
