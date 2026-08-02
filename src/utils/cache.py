# pyright: reportUnnecessaryIsInstance=false

from __future__ import annotations

import json
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import urlparse

from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from sqlmodel import select

from ..config import Config
from ..db import DatabaseManager
from ..models import (
    Artist,
    Category,
    Character,
    DbObjsByRelation,
    Group,
    KeyValueData,
    Language,
    Page,
    Parody,
    Series,
    Tag,
)
from ..utils.logger import get_logger
from .singleton import Singleton

if TYPE_CHECKING:
    from sqlmodel.ext.asyncio.session import AsyncSession

    from .._types.nhentai import CoverInfo, GalleryDetailResponse, GalleryTitle, PageInfo, TagResponse
    from ..models.tag import TagBase

TYPE_MAP = {
    "tag": (Tag, "tags"),
    "artist": (Artist, "artists"),
    "parody": (Parody, "parodies"),
    "character": (Character, "characters"),
    "group": (Group, "groups"),
    "language": (Language, "languages"),
    "category": (Category, "categories"),
}

V = TypeVar("V")
K = TypeVar("K")

__all__ = ("LRUCache", "MetadataCacheManager", "ThumbnailCache")


logger = get_logger(__name__)


def extract_top_level_domain(url: str) -> str:
    try:
        parsed = urlparse(f"https://{url}" if not url.startswith(("http://", "https://")) else url)
        hostname = parsed.hostname or parsed.netloc

        if not hostname:
            return url

        # Handle IP addresses and localhost - return as-is
        if re.match(r"^(\d{1,3}\.){3}\d{1,3}$", hostname) or hostname in (
            "localhost",
            "127.0.0.1",
        ):
            return parsed.netloc or hostname

        # Split domain parts
        parts = hostname.split(".")
        if len(parts) < 2:
            return parsed.netloc or hostname

        # Extract top-level domain (last 2 parts for most cases)
        # Handle special cases like .co.uk, .com.au, etc.
        top_domain = (
            ".".join(parts[-3:])
            if len(parts) >= 3
            and parts[-2]
            in (
                "co",
                "com",
                "net",
                "org",
                "gov",
                "edu",
                "ac",
            )
            else ".".join(parts[-2:])
        )

        return top_domain

    except Exception:
        return url


def generate_cache_keys(url: str) -> tuple[str, str]:
    try:
        if url.startswith(("http://", "https://")):
            parsed = urlparse(url)
            domain = extract_top_level_domain(parsed.netloc)
            path = parsed.path
        else:
            # format: netloc/path
            parts = url.split("/", 1)
            if len(parts) == 1:
                domain = extract_top_level_domain(parts[0])
                path = "/"
            else:
                domain = extract_top_level_domain(parts[0])
                path = "/" + parts[1]

        domain_key = f"{domain}{path}"
        return domain_key, url

    except Exception:
        # fallback
        return url, url


@dataclass
class CacheEntry:
    data: bytes
    headers: dict[str, str]
    size: int
    created_at: float
    last_accessed: float
    access_count: int
    content_type: str | None = None

    def is_expired(self, ttl: float) -> bool:
        return time.time() - self.created_at > ttl

    def touch(self) -> None:
        self.last_accessed = time.time()
        self.access_count += 1


class LRUCache(OrderedDict[K, V]):
    """Thread-safe LRU cache with configurable size limit."""

    def __init__(self, max_size: int):
        super().__init__()
        self.max_size = max_size
        self._lock = threading.Lock()

    def get(self, key: K) -> V | None:  # pyright: ignore[reportIncompatibleMethodOverride]
        with self._lock:
            if key not in self:
                return None
            else:
                self.move_to_end(key)
                return self[key]

    def put(self, key: K, value: V) -> None:
        with self._lock:
            self[key] = value
            self.move_to_end(key)
            if len(self) > self.max_size:
                self.popitem(last=False)

    def remove(self, key: K) -> None:
        with self._lock:
            if key in self:
                del self[key]

    def clear(self) -> None:
        with self._lock:
            super().clear()


class ThumbnailCache(LRUCache[str, bytes], Singleton):
    """Cache for thumbnail images to avoid re-fetching the same content."""

    def __init__(self):
        super().__init__(max_size=getattr(Config, "thumbnail_cache_size", 200))

    def read(self, key: Path | str) -> bytes:
        key = Path(key)
        if content := self.get(key.name):
            return content

        if not key.exists():
            raise FileNotFoundError(f"Path {key} does not exist.")
        if not key.is_file():
            raise ValueError(f"Path {key} is not a file.")

        content = key.read_bytes()
        self.put(key.name, content)
        return content


