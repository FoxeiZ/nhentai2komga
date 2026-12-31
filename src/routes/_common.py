from __future__ import annotations

from .._types.komga import Pageable, PageWrapperDto, Sort
from ..client.nhentai import NhentaiClientWithCache
from ..manga import GalleryScanner
from ..utils.logger import get_logger

logger = get_logger(__name__)

EMPTY_SORT: Sort = {"empty": True, "sorted": False, "unsorted": True}


def make_pageable(page: int, size: int, *, paged: bool = True) -> Pageable:
    return {
        "offset": page * size if paged else 0,
        "pageNumber": page,
        "pageSize": size,
        "paged": paged,
        "sort": EMPTY_SORT,
        "unpaged": not paged,
    }


def paginate_items[T](
    items: list[T],
    *,
    page: int,
    size: int,
    unpaged: bool,
    sort_meta: Sort = EMPTY_SORT,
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
        pageable=make_pageable(page, page_size, paged=not unpaged),
        sort=sort_meta,
    )


async def resolve_total_pages(gallery_id: int) -> int | None:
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
