# pyright: reportUnnecessaryIsInstance=false

from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar
from urllib.parse import urlparse

from sqlmodel import select

from .._types.nhentai import CoverInfo, GalleryDetailResponse, GalleryTitle, PageInfo, TagResponse
from ..config import Config
from ..db import DatabaseManager
from ..models import Artist, Category, Character, Group, Language, Page, Parody, Series, Tag
from ..utils.logger import get_logger
from .singleton import Singleton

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

__all__ = ("GalleryInfoCache", "LRUCache", "MetadataCacheManager", "ThumbnailCache")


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


class GalleryInfoCache(LRUCache[int, GalleryDetailResponse], Singleton):
    """Cache for gallery information to avoid re-parsing the same data."""

    def __init__(self):
        super().__init__(max_size=getattr(Config, "gallery_cache_size", 100))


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


class MetadataCacheManager(Singleton):
    """persistent dynamic cache for genres and publishers with a configurable ttl"""

    def __init__(self) -> None:
        super().__init__()
        self._database = DatabaseManager()

    def save_series(self, detail: GalleryDetailResponse) -> None:
        with self._database.session_scope() as session:
            series_id = detail["id"]
            title_dict = detail.get("title", {})
            cover_dict = detail.get("cover", {})
            thumb_dict = detail.get("thumbnail", {})

            # check if series already exists
            stmt = select(Series).where(Series.id == series_id)
            series = session.exec(stmt).first()

            # get or create tags
            db_objs_by_relation = {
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
                tag_stmt = select(model_cls).where(model_cls.name == t_name)
                tag_obj = session.exec(tag_stmt).first()
                if not tag_obj:
                    tag_obj = model_cls(
                        id=t.get("id"),
                        name=t_name,
                        slug=t.get("slug", ""),
                        url=t.get("url", ""),
                        count=t.get("count", 0),
                        updated_at=time.time(),
                    )
                    session.add(tag_obj)
                else:
                    tag_obj.slug = t.get("slug", tag_obj.slug)
                    tag_obj.url = t.get("url", tag_obj.url)
                    tag_obj.count = t.get("count", tag_obj.count)
                    tag_obj.updated_at = time.time()
                db_objs_by_relation[relation_field].append(tag_obj)

            # get or create pages
            pages_list = detail.get("pages", [])
            # delete existing pages to avoid duplicates
            if series:
                page_delete_stmt = select(Page).where(Page.series_id == series_id)
                existing_pages = session.exec(page_delete_stmt).all()
                for ep in existing_pages:
                    session.delete(ep)

            db_pages = []
            for p in pages_list:
                page_obj = Page(
                    series_id=series_id,
                    number=p.get("number", 0),
                    path=p.get("path", ""),
                    width=p.get("width", 0),
                    height=p.get("height", 0),
                    thumbnail=p.get("thumbnail", ""),
                    thumbnail_width=p.get("thumbnail_width", 0),
                    thumbnail_height=p.get("thumbnail_height", 0),
                )
                db_pages.append(page_obj)
                session.add(page_obj)

            if series:
                series.media_id = detail.get("media_id", "")
                series.english_title = title_dict.get("english") or ""
                series.japanese_title = title_dict.get("japanese")
                series.pretty_title = title_dict.get("pretty")
                series.cover_path = cover_dict.get("path") or "cover.jpg"
                series.cover_width = cover_dict.get("width") or 0
                series.cover_height = cover_dict.get("height") or 0
                series.thumbnail_path = thumb_dict.get("path") or "thumb.jpg"
                series.thumbnail_width = thumb_dict.get("width") or 0
                series.thumbnail_height = thumb_dict.get("height") or 0
                series.scanlator = detail.get("scanlator") or ""
                series.upload_date = detail.get("upload_date", 0)
                series.num_pages = detail.get("num_pages", 0)
                series.num_favorites = detail.get("num_favorites", 0)
                series.updated_at = time.time()
                series.tags = db_objs_by_relation["tags"]
                series.artists = db_objs_by_relation["artists"]
                series.parodies = db_objs_by_relation["parodies"]
                series.characters = db_objs_by_relation["characters"]
                series.groups = db_objs_by_relation["groups"]
                series.languages = db_objs_by_relation["languages"]
                series.categories = db_objs_by_relation["categories"]
            else:
                series = Series(
                    id=series_id,
                    media_id=detail.get("media_id", ""),
                    english_title=title_dict.get("english") or "",
                    japanese_title=title_dict.get("japanese"),
                    pretty_title=title_dict.get("pretty"),
                    cover_path=cover_dict.get("path") or "cover.jpg",
                    cover_width=cover_dict.get("width") or 0,
                    cover_height=cover_dict.get("height") or 0,
                    thumbnail_path=thumb_dict.get("path") or "thumb.jpg",
                    thumbnail_width=thumb_dict.get("width") or 0,
                    thumbnail_height=thumb_dict.get("height") or 0,
                    scanlator=detail.get("scanlator") or "",
                    upload_date=detail.get("upload_date", 0),
                    num_pages=detail.get("num_pages", 0),
                    num_favorites=detail.get("num_favorites", 0),
                    created_at=time.time(),
                    updated_at=time.time(),
                    tags=db_objs_by_relation["tags"],
                    artists=db_objs_by_relation["artists"],
                    parodies=db_objs_by_relation["parodies"],
                    characters=db_objs_by_relation["characters"],
                    groups=db_objs_by_relation["groups"],
                    languages=db_objs_by_relation["languages"],
                    categories=db_objs_by_relation["categories"],
                )
                session.add(series)

            session.commit()

    def get_series(self, series_id: int, check_ttl: bool = True) -> GalleryDetailResponse | None:
        with self._database.session_scope() as session:
            stmt = select(Series).where(Series.id == series_id)
            series = session.exec(stmt).first()
            if not series:
                return None

            if check_ttl:
                now = time.time()
                if now - series.updated_at > Config.cache_ttl_seconds:
                    logger.debug("series %d database cache expired", series_id)
                    return None

            # reconstruct gallery detail response
            return _series_to_gallery_detail(series)

    def _save_tags(self, tags: list[str] | list[TagResponse], tag_type: str) -> None:
        if not tags:
            return
        with self._database.session_scope() as session:
            for item in tags:
                name = ""
                tag_id = None
                slug = ""
                url = ""
                count = 0
                if isinstance(item, str):
                    name = item
                elif isinstance(item, dict):
                    name = item.get("name", "")
                    tag_id = item.get("id")
                    slug = item.get("slug", "")
                    url = item.get("url", "")
                    count = item.get("count", 0)

                if not name:
                    continue

                model_cls, _ = TYPE_MAP.get(tag_type, (Tag, "tags"))
                stmt = select(model_cls).where(model_cls.name == name)
                existing = session.exec(stmt).first()
                if existing:
                    if tag_id is not None:
                        existing.id = tag_id
                    if slug:
                        existing.slug = slug
                    if url:
                        existing.url = url
                    if count:
                        existing.count = count
                    existing.updated_at = time.time()
                else:
                    new_tag = model_cls(id=tag_id, name=name, slug=slug, url=url, count=count, updated_at=time.time())
                    session.add(new_tag)
            session.commit()

    def get_genres(self) -> list[str] | None:
        with self._database.session_scope() as session:
            stmt = select(Category)
            results = session.exec(stmt).all()
            if not results:
                return None
            max_updated = max(r.updated_at for r in results)
            if time.time() - max_updated > Config.metadata_cache_ttl:
                logger.debug("genres metadata cache expired")
                return None
            return [r.name for r in results]

    def get_publishers(self) -> list[str] | None:
        with self._database.session_scope() as session:
            stmt = select(Group)
            results = session.exec(stmt).all()
            if not results:
                return None
            max_updated = max(r.updated_at for r in results)
            if time.time() - max_updated > Config.metadata_cache_ttl:
                logger.debug("publishers metadata cache expired")
                return None
            return [r.name for r in results]

    def add_genres(self, genres: list[str] | list[TagResponse]) -> None:
        self._save_tags(genres, "category")

    def add_publishers(self, publishers: list[str] | list[TagResponse]) -> None:
        self._save_tags(publishers, "group")

    def set_genres(self, genres: list[str] | list[TagResponse]) -> None:
        with self._database.session_scope() as session:
            stmt = select(Category)
            results = session.exec(stmt).all()
            for r in results:
                session.delete(r)
            session.commit()
        self._save_tags(genres, "category")

    def set_publishers(self, publishers: list[str] | list[TagResponse]) -> None:
        with self._database.session_scope() as session:
            stmt = select(Group)
            results = session.exec(stmt).all()
            for r in results:
                session.delete(r)
            session.commit()
        self._save_tags(publishers, "group")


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
