from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import delete
from sqlmodel import select

from ..db import DatabaseManager
from ..models import BookReadProgress, ReadList, ReadListItem

if TYPE_CHECKING:
    from collections.abc import Sequence

    from .._types.komga import (
        ReadListDto,
        ReadProgressDto,
        SeriesDto,
        TachiyomiReadProgressDto,
        TachiyomiReadProgressV2Dto,
    )


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _progress_row_to_dto(row: BookReadProgress) -> ReadProgressDto:
    return {
        "completed": row.completed,
        "created": row.created,
        "deviceId": row.device_id,
        "deviceName": row.device_name,
        "lastModified": row.last_modified,
        "page": row.page,
        "readDate": row.read_date,
    }


def apply_read_progress_to_series(dto: SeriesDto, progress: ReadProgressDto | None) -> SeriesDto:
    if progress is None:
        return dto
    if progress["completed"]:
        dto["booksReadCount"] = 1
        dto["booksInProgressCount"] = 0
        dto["booksUnreadCount"] = 0
    else:
        dto["booksReadCount"] = 0
        dto["booksInProgressCount"] = 1
        dto["booksUnreadCount"] = 0
    return dto


async def set_read_progress(
    book_id: str,
    *,
    user_id: str = "default",
    page: int | None = None,
    completed: bool | None = None,
    total_pages: int | None = None,
) -> ReadProgressDto:
    """upsert read progress for a single book"""
    now_iso = _now_iso()
    db = DatabaseManager()
    async with db.session_scope() as session:
        stmt = select(BookReadProgress).where(
            BookReadProgress.user_id == user_id,
            BookReadProgress.book_id == book_id,
        )
        row = (await session.exec(stmt)).first()
        current_page = row.page if row else 1
        resolved_page = page if page is not None else (total_pages if completed and total_pages else current_page)
        resolved_completed = bool(total_pages and resolved_page >= total_pages) if completed is None else completed

        if row is not None:
            row.page = max(1, resolved_page)
            row.completed = resolved_completed
            row.read_date = now_iso
            row.last_modified = now_iso
        else:
            row = BookReadProgress(
                user_id=user_id,
                book_id=book_id,
                page=max(1, resolved_page),
                completed=resolved_completed,
                read_date=now_iso,
                created=now_iso,
                last_modified=now_iso,
            )
            session.add(row)
        await session.flush()
        return _progress_row_to_dto(row)


async def delete_read_progress(book_id: str, *, user_id: str = "default") -> None:
    """remove stored read progress for a single book"""
    db = DatabaseManager()
    async with db.session_scope() as session:
        await session.exec(
            delete(BookReadProgress).where(
                BookReadProgress.user_id == user_id,  # type: ignore[arg-type]
                BookReadProgress.book_id == book_id,  # type: ignore[arg-type]
            )
        )


async def get_read_progress(book_id: str, *, user_id: str = "default") -> ReadProgressDto | None:
    db = DatabaseManager()
    async with db.session_scope() as session:
        stmt = select(BookReadProgress).where(
            BookReadProgress.user_id == user_id,
            BookReadProgress.book_id == book_id,
        )
        row = (await session.exec(stmt)).first()
    return _progress_row_to_dto(row) if row is not None else None


async def get_read_progress_map(book_ids: Sequence[str], *, user_id: str = "default") -> dict[str, ReadProgressDto]:
    if not book_ids:
        return {}
    db = DatabaseManager()
    async with db.session_scope() as session:
        stmt = select(BookReadProgress).where(
            BookReadProgress.user_id == user_id,
            BookReadProgress.book_id.in_(book_ids),  # type: ignore[arg-type]
        )
        rows = (await session.exec(stmt)).all()
    return {row.book_id: _progress_row_to_dto(row) for row in rows}


async def list_read_progress(*, user_id: str = "default") -> dict[str, ReadProgressDto]:
    db = DatabaseManager()
    async with db.session_scope() as session:
        stmt = select(BookReadProgress).where(BookReadProgress.user_id == user_id)
        rows = (await session.exec(stmt)).all()
    return {row.book_id: _progress_row_to_dto(row) for row in rows}