class KeyValueCacheManager(Singleton):
    def __init__(self) -> None:
        super().__init__()
        self._database = DatabaseManager()

    async def put(
        self,
        key: str,
        value: str | Mapping[Any, Any] | Sequence[Any],
        ttl: float | None = Config.cache_ttl_seconds,
        type: str = "generic",
    ) -> None:
        if isinstance(value, (Mapping, Sequence)) and not isinstance(value, str):
            value = json.dumps(value)
            if type == "generic":
                type = "json"

        async with self._database.session_scope() as session:
            stmt = select(KeyValueData).where(KeyValueData.key == key, KeyValueData.type == type)
            cache_entry = (await session.exec(stmt)).first()
            if cache_entry:
                if cache_entry.type != type:
                    logger.warning(
                        "cache entry type mismatch for key %s: expected %s but got %s",
                        key,
                        cache_entry.type,
                        type,
                    )
                cache_entry.value = value
                cache_entry.ttl = ttl
                cache_entry.created_at = time.time()
                cache_entry.type = type
            else:
                entry = KeyValueData(
                    key=key,
                    value=value,
                    type=type,
                    ttl=ttl,
                    created_at=time.time(),
                )
                try:
                    async with session.begin_nested():
                        session.add(entry)
                        await session.flush()
                except IntegrityError:
                    cache_entry = (await session.exec(stmt)).first()
                    if cache_entry:
                        cache_entry.value = value
                        cache_entry.ttl = ttl
                        cache_entry.created_at = time.time()
                        cache_entry.type = type

    async def get(
        self, key: str, type: str = "generic", check_ttl: bool = True
    ) -> str | dict[Any, Any] | list[Any] | None:
        async with self._database.session_scope() as session:
            stmt = select(KeyValueData).where(KeyValueData.key == key, KeyValueData.type == type)
            cache_entry = (await session.exec(stmt)).first()
            if not cache_entry:
                return None
            if check_ttl:
                ttl_to_use = cache_entry.ttl
                # if ttl is -1 or None, it never expires
                if ttl_to_use is None or ttl_to_use == -1:
                    is_expired = False
                elif ttl_to_use == 0.0:
                    # fallback to global config ttl
                    is_expired = time.time() - cache_entry.created_at > Config.cache_ttl_seconds
                else:
                    # use the entry's custom ttl
                    is_expired = time.time() - cache_entry.created_at > ttl_to_use

                if is_expired:
                    logger.debug("custom cache entry %s of type %s expired", key, type)
                    return None

            value = cache_entry.value
            if cache_entry.type == "json":
                try:
                    value = json.loads(value)
                except json.JSONDecodeError:
                    logger.warning("failed to decode json cache entry %s of type %s", key, type)
            return value

    async def remove(self, key: str, type: str = "generic") -> None:
        async with self._database.session_scope() as session:
            await session.exec(
                delete(KeyValueData).where(KeyValueData.key == key, KeyValueData.type == type)  # type: ignore[arg-type]
            )

    async def clear(self, type: str = "generic") -> None:
        async with self._database.session_scope() as session:
            await session.exec(
                delete(KeyValueData).where(KeyValueData.type == type)  # type: ignore[arg-type]
            )

    async def discard_expired(self, type: str = "generic") -> None:
        async with self._database.session_scope() as session:
            stmt = select(KeyValueData).where(KeyValueData.type == type)
            cache_entries = (await session.exec(stmt)).all()
            now = time.time()
            expired_keys: list[str] = []
            for entry in cache_entries:
                ttl_to_use = entry.ttl
                if ttl_to_use is None or ttl_to_use == -1:
                    continue
                elif ttl_to_use == 0.0:
                    is_expired = now - entry.created_at > Config.cache_ttl_seconds
                else:
                    is_expired = now - entry.created_at > ttl_to_use

                if is_expired:
                    logger.debug("discarding expired custom cache entry %s of type %s", entry.key, type)
                    expired_keys.append(entry.key)

            if expired_keys:
                await session.exec(
                    delete(KeyValueData).where(
                        KeyValueData.type == type,  # type: ignore[arg-type]
                        KeyValueData.key.in_(expired_keys),  # type: ignore[arg-type]
                    )
                )


