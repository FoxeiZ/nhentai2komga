from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from .._types.komga import (
    BookDto,
    PageWrapperDto,
    ReadListCreationDto,
    ReadListDto,
    ReadListUpdateDto,
    TachiyomiReadProgressDto,
    TachiyomiReadProgressUpdateDto,
)
from ..client.nhentai import NhentaiClientWithCache
from ..manga import GalleryScanner
from ..utils.auth import get_current_user_id
from ..utils.library_state import (
    create_readlist,
    delete_readlist,
    get_read_progress_map,
    get_readlist,
    get_readlist_tachiyomi_progress,
    list_readlists,
    set_readlist_tachiyomi_progress,
    update_readlist,
)
from .series import (
    EMPTY_SORT,
    MediaStatus,
    _get_local_cbz_book_metrics,
    _make_pageable,
    _read_cbz_info_safe,
    cbz_to_book_dto,
    gallery_to_book_dto,
)

router = APIRouter(
    prefix="/readlists",
    tags=["readlists"],
)


def _paginate_items[T](
    items: list[T],
    *,
    page: int,
    size: int,
    unpaged: bool,
) -> PageWrapperDto[T]:
    total_elements = len(items)
    if unpaged:
        page_size = total_elements if total_elements > 0 else size
        page_items = items
        total_pages = 1 if total_elements > 0 else 0
        is_last = True
    else:
        page_size = size
        start = page * page_size
        page_items = items[start : start + page_size]
        total_pages = (total_elements + page_size - 1) // page_size if total_elements > 0 else 0
        is_last = page + 1 >= total_pages if total_pages > 0 else True
    return PageWrapperDto[T](
        content=page_items,
        empty=len(page_items) == 0,
        first=page == 0,
        last=is_last,
        number=page,
        numberOfElements=len(page_items),
        size=page_size,
        totalElements=total_elements,
        totalPages=total_pages,
        pageable=_make_pageable(page, page_size, paged=not unpaged),
        sort=EMPTY_SORT,
    )


def _gallery_id_from_book_id(book_id: str) -> int | None:
    raw = book_id.split("-", maxsplit=1)[0] if "-" in book_id else book_id
    return int(raw) if raw.isdigit() else None


@router.get("", response_model=PageWrapperDto[ReadListDto])
async def get_readlists(
    user_id: Annotated[str, Depends(get_current_user_id)],
    search: str = "",
    page: int = Query(default=0, ge=0),
    size: int = Query(default=20, ge=1, le=200),
    unpaged: bool = False,
) -> PageWrapperDto[ReadListDto]:
    items = await list_readlists(search=search, user_id=user_id)
    return _paginate_items(items, page=page, size=size, unpaged=unpaged)


@router.post("", response_model=ReadListDto)
async def create_new_readlist(
    body: ReadListCreationDto,
    user_id: Annotated[str, Depends(get_current_user_id)],
) -> ReadListDto:
    if not body["name"].strip():
        raise HTTPException(status_code=400, detail="Readlist name must not be empty")
    if not body["bookIds"]:
        raise HTTPException(status_code=400, detail="Readlist must contain at least one bookId")
    return await create_readlist(
        name=body["name"],
        summary=body["summary"],
        ordered=body["ordered"],
        book_ids=body["bookIds"],
        user_id=user_id,
    )


@router.get("/{readlist_id}", response_model=ReadListDto)
async def get_readlist_by_id(
    readlist_id: str,
    user_id: Annotated[str, Depends(get_current_user_id)],
) -> ReadListDto:
    dto = await get_readlist(readlist_id, user_id=user_id)
    if dto is None:
        raise HTTPException(status_code=404, detail="Readlist not found")
    return dto


@router.patch("/{readlist_id}", response_model=ReadListDto)
async def update_readlist_by_id(
    readlist_id: str,
    body: ReadListUpdateDto,
    user_id: Annotated[str, Depends(get_current_user_id)],
) -> ReadListDto:
    name = body.get("name")
    if name is not None and not name.strip():
        raise HTTPException(status_code=400, detail="Readlist name must not be empty")
    dto = await update_readlist(
        readlist_id,
        user_id=user_id,
        name=name,
        summary=body.get("summary"),
        ordered=body.get("ordered"),
        book_ids=body.get("bookIds"),
    )
    if dto is None:
        raise HTTPException(status_code=404, detail="Readlist not found")
    return dto