async def get_series_tachiyomi_progress(book_id: str, *, user_id: str = "default") -> TachiyomiReadProgressV2Dto:
    progress = await get_read_progress(book_id, user_id=user_id)
    if progress is None:
        return {
            "booksCount": 1,
            "booksInProgressCount": 0,
            "booksReadCount": 0,
            "booksUnreadCount": 1,
            "lastReadContinuousNumberSort": 0.0,
            "maxNumberSort": 1.0,
        }
    if progress["completed"]:
        return {
            "booksCount": 1,
            "booksInProgressCount": 0,
            "booksReadCount": 1,
            "booksUnreadCount": 0,
            "lastReadContinuousNumberSort": 1.0,
            "maxNumberSort": 1.0,
        }
    return {
        "booksCount": 1,
        "booksInProgressCount": 1,
        "booksReadCount": 0,
        "booksUnreadCount": 0,
        "lastReadContinuousNumberSort": 0.0,
        "maxNumberSort": 1.0,
    }


def _normalize_progress_book_id(raw_book_id: str) -> str:
    return raw_book_id.split("-", maxsplit=1)[0] if "-" in raw_book_id else raw_book_id


async def get_readlist_tachiyomi_progress(
    book_ids: Sequence[str],
    *,
    user_id: str = "default",
) -> TachiyomiReadProgressDto:
    normalized = [_normalize_progress_book_id(bid) for bid in book_ids]
    progress_map = await get_read_progress_map(normalized, user_id=user_id)
    books_read = 0
    books_in_progress = 0
    last_continuous = 0
    continuous_open = True
    for bid in normalized:
        progress = progress_map.get(bid)
        if progress is not None and progress["completed"]:
            books_read += 1
            if continuous_open:
                last_continuous += 1
        elif progress is not None:
            books_in_progress += 1
            continuous_open = False
        else:
            continuous_open = False
    total = len(normalized)
    return {
        "booksCount": total,
        "booksInProgressCount": books_in_progress,
        "booksReadCount": books_read,
        "booksUnreadCount": total - books_read - books_in_progress,
        "lastReadContinuousIndex": last_continuous,
    }


async def set_readlist_tachiyomi_progress(
    book_ids: Sequence[str],
    last_book_read: int,
    *,
    user_id: str = "default",
) -> None:
    normalized = [_normalize_progress_book_id(bid) for bid in book_ids]
    clamped = max(0, min(last_book_read, len(normalized)))
    read_ids = list(dict.fromkeys(bid for idx, bid in enumerate(normalized) if idx < clamped and bid.isdigit()))
    read_set = set(read_ids)
    unread_ids = list(
        dict.fromkeys(
            bid for idx, bid in enumerate(normalized) if idx >= clamped and bid.isdigit() and bid not in read_set
        )
    )
    if not read_ids and not unread_ids:
        return

    now_iso = _now_iso()
    db = DatabaseManager()
    async with db.session_scope() as session:
        if unread_ids:
            await session.exec(
                delete(BookReadProgress).where(
                    BookReadProgress.user_id == user_id,  # type: ignore[arg-type]
                    BookReadProgress.book_id.in_(unread_ids),  # type: ignore[arg-type]
                )
            )
        if read_ids:
            existing_rows = (
                await session.exec(
                    select(BookReadProgress).where(
                        BookReadProgress.user_id == user_id,
                        BookReadProgress.book_id.in_(read_ids),  # type: ignore[arg-type]
                    )
                )
            ).all()
            existing_by_id = {row.book_id: row for row in existing_rows}
            for bid in read_ids:
                row = existing_by_id.get(bid)
                if row is not None:
                    row.page = max(1, row.page)
                    row.completed = True
                    row.read_date = now_iso
                    row.last_modified = now_iso
                else:
                    session.add(
                        BookReadProgress(
                            user_id=user_id,
                            book_id=bid,
                            page=1,
                            completed=True,
                            read_date=now_iso,
                            created=now_iso,
                            last_modified=now_iso,
                        )
                    )