class MetadataCacheManager(Singleton):
    """persistent dynamic cache for genres and publishers with a configurable ttl"""

    def __init__(self) -> None:
        super().__init__()
        self._database = DatabaseManager()

    async def _upsert_tag(
        self,
        session: AsyncSession,
        model_cls: type[TagBase],
        name: str,
        tag_id: int | None = None,
        slug: str = "",
        url: str = "",
        count: int = 0,
    ) -> TagBase:
        stmt = select(model_cls).where(model_cls.name == name)
        tag_obj = (await session.exec(stmt)).first()
        if not tag_obj:
            tag_obj = model_cls(
                id=tag_id,
                name=name,
                slug=slug,
                url=url,
                count=count,
                updated_at=time.time(),
            )
            try:
                async with session.begin_nested():
                    session.add(tag_obj)
                    await session.flush()
            except IntegrityError:
                tag_obj = (await session.exec(stmt)).first()
                if tag_obj:
                    if tag_id is not None:
                        tag_obj.id = tag_id
                    if slug:
                        tag_obj.slug = slug
                    if url:
                        tag_obj.url = url
                    tag_obj.count = count
                    tag_obj.updated_at = time.time()
                else:
                    raise
        else:
            if tag_id is not None:
                tag_obj.id = tag_id
            if slug:
                tag_obj.slug = slug
            if url:
                tag_obj.url = url
            tag_obj.count = count
            tag_obj.updated_at = time.time()
        return tag_obj

    async def _harvest_tags_from_detail(self, session: AsyncSession, detail: GalleryDetailResponse) -> DbObjsByRelation:
        db_objs_by_relation: DbObjsByRelation = {
            "tags": [],
            "artists": [],
            "parodies": [],
            "characters": [],
            "groups": [],
            "languages": [],
            "categories": [],
        }
        tags_list = detail.get("tags", [])
        for t in tags_list:
            t_type = t.get("type", "tag")
            t_name = t.get("name", "")
            if not t_name:
                continue
            model_cls, relation_field = TYPE_MAP.get(t_type, (Tag, "tags"))
            tag_obj = await self._upsert_tag(
                session,
                model_cls,
                name=t_name,
                tag_id=t.get("id"),
                slug=t.get("slug", ""),
                url=t.get("url", ""),
                count=t.get("count", 0),
            )
            db_objs_by_relation[relation_field].append(tag_obj)
        return db_objs_by_relation

    async def _replace_series_pages(
        self, session: AsyncSession, series_id: int, pages_list: list[PageInfo]
    ) -> list[Page]:
        # delete existing pages and create new ones from the page list
        await session.exec(delete(Page).where(Page.series_id == series_id))  # type: ignore[arg-type]

        db_pages: list[Page] = []
        for p in pages_list:
            page_obj = Page.from_json(series_id, p)
            db_pages.append(page_obj)
            session.add(page_obj)
        return db_pages

    async def save_series(self, detail: GalleryDetailResponse) -> None:
        async with self._database.session_scope() as session:
            series_id = detail["id"]

            # check if series already exists with eager-loaded relationships
            stmt = (
                select(Series)
                .where(Series.id == series_id)
                .options(
                    selectinload(Series.tags),
                    selectinload(Series.artists),
                    selectinload(Series.parodies),
                    selectinload(Series.characters),
                    selectinload(Series.groups),
                    selectinload(Series.languages),
                    selectinload(Series.categories),
                    selectinload(Series.pages),
                )
            )
            series = (await session.exec(stmt)).first()

            # harvest tags and replace pages
            db_objs_by_relation = await self._harvest_tags_from_detail(session, detail)
            await self._replace_series_pages(session, series_id, detail.get("pages", []))

            if series:
                series.update_metadata(detail)
            else:
                series = Series.from_json(detail)
                try:
                    async with session.begin_nested():
                        session.add(series)
                        await session.flush()
                except IntegrityError:
                    series = (await session.exec(stmt)).first()
                    if series:
                        series.update_metadata(detail)

            if series:
                series.update_relations(db_objs_by_relation)

            await session.commit()

    async def get_series(self, series_id: int, check_ttl: bool = True) -> GalleryDetailResponse | None:
        async with self._database.session_scope() as session:
            stmt = (
                select(Series)
                .where(Series.id == series_id)
                .options(
                    selectinload(Series.tags),
                    selectinload(Series.artists),
                    selectinload(Series.parodies),
                    selectinload(Series.characters),
                    selectinload(Series.groups),
                    selectinload(Series.languages),
                    selectinload(Series.categories),
                    selectinload(Series.pages),
                )
            )
            series = (await session.exec(stmt)).first()
            if not series:
                return None

            if check_ttl:
                now = time.time()
                if now - series.updated_at > Config.cache_ttl_seconds:
                    logger.debug("series %d database cache expired", series_id)
                    return None

            # reconstruct gallery detail response
            return _series_to_gallery_detail(series)

    async def _save_tags_impl(self, session: AsyncSession, tags: list[str] | list[TagResponse], tag_type: str) -> None:
        model_cls, _ = TYPE_MAP.get(tag_type, (Tag, "tags"))
        for item in tags:
            if isinstance(item, str):
                await self._upsert_tag(session, model_cls, name=item)
            elif isinstance(item, dict):
                name = item.get("name", "")
                if not name:
                    continue
                await self._upsert_tag(
                    session,
                    model_cls,
                    name=name,
                    tag_id=item.get("id"),
                    slug=item.get("slug", ""),
                    url=item.get("url", ""),
                    count=item.get("count", 0),
                )

    async def _save_tags(self, tags: list[str] | list[TagResponse], tag_type: str) -> None:
        if not tags:
            return
        async with self._database.session_scope() as session:
            await self._save_tags_impl(session, tags, tag_type)

    async def get_genres(self) -> list[str] | None:
        async with self._database.session_scope() as session:
            stmt = select(Category)
            results = (await session.exec(stmt)).all()
            if not results:
                return None
            max_updated = max(r.updated_at for r in results)
            if time.time() - max_updated > Config.metadata_cache_ttl:
                logger.debug("genres metadata cache expired")
                return None
            return [r.name for r in results]

    async def get_publishers(self) -> list[str] | None:
        async with self._database.session_scope() as session:
            stmt = select(Group)
            results = (await session.exec(stmt)).all()
            if not results:
                return None
            max_updated = max(r.updated_at for r in results)
            if time.time() - max_updated > Config.metadata_cache_ttl:
                logger.debug("publishers metadata cache expired")
                return None
            return [r.name for r in results]

    async def add_genres(self, genres: list[str] | list[TagResponse]) -> None:
        await self._save_tags(genres, "category")

    async def add_publishers(self, publishers: list[str] | list[TagResponse]) -> None:
        await self._save_tags(publishers, "group")

    async def set_genres(self, genres: list[str] | list[TagResponse]) -> None:
        async with self._database.session_scope() as session:
            await session.exec(delete(Category))
            await self._save_tags_impl(session, genres, "category")

    async def set_publishers(self, publishers: list[str] | list[TagResponse]) -> None:
        async with self._database.session_scope() as session:
            await session.exec(delete(Group))
            await self._save_tags_impl(session, publishers, "group")