@router.delete("/{readlist_id}", status_code=204)
async def delete_readlist_by_id(
    readlist_id: str,
    user_id: Annotated[str, Depends(get_current_user_id)],
) -> Response:
    deleted = await delete_readlist(readlist_id, user_id=user_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Readlist not found")
    return Response(status_code=204)


@router.get("/{readlist_id}/books", response_model=PageWrapperDto[BookDto])
async def get_readlist_books(
    readlist_id: str,
    user_id: Annotated[str, Depends(get_current_user_id)],
    page: int = Query(default=0, ge=0),
    size: int = Query(default=20, ge=1, le=200),
    unpaged: bool = False,
) -> PageWrapperDto[BookDto]:
    rl = await get_readlist(readlist_id, user_id=user_id)
    if rl is None:
        raise HTTPException(status_code=404, detail="Readlist not found")

    nh_client = NhentaiClientWithCache()
    books: list[BookDto] = []
    normalized_ids: list[str] = []
    for raw_book_id in rl["bookIds"]:
        gid = _gallery_id_from_book_id(raw_book_id)
        if gid is None:
            continue
        cbz_file = await GalleryScanner.get_chapter_file(gid)
        gallery = await nh_client.get_gallery(gid)
        if not gallery and cbz_file is None:
            continue
        if not gallery and cbz_file is not None:
            info = await _read_cbz_info_safe(cbz_file)
            size_bytes, size_str, file_mtime_iso, pages_count = await _get_local_cbz_book_metrics(cbz_file)
            book_dto = cbz_to_book_dto(
                cbz_file,
                info,
                media_status=MediaStatus.READY,
                size_bytes=size_bytes,
                size_str=size_str,
                file_mtime_iso=file_mtime_iso,
                pages_count=pages_count,
            )
        else:
            assert gallery is not None
            book_dto = gallery_to_book_dto(gallery, MediaStatus.READY)
            if cbz_file is not None:
                size_bytes, size_str, file_mtime_iso, pages_count = await _get_local_cbz_book_metrics(cbz_file)
                book_dto["sizeBytes"] = size_bytes
                book_dto["size"] = size_str
                book_dto["fileLastModified"] = file_mtime_iso
                if pages_count > 0:
                    book_dto["media"]["pagesCount"] = pages_count
        books.append(book_dto)
        normalized_ids.append(book_dto["id"])

    if normalized_ids:
        progress_map = await get_read_progress_map(normalized_ids, user_id=user_id)
        for book_dto in books:
            rp = progress_map.get(book_dto["id"])
            if rp is not None:
                book_dto["readProgress"] = rp

    return _paginate_items(books, page=page, size=size, unpaged=unpaged)


@router.get("/{readlist_id}/read-progress/tachiyomi", response_model=TachiyomiReadProgressDto)
async def get_readlist_read_progress_tachiyomi(
    readlist_id: str,
    user_id: Annotated[str, Depends(get_current_user_id)],
) -> TachiyomiReadProgressDto:
    rl = await get_readlist(readlist_id, user_id=user_id)
    if rl is None:
        raise HTTPException(status_code=404, detail="Readlist not found")
    return await get_readlist_tachiyomi_progress(rl["bookIds"], user_id=user_id)


@router.put("/{readlist_id}/read-progress/tachiyomi", status_code=204)
async def update_readlist_read_progress_tachiyomi(
    readlist_id: str,
    body: TachiyomiReadProgressUpdateDto,
    user_id: Annotated[str, Depends(get_current_user_id)],
) -> Response:
    rl = await get_readlist(readlist_id, user_id=user_id)
    if rl is None:
        raise HTTPException(status_code=404, detail="Readlist not found")
    last_book_read = body["lastBookRead"]
    if last_book_read < 0:
        raise HTTPException(status_code=400, detail="lastBookRead must be >= 0")
    await set_readlist_tachiyomi_progress(rl["bookIds"], last_book_read, user_id=user_id)
    return Response(status_code=204)