def _dedupe_book_ids(book_ids: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in book_ids:
        cleaned = raw.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return ordered


def _readlist_to_dto(row: ReadList, book_ids: list[str]) -> ReadListDto:
    return {
        "id": row.id,
        "name": row.name,
        "summary": row.summary,
        "ordered": row.ordered,
        "bookIds": book_ids,
        "createdDate": row.created_date,
        "lastModifiedDate": row.last_modified_date,
        "filtered": row.filtered,
    }


async def create_readlist(
    *,
    name: str,
    summary: str,
    ordered: bool,
    book_ids: Sequence[str],
    user_id: str = "default",
) -> ReadListDto:
    now_iso = _now_iso()
    rl_id = uuid.uuid4().hex[:16]
    cleaned_ids = _dedupe_book_ids(book_ids)
    db = DatabaseManager()
    async with db.session_scope() as session:
        row = ReadList(
            id=rl_id,
            user_id=user_id,
            name=name.strip(),
            summary=summary,
            ordered=ordered,
            filtered=False,
            created_date=now_iso,
            last_modified_date=now_iso,
        )
        session.add(row)
        await session.flush()
        for pos, bid in enumerate(cleaned_ids):
            session.add(ReadListItem(readlist_id=rl_id, book_id=bid, position=pos))
        await session.flush()
        return _readlist_to_dto(row, cleaned_ids)


async def list_readlists(*, search: str = "", user_id: str = "default") -> list[ReadListDto]:
    db = DatabaseManager()
    async with db.session_scope() as session:
        stmt = select(ReadList).where(ReadList.user_id == user_id).order_by(ReadList.created_date.desc())  # type: ignore[attr-defined]
        rows = (await session.exec(stmt)).all()
        if search.strip():
            needle = search.strip().lower()
            rows = [r for r in rows if needle in r.name.lower() or needle in r.summary.lower()]
        if not rows:
            return []
        ids = [r.id for r in rows]
        item_stmt = (
            select(ReadListItem)
            .where(ReadListItem.readlist_id.in_(ids))  # type: ignore[arg-type]
            .order_by(ReadListItem.position.asc())  # type: ignore[attr-defined]
        )
        items = (await session.exec(item_stmt)).all()
    items_by_rl: dict[str, list[str]] = {rid: [] for rid in ids}
    for item in items:
        items_by_rl.setdefault(item.readlist_id, []).append(item.book_id)
    return [_readlist_to_dto(r, items_by_rl.get(r.id, [])) for r in rows]


async def get_readlist(readlist_id: str, *, user_id: str = "default") -> ReadListDto | None:
    db = DatabaseManager()
    async with db.session_scope() as session:
        stmt = select(ReadList).where(ReadList.id == readlist_id, ReadList.user_id == user_id)
        row = (await session.exec(stmt)).first()
        if row is None:
            return None
        item_stmt = (
            select(ReadListItem).where(ReadListItem.readlist_id == readlist_id).order_by(ReadListItem.position.asc())  # type: ignore[attr-defined]
        )
        items = (await session.exec(item_stmt)).all()
    return _readlist_to_dto(row, [item.book_id for item in items])


async def update_readlist(
    readlist_id: str,
    *,
    user_id: str = "default",
    name: str | None = None,
    summary: str | None = None,
    ordered: bool | None = None,
    book_ids: Sequence[str] | None = None,
) -> ReadListDto | None:
    now_iso = _now_iso()
    db = DatabaseManager()
    async with db.session_scope() as session:
        stmt = select(ReadList).where(ReadList.id == readlist_id, ReadList.user_id == user_id)
        row = (await session.exec(stmt)).first()
        if row is None:
            return None
        if name is not None:
            row.name = name.strip()
        if summary is not None:
            row.summary = summary
        if ordered is not None:
            row.ordered = ordered
        row.last_modified_date = now_iso

        if book_ids is not None:
            cleaned_ids = _dedupe_book_ids(book_ids)
            await session.exec(
                delete(ReadListItem).where(ReadListItem.readlist_id == readlist_id)  # type: ignore[arg-type]
            )
            for pos, bid in enumerate(cleaned_ids):
                session.add(ReadListItem(readlist_id=readlist_id, book_id=bid, position=pos))
            final_ids = cleaned_ids
        else:
            item_stmt = (
                select(ReadListItem)
                .where(ReadListItem.readlist_id == readlist_id)
                .order_by(ReadListItem.position.asc())  # type: ignore[attr-defined]
            )
            final_ids = [item.book_id for item in (await session.exec(item_stmt)).all()]

        await session.flush()
        return _readlist_to_dto(row, final_ids)


async def delete_readlist(readlist_id: str, *, user_id: str = "default") -> bool:
    db = DatabaseManager()
    async with db.session_scope() as session:
        stmt = select(ReadList).where(ReadList.id == readlist_id, ReadList.user_id == user_id)
        row = (await session.exec(stmt)).first()
        if row is None:
            return False
        await session.exec(
            delete(ReadListItem).where(ReadListItem.readlist_id == readlist_id)  # type: ignore[arg-type]
        )
        await session.exec(
            delete(ReadList).where(
                ReadList.id == readlist_id,  # type: ignore[arg-type]
                ReadList.user_id == user_id,  # type: ignore[arg-type]
            )
        )
        return True