def _series_to_gallery_detail(series: Series) -> GalleryDetailResponse:
    title: GalleryTitle = {
        "english": series.english_title,
        "japanese": series.japanese_title,
        "pretty": series.pretty_title or series.english_title,
    }
    cover: CoverInfo = {
        "path": series.cover_path,
        "width": series.cover_width,
        "height": series.cover_height,
    }
    thumbnail: CoverInfo = {
        "path": series.thumbnail_path,
        "width": series.thumbnail_width,
        "height": series.thumbnail_height,
    }
    tags: list[TagResponse] = [
        *[t.to_json() for t in series.tags],
        *[t.to_json() for t in series.artists],
        *[t.to_json() for t in series.parodies],
        *[t.to_json() for t in series.characters],
        *[t.to_json() for t in series.groups],
        *[t.to_json() for t in series.languages],
        *[t.to_json() for t in series.categories],
    ]
    pages: list[PageInfo] = [
        {
            "number": p.number,
            "path": p.path,
            "width": p.width,
            "height": p.height,
            "thumbnail": p.thumbnail,
            "thumbnail_width": p.thumbnail_width,
            "thumbnail_height": p.thumbnail_height,
        }
        for p in sorted(series.pages, key=lambda x: x.number)
    ]

    detail: GalleryDetailResponse = {
        "id": series.id,
        "media_id": series.media_id,
        "title": title,
        "cover": cover,
        "thumbnail": thumbnail,
        "scanlator": series.scanlator or "",
        "upload_date": series.upload_date,
        "tags": tags,
        "num_pages": series.num_pages,
        "num_favorites": series.num_favorites,
    }
    if pages:
        detail["pages"] = pages
    return detail
