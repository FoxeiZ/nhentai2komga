# ruff: noqa: PTH123
from __future__ import annotations

import asyncio
import json
import os
import re
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Self, TypedDict, TypeVar, cast, overload

from .config import Config
from .enums import FileStatus
from .utils.logger import get_logger
from .utils.xml import ComicInfoDict, ComicInfoXML, XMLIOWriter

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine
    from typing import ClassVar

    from ._types.nhentai import GalleryDetailResponse, ParsedMangaTitle

    _Language = Literal["english", "japanese", "chinese", "korean"] | str
    _TitleDir = str


class SeriesMatchResult(TypedDict):
    kind: Literal["new_chapter", "in_series"]
    sameLanguage: bool
    localLanguages: list[str]
    chapterNumber: int
    localChapterCount: int
    matchedGalleryIds: dict[str, int]


__all__ = (
    "IMAGE_TYPE_MAPPING",
    "SUPPORTED_IMAGE_TYPES",
    "SUPPORTED_LANGUAGES",
    "CbzPageManifestEntry",
    "GalleryCbzFile",
    "GalleryScanner",
    "SeriesMatchResult",
    "UnsupportedLanguageError",
    "check_file_status",
    "check_file_status_gallery",
    "clean_and_parse_title",
    "clean_title",
    "find_series_match",
    "format_bytes",
    "image_sort_key",
    "make_gallery_path",
    "parse_manga_title",
    "remove_special_characters",
    "resolve_page_number",
    "rewrite_cbz_comic_info",
    "split_and_clean",
)

logger = get_logger(__name__)

SUPPORTED_LANGUAGES = ("english", "japanese", "chinese", "korean")


class UnsupportedLanguageError(ValueError):
    """Raised when a gallery language is not in SUPPORTED_LANGUAGES."""


IMAGE_TYPE_MAPPING = {
    "j": "jpg",
    "p": "png",
    "w": "webp",
    "g": "gif",
}
SUPPORTED_IMAGE_TYPES = (
    "jpg",
    "png",
    "webp",
    "gif",
)
IMAGE_MIME_MAPPING = {
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


@dataclass(eq=False, repr=False, slots=True)
class _GalleryPaginate:
    """Class to represent a paginated gallery."""

    page: int
    limit: int
    galleries: list[GalleryCbzFile]
    total: int


def _is_supported_image(name: str) -> bool:
    path = Path(name)
    return not name.endswith("/") and path.suffix.lower().lstrip(".") in SUPPORTED_IMAGE_TYPES


def image_sort_key(name: str) -> tuple[int, int, str]:
    """sort key that orders numeric image stems before non-numeric names"""
    stem = Path(name).stem
    if stem.isdigit():
        return (0, int(stem), name.lower())
    return (1, 0, name.lower())


def resolve_page_number(raw_number: object, fallback: int) -> int:
    if isinstance(raw_number, int) and not isinstance(raw_number, bool) and raw_number > 0:
        return raw_number
    return fallback


def format_bytes(num_bytes: int) -> str:
    """format a byte count using binary units"""
    if num_bytes <= 0:
        return "0 B"
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    value = float(num_bytes)
    for unit in units:
        if value < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{num_bytes} B"


@dataclass(frozen=True, slots=True)
class CbzPageManifestEntry:
    page: int
    file_name: str
    media_type: str
    size_bytes: int


class CbzPage:
    def __init__(self, name: str, data: bytes):
        p = Path(name)
        if not p.stem.isdigit():
            raise ValueError(f"Page filename stem '{p.stem}' is not numeric.")
        self.page: int = int(p.stem)
        self.mime = IMAGE_MIME_MAPPING.get(p.suffix.lower(), "application/octet-stream")
        self.data: bytes = data

    def __len__(self) -> int:
        return len(self.data)


T = TypeVar("T")
V = TypeVar("V")


class AutoDiscard[T, V]:
    _instances: ClassVar[set[Self]] = set()
    _lock = asyncio.Lock()
    _task_started = False
    _task: asyncio.Task[None] | None = None
    _sleeping_time: int = 60
    _logger = get_logger("AutoDiscard")

    def __init__(
        self,
        target: T,
        attr: str = "_pages",
        threshold: int = 600,
    ):
        self._target: T = target
        self._attr = attr
        self._threshold = threshold
        self._last_access = time.time()

        self._instances.add(self)
        if not self._task_started or not self._task or self._task.done():
            self._start_background_task()

    @property
    def threshold(self) -> int:
        return self._threshold

    @property
    def last_access(self) -> float:
        return self._last_access

    async def get(self) -> V | None:
        async with self._lock:
            if self not in self._instances:
                self._logger.debug(
                    "instance %s/%d not found in AutoDiscard instances.",
                    self,
                    id(self),
                )
                self._instances.add(self)

        self._last_access = time.time()
        return getattr(self._target, self._attr)

    async def set(self, value: V) -> None:
        self._last_access = time.time()
        setattr(self._target, self._attr, value)

    def discard(self):
        setattr(self._target, self._attr, None)

    @classmethod
    def _start_background_task(cls) -> None:
        if cls._task_started and cls._task and not cls._task.done():
            return
        cls._task_started = True

        async def run():
            cls._logger.info("AutoDiscard task started.")
            try:
                await asyncio.sleep(cls._sleeping_time)  # wait for the first run to avoid immediate discard
                while True:
                    await asyncio.sleep(cls._sleeping_time)
                    total_instances = len(cls._instances)
                    if total_instances == 0:
                        cls._logger.info("no instances to discard.")
                        continue

                    total_discarded = 0
                    now = time.time()
                    async with cls._lock:
                        for inst in list(cls._instances):
                            if (
                                getattr(inst._target, inst._attr, None) is not None
                                and now - inst._last_access > inst._threshold
                            ):
                                inst.discard()
                                # dereference to not keep track of the instance anymore
                                cls._instances.discard(inst)
                                total_discarded += 1

                    if total_discarded > 0:
                        cls._logger.info("discarded %d/%d instances.", total_discarded, total_instances)
            except asyncio.CancelledError:
                cls._logger.info("AutoDiscard task cancelled.")
                raise

        cls._task = asyncio.create_task(run(), name="AutoDiscardThread")

    @classmethod
    async def shutdown_all(cls) -> None:
        cls._instances.clear()
        task = cls._task
        cls._task = None
        cls._task_started = False
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def shutdown(self):
        self._logger.info(
            "Shutting down AutoDiscard instance %s/%d.",
            self,
            id(self),
        )
        self._instances.clear()
        if self._task:
            self._task.cancel()
            self._task = None
            self._task_started = False

    def __del__(self):
        instances = getattr(type(self), "_instances", None)
        if instances is not None:
            instances.discard(self)


class GalleryCbzFile:
    def __init__(self, path: Path | str, force_extract: bool = False):
        self.path: Path = Path(path)
        if not self.path.exists():
            raise FileNotFoundError(f"File {self.path} does not exist.")

        if not self.path.stem.isdigit():
            raise ValueError(f"Filename stem '{self.path.stem}' is not numeric and cannot be used as an ID.")
        self.id: int = int(self.path.stem)

        self._thumbnail_dir = Path(Config.cache_path) / "thumbnails"
        self._thumbnail: Path | None = None
        self._info_file: Path = self.path.with_suffix(".info.json")
        self._info: ComicInfoDict | None = None
        self._info_archive_sig: tuple[int, int] | None = None
        self._pages: list[CbzPage] | None = None
        self._pages_discard: AutoDiscard[Self, list[CbzPage]] | None = None
        self._force_extract: bool = force_extract

    def _archive_signature(self) -> tuple[int, int]:
        stat = self.path.stat()
        return (stat.st_mtime_ns, stat.st_size)

    def invalidate_info_cache(self) -> None:
        """clear cached ComicInfo metadata so the next read reloads from disk"""
        self._info = None
        self._info_archive_sig = None

    async def get_info(self) -> ComicInfoDict:
        """Get the info dictionary."""
        current_sig = await asyncio.to_thread(self._archive_signature)
        if self._info is None or self._force_extract or self._info_archive_sig != current_sig:
            self._info = await self._extract_info(force=self._force_extract)
        return self._info

    @property
    def info(self) -> ComicInfoDict:
        """Expose cached info for template compatibility."""
        return self._info or {}

    @property
    def thumbnail_dir(self) -> Path:
        """Get the directory of the thumbnail image."""
        if not self._thumbnail_dir.exists():
            self._thumbnail_dir.mkdir(parents=True, exist_ok=True)
        return self._thumbnail_dir

    async def get_thumbnail(self) -> Path:
        """Get or extract the thumbnail image path."""
        thumbnail = self.thumbnail
        if not thumbnail.exists():
            self._thumbnail = await self._extract_thumbnail()
        return self._thumbnail or thumbnail

    @property
    def thumbnail(self) -> Path:
        """Get the thumbnail image path."""
        if self._thumbnail is not None:
            return self._thumbnail

        thumb = next(self.thumbnail_dir.glob(f"{self.id}.*"), None)
        if thumb is not None:
            self._thumbnail = thumb
            return thumb

        return self.thumbnail_dir / f"{self.id}.jpg"

    async def get_page_manifest(self) -> list[CbzPageManifestEntry]:
        """read page filenames, MIME types, and uncompressed sizes from the ZIP central directory"""

        def _read_manifest() -> list[CbzPageManifestEntry]:
            with zipfile.ZipFile(self.path, "r") as zip_file:
                entries: list[CbzPageManifestEntry] = []
                for info in zip_file.infolist():
                    name = info.filename
                    if not _is_supported_image(name):
                        continue
                    p = Path(name)
                    if not p.stem.isdigit():
                        logger.warning("skipping non-numeric page entry '%s' in %s", name, self.path)
                        continue
                    mime = IMAGE_MIME_MAPPING.get(p.suffix.lower(), "application/octet-stream")
                    entries.append(
                        CbzPageManifestEntry(
                            page=int(p.stem),
                            file_name=p.name,
                            media_type=mime,
                            size_bytes=info.file_size,
                        )
                    )
                entries.sort(key=lambda e: e.page)
                return entries

        return await asyncio.to_thread(_read_manifest)

    async def get_pages(self) -> list[CbzPage]:
        """Get the list of pages in the CBZ file."""
        if self._pages_discard is None:
            self._pages_discard = AutoDiscard(self, "_pages", threshold=600)

        if self._pages is None:
            self._pages = await self._extract_pages()
            await self._pages_discard.set(self._pages)

        return await self._pages_discard.get() or []

    async def read_page(self, page: int) -> CbzPage:
        pages = await self.get_pages()
        if not (1 <= page <= len(pages)):
            raise ValueError(f"Page {page} is out of range for this CBZ file.")
        return pages[page - 1]

    def _read_fresh_info_cache(self, archive_sig: tuple[int, int]) -> ComicInfoDict | None:
        if not self._info_file.exists():
            return None
        try:
            cache_stat = self._info_file.stat()
            with open(self._info_file, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("ignoring unreadable info cache %s: %s", self._info_file, e)
            return None

        if isinstance(raw, dict) and "_archive_mtime_ns" in raw and "info" in raw:
            info_obj: object = raw.get("info")  # type: ignore[reportUnknownVariableType]
            if (
                raw.get("_archive_mtime_ns") == archive_sig[0]
                and raw.get("_archive_size") == archive_sig[1]
                and isinstance(info_obj, dict)
            ):
                return cast("ComicInfoDict", info_obj)
            return None

        # legacy flat ComicInfoDict cache: valid only when not older than archive mtime
        if isinstance(raw, dict) and cache_stat.st_mtime_ns >= archive_sig[0]:
            return raw  # type: ignore[return-value]
        return None

    async def _extract(self, only_if_missing: bool = True, force: bool = False) -> None:
        """Extract necessary files from the archive. Only called if all the files are missing."""
        if not self.path.exists():
            raise FileNotFoundError(f"File {self.path} does not exist.")

        should_force = force or self._force_extract
        archive_sig = await asyncio.to_thread(self._archive_signature)
        cached_info = None if should_force else await asyncio.to_thread(self._read_fresh_info_cache, archive_sig)

        thumbnail = await self.get_thumbnail()
        if (only_if_missing and not should_force) and cached_info is not None and thumbnail.exists():
            self._info = cached_info
            self._info_archive_sig = archive_sig
            return

        zip_file = await asyncio.to_thread(zipfile.ZipFile, self.path, "r")
        try:
            if cached_info is None or should_force:
                self._info = await self._extract_info(zip_file=zip_file, force=should_force)
            else:
                self._info = cached_info
                self._info_archive_sig = archive_sig

            if not thumbnail.exists():
                await self._extract_thumbnail(zip_file=zip_file)
        finally:
            await asyncio.to_thread(zip_file.close)

    async def _extract_thumbnail(self, *, zip_file: zipfile.ZipFile | None = None) -> Path:
        """Extract the first image from the CBZ file as a thumbnail."""
        if self._thumbnail:
            return self._thumbnail
        thumbnail_path = next(self.thumbnail_dir.glob(f"{self.id}.*"), None)
        if thumbnail_path:
            return thumbnail_path

        zip_close = False
        if not zip_file:
            if not self.path.exists():
                raise FileNotFoundError(f"File {self.path} does not exist.")
            zip_file = await asyncio.to_thread(zipfile.ZipFile, self.path, "r")
            zip_close = True

        try:

            def _get_names():
                namelist = zip_file.namelist()
                return sorted((name for name in namelist if _is_supported_image(name)), key=image_sort_key)

            names = await asyncio.to_thread(_get_names)
            if not names:
                raise FileNotFoundError(
                    f"No supported image files found in {self.path}. Supported types: {SUPPORTED_IMAGE_TYPES}"
                )

            p = Path(names[0])
            thumbnail_path = self.thumbnail_dir / f"{self.id}{p.suffix.lower()}"

            def _write_thumbnail():
                with (
                    zip_file.open(names[0]) as source,
                    open(thumbnail_path, "wb") as target,
                ):
                    target.write(source.read())

            await asyncio.to_thread(_write_thumbnail)
            return thumbnail_path
        finally:
            if zip_close:
                await asyncio.to_thread(zip_file.close)

    async def _extract_info(self, *, zip_file: zipfile.ZipFile | None = None, force: bool = False) -> ComicInfoDict:
        should_force = force or self._force_extract
        archive_sig = await asyncio.to_thread(self._archive_signature)

        if not should_force:
            if self._info is not None and self._info_archive_sig == archive_sig:
                return self._info

            cached_info = await asyncio.to_thread(self._read_fresh_info_cache, archive_sig)
            if cached_info is not None:
                self._info = cached_info
                self._info_archive_sig = archive_sig
                return cached_info

        close_zip = False
        if not zip_file:
            if not self.path.exists():
                raise FileNotFoundError(f"File {self.path} does not exist.")
            zip_file = await asyncio.to_thread(zipfile.ZipFile, self.path, "r")
            close_zip = True

        try:

            def _read_xml():
                info: ComicInfoDict = {}
                if "ComicInfo.xml" in zip_file.namelist():
                    with zip_file.open("ComicInfo.xml") as source:
                        xml_content = source.read().decode("utf-8")
                    comic_info = ComicInfoXML.from_string(xml_content)
                    info = comic_info.to_dict()
                return info

            info = await asyncio.to_thread(_read_xml)
        finally:
            if close_zip:
                await asyncio.to_thread(zip_file.close)

        if info:
            payload = {
                "_archive_mtime_ns": archive_sig[0],
                "_archive_size": archive_sig[1],
                "info": info,
            }

            def _write_json():
                with open(self._info_file, "w", encoding="utf-8") as f:
                    json.dump(payload, f, indent=4)

            await asyncio.to_thread(_write_json)
            self._info = info
            self._info_archive_sig = archive_sig
            return info

        raise FileNotFoundError(
            f"No ComicInfo.xml found in {self.path}. Please ensure the file is a valid CBZ archive."
        )

    async def _extract_pages(self) -> list[CbzPage]:
        if self._pages is not None:
            return self._pages

        def _read_pages():
            with zipfile.ZipFile(self.path, "r") as zip_file:
                namelist = zip_file.namelist()
                if "ComicInfo.xml" in namelist:
                    namelist.remove("ComicInfo.xml")
                pages: list[CbzPage] = []
                for name in namelist:
                    if not _is_supported_image(name):
                        continue
                    if not Path(name).stem.isdigit():
                        logger.warning("skipping non-numeric page entry '%s' in %s", name, self.path)
                        continue
                    pages.append(CbzPage(name, zip_file.read(name)))
                return sorted(pages, key=lambda p: p.page)

        self._pages = await asyncio.to_thread(_read_pages)
        return self._pages

    def __bool__(self) -> bool:
        # unloaded pages make __len__ return 0
        return True

    def __len__(self) -> int:
        """
        Note: This cannot be async, so it returns 0 if pages not loaded

        #### Callers should use: len(await gallery.get_pages()) or `self.get_page_count()` instead
        """
        if self._pages is None:
            return 0
        return len(self._pages)

    async def get_page_count(self) -> int:
        """Get the number of pages in the CBZ file."""
        pages = await self.get_pages()
        return len(pages)

    def __eq__(self, value: object) -> bool:
        if not isinstance(value, GalleryCbzFile):
            return False
        return self.path == value.path

    def __hash__(self) -> int:
        return hash(self.path)

    def __ne__(self, value: object) -> bool:
        if not isinstance(value, GalleryCbzFile):
            return True
        return self.path != value.path


@dataclass(eq=False, repr=False, slots=True)
class _GalleryDir:
    path: Path
    files: list[GalleryCbzFile]

    @property
    def count(self) -> int:
        """Get the number of files in the directory."""
        return len(self.files)


class _GalleryScanner:
    __slots__ = (
        "_chapter_files",
        "_dir_chapters",
        "_dir_keys",
        "_dir_partial_ids",
        "_folder_index",
        "_gallery_dirs",
        "_partial_ids",
        "_scan_lock",
        "_series_index",
        "last_scanned",
        "path",
    )

    def __init__(self, init_path: Path | str):
        """Initialize the directory scanner."""
        self.last_scanned: datetime | None = None
        self.path: Path = init_path if isinstance(init_path, Path) else Path(init_path)

        self._gallery_dirs: dict[_Language, dict[_TitleDir, list[GalleryCbzFile]]] = {}
        self._chapter_files: dict[int, GalleryCbzFile] = {}
        self._dir_chapters: dict[_Language, dict[_TitleDir, dict[int, int]]] = {}
        self._dir_keys: dict[_Language, dict[_TitleDir, tuple[set[str], set[str]]]] = {}
        self._dir_partial_ids: dict[_Language, dict[_TitleDir, set[int]]] = {}
        self._folder_index: dict[_Language, dict[str, set[_TitleDir]]] = {}
        self._series_index: dict[_Language, dict[str, set[_TitleDir]]] = {}
        self._partial_ids: dict[int, set[tuple[_Language, _TitleDir]]] = {}
        self._scan_lock: asyncio.Lock = asyncio.Lock()

    @property
    def should_scan(self) -> bool:
        """Check if the directory should be scanned again."""
        if not self._gallery_dirs or not self.last_scanned:
            return True
        return (datetime.now() - self.last_scanned).total_seconds() > 3600

    async def _ensure_scanned(self) -> None:
        if not self.should_scan:
            return
        async with self._scan_lock:
            if self.should_scan:
                await self._scan_unlocked(self.path)

    def _deindex_dir(self, lang: _Language, dir_name: _TitleDir) -> None:
        old_keys = self._dir_keys.get(lang, {}).pop(dir_name, None)
        if old_keys is not None:
            folder_keys, series_keys = old_keys
            folder_map = self._folder_index.get(lang)
            if folder_map is not None:
                for key in folder_keys:
                    dirs = folder_map.get(key)
                    if dirs is not None:
                        dirs.discard(dir_name)
                        if not dirs:
                            del folder_map[key]
            series_map = self._series_index.get(lang)
            if series_map is not None:
                for key in series_keys:
                    dirs = series_map.get(key)
                    if dirs is not None:
                        dirs.discard(dir_name)
                        if not dirs:
                            del series_map[key]

        chapters_map = self._dir_chapters.get(lang)
        if chapters_map is not None:
            chapters_map.pop(dir_name, None)

        old_partials = self._dir_partial_ids.get(lang, {}).pop(dir_name, None)
        if old_partials is not None:
            dir_token = (lang, dir_name)
            for gid in old_partials:
                owners = self._partial_ids.get(gid)
                if owners is not None:
                    owners.discard(dir_token)
                    if not owners:
                        del self._partial_ids[gid]

    def _index_dir(
        self,
        lang: _Language,
        dir_name: _TitleDir,
        chapter_files: list[GalleryCbzFile],
        infos: list[ComicInfoDict | BaseException],
        partial_ids: set[int],
    ) -> None:
        self._deindex_dir(lang, dir_name)

        if partial_ids:
            self._dir_partial_ids.setdefault(lang, {})[dir_name] = partial_ids
            dir_token = (lang, dir_name)
            for gid in partial_ids:
                self._partial_ids.setdefault(gid, set()).add(dir_token)

        if not chapter_files:
            return

        chapters: dict[int, int] = {}
        series_keys: set[str] = set()
        for chapter_file, info in zip(chapter_files, infos, strict=False):
            if isinstance(info, BaseException):
                chapters.setdefault(1, chapter_file.id)
                continue
            number = info.get("number")
            chapter_num = number if isinstance(number, int) else 1
            chapters.setdefault(chapter_num, chapter_file.id)
            series_keys.update(_title_keys(info.get("series")))

        folder_keys = _title_keys(dir_name)
        self._dir_chapters.setdefault(lang, {})[dir_name] = chapters
        self._dir_keys.setdefault(lang, {})[dir_name] = (folder_keys, series_keys)

        folder_map = self._folder_index.setdefault(lang, {})
        for key in folder_keys:
            folder_map.setdefault(key, set()).add(dir_name)

        series_map = self._series_index.setdefault(lang, {})
        for key in series_keys:
            series_map.setdefault(key, set()).add(dir_name)

    async def gallery_dirs(
        self,
    ) -> dict[_Language, dict[_TitleDir, list[GalleryCbzFile]]]:
        """Get the scanned directories."""
        await self._ensure_scanned()
        return self._gallery_dirs

    async def chapter_files(self) -> dict[int, GalleryCbzFile]:
        """Get the scanned chapter files, relative to gallery dir."""
        await self._ensure_scanned()
        return self._chapter_files

    async def _scan_gallery_dir_entries(self, path: str | Path) -> tuple[list[GalleryCbzFile], set[int]]:
        path = Path(path)
        if not path.is_dir():
            return [], set()

        def _scan() -> tuple[list[str], set[int]]:
            cbz_paths: list[str] = []
            partial_ids: set[int] = set()
            for entry in os.scandir(path):
                if entry.is_file() and entry.name.lower().endswith(".cbz"):
                    cbz_paths.append(entry.path)
                elif entry.is_dir() and entry.name.isdigit():
                    partial_ids.add(int(entry.name))
            return cbz_paths, partial_ids

        paths, partial_ids = await asyncio.to_thread(_scan)
        cbz_files: list[GalleryCbzFile] = []
        for entry_path in paths:
            try:
                cbz = GalleryCbzFile(entry_path)
            except (ValueError, OSError) as e:
                logger.warning("skipping invalid CBZ entry '%s': %s", entry_path, e)
                continue
            self._chapter_files[cbz.id] = cbz
            cbz_files.append(cbz)
        return cbz_files, partial_ids

    def add_gallery_dir(self, lang: _Language, dir_name: _TitleDir) -> Callable[[], Coroutine[None, None, None]]:
        """Only an entry for the directory for future use."""
        if lang not in self._gallery_dirs:
            self._gallery_dirs[lang] = {}

        if dir_name not in self._gallery_dirs[lang]:
            self._gallery_dirs[lang][dir_name] = []

        return lambda: self.scan_gallery_dir(lang, dir_name, sort=False)

    async def refresh_cbz_dir(self, cbz_path: Path) -> None:
        """Re-scan and re-index the directory containing a rewritten CBZ."""
        dir_name = cbz_path.parent.name
        lang = cbz_path.parent.parent.name.lower()
        if lang not in SUPPORTED_LANGUAGES or not self._gallery_dirs:
            return
        async with self._scan_lock:
            await self._scan_gallery_dir_unlocked(lang, dir_name, sort=False)

    async def scan_gallery_dir(self, lang: _Language, dir_name: _TitleDir, *, sort: bool = True) -> None:
        """Add a scanned directory to the internal storage."""
        async with self._scan_lock:
            await self._scan_gallery_dir_unlocked(lang, dir_name, sort=sort)

    async def _scan_gallery_dir_unlocked(self, lang: _Language, dir_name: _TitleDir, *, sort: bool = True) -> None:
        if lang not in self._gallery_dirs:
            self._gallery_dirs[lang] = {}

        dir_path = Path(self.path) / lang / dir_name
        if not dir_path.is_dir():
            self.remove_gallery_dir(lang, dir_name)
            return

        # remove stale chapter file mappings before rescanning
        if prev_files := self._gallery_dirs.get(lang, {}).get(dir_name):
            for file in prev_files:
                self._chapter_files.pop(file.id, None)

        chapter_files, partial_ids = await self._scan_gallery_dir_entries(dir_path)
        if not chapter_files:
            self._gallery_dirs[lang].pop(dir_name, None)
            self._index_dir(lang, dir_name, [], [], partial_ids)
            return

        results = await asyncio.gather(*(g.get_info() for g in chapter_files), return_exceptions=True)
        gallery_info_pairs: list[tuple[GalleryCbzFile, ComicInfoDict | BaseException]] = []
        for chapter, result in zip(chapter_files, results, strict=False):
            if isinstance(result, BaseException):
                logger.warning("failed to read info for CBZ '%s': %s", chapter.path, result)
            gallery_info_pairs.append((chapter, result))

        def _sort_key(pair: tuple[GalleryCbzFile, ComicInfoDict | BaseException]) -> int:
            info = pair[1]
            if not isinstance(info, BaseException):
                number = info.get("number")
                if isinstance(number, int) and number:
                    return number
            return pair[0].id or 0

        gallery_info_pairs.sort(key=_sort_key)
        sorted_files = [pair[0] for pair in gallery_info_pairs]
        sorted_infos = [pair[1] for pair in gallery_info_pairs]
        self._gallery_dirs[lang][dir_name] = sorted_files
        self._index_dir(lang, dir_name, sorted_files, sorted_infos, partial_ids)

        if sort:
            self._gallery_dirs[lang] = dict(sorted(self._gallery_dirs[lang].items(), key=lambda item: item[0]))

    def remove_gallery_dir(self, lang: _Language, dir_name: _TitleDir) -> bool:
        """Remove a gallery directory from the internal storage."""
        self._deindex_dir(lang, dir_name)

        if lang not in self._gallery_dirs:
            return False

        if dir_name not in self._gallery_dirs[lang]:
            return False

        for file in self._gallery_dirs[lang][dir_name]:
            if file.id in self._chapter_files:
                del self._chapter_files[file.id]

        del self._gallery_dirs[lang][dir_name]
        return True

    def clear_gallery_dirs(self) -> None:
        """Clear all gallery directories from the internal storage."""
        self._gallery_dirs.clear()
        self._chapter_files.clear()
        self._dir_chapters.clear()
        self._dir_keys.clear()
        self._dir_partial_ids.clear()
        self._folder_index.clear()
        self._series_index.clear()
        self._partial_ids.clear()
        self.last_scanned = None

    async def scan(self, path: Path) -> None:
        """Scan the directory and store its path."""
        async with self._scan_lock:
            await self._scan_unlocked(path)

    async def _scan_unlocked(self, path: Path) -> None:
        if not path.is_dir():
            return

        try:

            def _scan_languages():
                entries: list[tuple[str, str]] = []
                for lang_entry in os.scandir(path):
                    le_name = lang_entry.name.lower()
                    if lang_entry.is_dir() and le_name in SUPPORTED_LANGUAGES:
                        entries.append((le_name, lang_entry.path))
                return entries

            lang_entries = await asyncio.to_thread(_scan_languages)
            seen_langs = {le_name for le_name, _ in lang_entries}

            for existing_lang in list(self._gallery_dirs.keys()):
                if existing_lang not in seen_langs:
                    for existing_dir in list(self._gallery_dirs[existing_lang].keys()):
                        self.remove_gallery_dir(existing_lang, existing_dir)
                    self._gallery_dirs.pop(existing_lang, None)
                    self._dir_partial_ids.pop(existing_lang, None)
                    self._folder_index.pop(existing_lang, None)
                    self._series_index.pop(existing_lang, None)

            for le_name, le_path in lang_entries:
                try:
                    # preserve actual on-disk directory names
                    def _scan_subdirs(lang_path: str) -> list[tuple[str, float]]:
                        entries: list[tuple[str, float]] = []
                        for sub_entry in os.scandir(lang_path):
                            se_name = sub_entry.name
                            if sub_entry.is_dir() and not se_name.startswith("."):
                                entries.append((se_name, sub_entry.stat().st_mtime))
                        return entries

                    sub_entries = await asyncio.to_thread(_scan_subdirs, le_path)
                    seen_dirs = {se_name for se_name, _ in sub_entries}

                    known_dirs = set(self._gallery_dirs.get(le_name, {}).keys()) | set(
                        self._dir_partial_ids.get(le_name, {}).keys()
                    )
                    for existing_dir in list(known_dirs):
                        if existing_dir not in seen_dirs:
                            self.remove_gallery_dir(le_name, existing_dir)

                    for se_name, mtime in sub_entries:
                        if se_name in self._gallery_dirs.get(le_name, {}) and (
                            self.last_scanned  # yes scanned
                            and datetime.fromtimestamp(mtime)
                            <= self.last_scanned  # and modification time is NOT greater than last scanned time
                        ):
                            continue
                        await self._scan_gallery_dir_unlocked(le_name, se_name, sort=False)

                except (OSError, PermissionError):
                    continue  # skip dir if no access
        except (OSError, PermissionError) as e:
            has_dirs = await asyncio.to_thread(lambda: any(entry.is_dir() for entry in os.scandir(path)))
            if not has_dirs:
                raise FileNotFoundError(f"No directories found in {path}.") from e
            if not self._gallery_dirs:
                raise FileNotFoundError(f"No galleries found in {path}.") from e

        for lang_entry in self._gallery_dirs:
            self._gallery_dirs[lang_entry] = dict(
                sorted(self._gallery_dirs[lang_entry].items(), key=lambda item: item[0])
            )

        self.last_scanned = datetime.now()

    def _find_matching_dirs_from_index(
        self, gallery_title: ParsedMangaTitle, lang: str
    ) -> list[tuple[_TitleDir, list[GalleryCbzFile]]]:
        lang_dirs = self._gallery_dirs.get(lang)
        if not lang_dirs:
            return []

        main_keys = _title_keys(gallery_title["main_title"])
        if main_keys:
            folder_map = self._folder_index.get(lang, {})
            matched_names: set[_TitleDir] = set()
            for key in main_keys:
                if names := folder_map.get(key):
                    matched_names.update(names)
            if matched_names:
                return [(name, lang_dirs[name]) for name in sorted(matched_names) if lang_dirs.get(name)]

        eng_keys = _title_keys(gallery_title.get("english_title"))
        if eng_keys:
            series_map = self._series_index.get(lang, {})
            matched_names = set()
            for key in eng_keys:
                if names := series_map.get(key):
                    matched_names.update(names)
            if matched_names:
                return [(name, lang_dirs[name]) for name in sorted(matched_names) if lang_dirs.get(name)]

        return []

    async def find_matching_dirs(
        self, gallery_title: ParsedMangaTitle, lang: str
    ) -> list[tuple[_TitleDir, list[GalleryCbzFile]]]:
        """Find directories matching main_title or english_title via the in-memory index."""
        await self._ensure_scanned()
        return self._find_matching_dirs_from_index(gallery_title, lang)

    def _scan_other_language_dirs(
        self, gallery_title: ParsedMangaTitle, normalized_lang: str
    ) -> tuple[dict[str, int], int, list[str], int]:
        if not _title_keys(gallery_title["main_title"]) and not _title_keys(gallery_title.get("english_title")):
            return {}, 0, [], 0

        chapter_number = gallery_title["chapter_number"]
        other_matched_ids: dict[str, int] = {}
        other_chapter_count = 0
        other_all_langs: list[str] = []
        other_all_count = 0

        for lang in SUPPORTED_LANGUAGES:
            if lang == normalized_lang:
                continue
            other_dirs = self._find_matching_dirs_from_index(gallery_title, lang)
            if not other_dirs:
                continue
            lang_chapters = self._dir_chapters.get(lang, {})
            lang_matched_id: int | None = None
            lang_count = 0
            for name, files in other_dirs:
                dir_chapters = lang_chapters.get(name, {})
                if lang_matched_id is None and chapter_number in dir_chapters:
                    lang_matched_id = dir_chapters[chapter_number]
                lang_count += len(files)
            other_all_langs.append(lang)
            other_all_count += lang_count
            if lang_matched_id is not None:
                other_chapter_count += lang_count
                other_matched_ids[lang] = lang_matched_id

        return other_matched_ids, other_chapter_count, other_all_langs, other_all_count

    def _build_series_match_from_index(
        self,
        gallery_title: ParsedMangaTitle,
        normalized_lang: str,
        *,
        other_scan: tuple[dict[str, int], int, list[str], int] | None = None,
    ) -> SeriesMatchResult | None:
        if not _title_keys(gallery_title["main_title"]) and not _title_keys(gallery_title.get("english_title")):
            return None

        chapter_number = gallery_title["chapter_number"]
        same_count = 0

        if normalized_lang in SUPPORTED_LANGUAGES:
            same_dirs = self._find_matching_dirs_from_index(gallery_title, normalized_lang)
            if same_dirs:
                same_matched_id: int | None = None
                lang_chapters = self._dir_chapters.get(normalized_lang, {})
                for name, files in same_dirs:
                    dir_chapters = lang_chapters.get(name, {})
                    if same_matched_id is None and chapter_number in dir_chapters:
                        same_matched_id = dir_chapters[chapter_number]
                    same_count += len(files)
                if same_matched_id is not None:
                    return {
                        "kind": "in_series",
                        "sameLanguage": True,
                        "localLanguages": [normalized_lang],
                        "chapterNumber": chapter_number,
                        "localChapterCount": same_count,
                        "matchedGalleryIds": {normalized_lang: same_matched_id},
                    }

        other_matched_ids, other_chapter_count, other_all_langs, other_all_count = (
            other_scan if other_scan is not None else self._scan_other_language_dirs(gallery_title, normalized_lang)
        )

        if other_matched_ids:
            return {
                "kind": "in_series",
                "sameLanguage": False,
                "localLanguages": list(other_matched_ids.keys()),
                "chapterNumber": chapter_number,
                "localChapterCount": other_chapter_count,
                "matchedGalleryIds": {},
            }

        if same_count:
            return {
                "kind": "new_chapter",
                "sameLanguage": True,
                "localLanguages": [normalized_lang],
                "chapterNumber": chapter_number,
                "localChapterCount": same_count,
                "matchedGalleryIds": {},
            }

        if other_all_count:
            return {
                "kind": "new_chapter",
                "sameLanguage": False,
                "localLanguages": other_all_langs,
                "chapterNumber": chapter_number,
                "localChapterCount": other_all_count,
                "matchedGalleryIds": {},
            }

        return None

    async def resolve_status_and_series_match(
        self,
        gallery_id: int,
        gallery_title: ParsedMangaTitle,
        gallery_language: str,
    ) -> tuple[FileStatus, SeriesMatchResult | None, dict[str, int]]:
        """resolve local file status, series match, and sibling language ids from memory"""
        await self._ensure_scanned()

        normalized_lang = gallery_language.strip().lower()
        other_scan = self._scan_other_language_dirs(gallery_title, normalized_lang)
        other_language_ids = {lang: gid for lang, gid in other_scan[0].items() if gid != gallery_id}

        if gallery_id in self._chapter_files:
            return FileStatus.CONVERTED, None, other_language_ids

        if gallery_id in self._partial_ids:
            return FileStatus.MISSING, None, other_language_ids

        series_match = self._build_series_match_from_index(
            gallery_title,
            normalized_lang,
            other_scan=other_scan,
        )
        if normalized_lang not in SUPPORTED_LANGUAGES:
            return FileStatus.NOT_FOUND, series_match, other_language_ids

        if series_match is not None and not series_match["sameLanguage"]:
            return FileStatus.IN_DIFF_LANG, series_match, other_language_ids

        return FileStatus.NOT_FOUND, series_match, other_language_ids

    async def contains(self, lang: _Language, dir_name: _TitleDir) -> _GalleryDir | None:
        """Check if the scanned directories contain a specific file."""
        gallery_dirs = await self.gallery_dirs()
        if not gallery_dirs or lang not in gallery_dirs:
            return None

        lang_dirs = gallery_dirs[lang]
        if gallery_dir := lang_dirs.get(dir_name):
            return _GalleryDir(path=Path(self.path) / lang / dir_name, files=gallery_dir)

        target_norm = _normalize_folder_key(dir_name)
        if not target_norm:
            return None
        candidates = self._folder_index.get(lang, {}).get(target_norm)
        if candidates:
            for existing_name in sorted(candidates):
                files = lang_dirs.get(existing_name)
                if files and _normalize_folder_key(existing_name) == target_norm:
                    return _GalleryDir(path=Path(self.path) / lang / existing_name, files=files)
        return None

    async def get_gallery_paginate(self, lang: _Language, limit: int = 20, page: int = 1) -> _GalleryPaginate:
        """Get paginated gallery files for a specific language."""
        gallery_dirs = await self.gallery_dirs()
        galleries = gallery_dirs.get(lang, {})
        if not galleries:
            return _GalleryPaginate(page=page, limit=limit, galleries=[], total=0)

        paginated_galleries = islice(galleries.items(), (page - 1) * limit, page * limit)
        total = len(galleries)
        selected = [files[0] for _, files in paginated_galleries if files]

        if selected:
            await asyncio.gather(*(gallery.get_thumbnail() for gallery in selected), return_exceptions=True)

        return _GalleryPaginate(
            page=page,
            limit=limit,
            galleries=selected,
            total=total,
        )

    async def get_chapter_file(self, gallery_id: int) -> GalleryCbzFile | None:
        """Get a chapter file by its ID."""
        return (await self.chapter_files()).get(gallery_id)

    async def get_all_chapter_files(self) -> list[GalleryCbzFile]:
        """return all scanned CBZ files sorted by gallery id descending"""
        files = list((await self.chapter_files()).values())
        files.sort(key=lambda cbz: cbz.id, reverse=True)
        return files

    async def get_gallery_series(self, name: str) -> list[GalleryCbzFile]:
        """Get a list of gallery files that match the series name."""
        if not name:
            return []

        target = name.strip()
        target_lower = target.lower()
        for dirs in (await self.gallery_dirs()).values():
            if series := dirs.get(target):
                return series
            for existing_name, series in dirs.items():
                if existing_name.lower() == target_lower:
                    return series

        return []

    async def _get_relative(
        self, *, gallery: GalleryCbzFile | None = None, gallery_id: int | None = None
    ) -> tuple[list[GalleryCbzFile], int]:
        if gallery is None and gallery_id is None:
            raise ValueError
        if gallery_id:
            gallery = await self.get_chapter_file(gallery_id)
        if gallery is None:
            raise ValueError

        info = await gallery.get_info()
        series_name = (info.get("folder") or "").lower().strip()
        if not series_name:
            raise ValueError
        series = await self.get_gallery_series(series_name)
        if not series or gallery not in series:
            raise ValueError

        # already sorted during import
        current_index = series.index(gallery)
        return series, current_index

    async def get_next_chapter(
        self, *, gallery: GalleryCbzFile | None = None, gallery_id: int | None = None
    ) -> GalleryCbzFile | None:
        """Get the next chapter file after the given gallery."""
        try:
            series, current_index = await self._get_relative(gallery=gallery, gallery_id=gallery_id)
            if current_index == -1 or current_index >= len(series) - 1:
                return None
            return series[current_index + 1]
        except ValueError:
            return None

    async def get_prev_chapter(
        self, *, gallery: GalleryCbzFile | None = None, gallery_id: int | None = None
    ) -> GalleryCbzFile | None:
        """Get the previous chapter file before the given gallery."""
        try:
            series, current_index = await self._get_relative(gallery=gallery, gallery_id=gallery_id)
            if current_index <= 0:
                return None
            return series[current_index - 1]
        except ValueError:
            return None


GalleryScanner = _GalleryScanner(Config.gallery_path)


def clean_title(manga_title: str) -> str:
    edited_title = re.sub(r"\[.*?]", "", manga_title).strip()
    edited_title = re.sub(r"\(.*?\)", "", edited_title).strip()
    edited_title = re.sub(r"\{.*?\}", "", edited_title).strip()
    return edited_title


def _normalize_folder_key(value: str) -> str:
    return " ".join(value.lower().split())


_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
_MAX_DIR_NAME_BYTES = 240


def _sanitize_dir_name(name: str) -> str:
    candidate = name.strip(" .")
    if not candidate:
        return ""
    if candidate.lower() in _WINDOWS_RESERVED_NAMES:
        candidate = f"{candidate}_"
    encoded = candidate.encode("utf-8")
    if len(encoded) > _MAX_DIR_NAME_BYTES:
        candidate = encoded[:_MAX_DIR_NAME_BYTES].decode("utf-8", errors="ignore").strip(" .")
    return candidate


def remove_special_characters(text: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1F]', "", text)
    # keep only Unicode letters, digits, spaces, and CJK characters
    cleaned = re.sub(r"[^\w\s\u4e00-\u9fff\u3040-\u30ff]", "", cleaned)
    # collapse repeated whitespace left after stripping punctuation
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip(" .")


_TITLE_COUNTER_SUFFIX = (
    r"(?:\s+(?:vol\.?|volume|ch\.?|chapter|part|sono)\s*[-#.]?\s*(\d+)"
    r"|\s+dai\s*(\d+)\s*-?\s*wa\b"
    r"|\s*[-+=]?(\d+)(?:[-+=]|[\s-]*(?:satsume|shame|jikanme|kame|hatsume|ninme)\b|冊目|[巻話])?)"
)
_TITLE_PARSE_PATTERN = re.compile(
    rf"^(.*?){_TITLE_COUNTER_SUFFIX}?(?:\s*~([^~]+)~)?(?:\s*\|\s*(.+?)(?:\s*[-+=]?(\d+)[-+=]?)?)?$",
    re.IGNORECASE,
)
_TRAILING_COUNTER_PATTERN = re.compile(
    r"(?:\s+(?:vol\.?|volume|ch\.?|chapter|part|sono)\s*[-#.]?\s*\d+"
    r"|\s+dai\s*\d+\s*-?\s*wa\b"
    r"|\s*[-+=]?\d+(?:[\s-]*(?:satsume|shame|jikanme|kame|hatsume|ninme)\b|冊目|[巻話]))$",
    re.IGNORECASE,
)


def _strip_title_counter(text: str) -> str:
    return _TRAILING_COUNTER_PATTERN.sub("", text).strip()


def parse_manga_title(title: str) -> ParsedMangaTitle:
    title = title.strip()
    match = _TITLE_PARSE_PATTERN.match(title)
    if match:
        main_title = match.group(1).strip()
        chapter_number_main: str | None = match.group(2) or match.group(3) or match.group(4)
        english_title: str | None = match.group(6).strip() if match.group(6) else None
        chapter_title: str = match.group(5).strip() if match.group(5) else (english_title or main_title)
        chapter_number_end: str | None = match.group(7)
        chapter_number = int(chapter_number_main or chapter_number_end or 1)

        return {
            "main_title": main_title,
            "chapter_number": chapter_number,
            "chapter_title": chapter_title,
            "english_title": english_title,
        }

    return {
        "main_title": title,
        "chapter_number": 1,
        "chapter_title": title,
        "english_title": None,
    }


def clean_and_parse_title(title: str) -> ParsedMangaTitle:
    """Clean and parse the manga title to extract structured information."""
    cleaned_title = clean_title(title)
    return parse_manga_title(cleaned_title)


def split_and_clean(content: str) -> list[str]:
    return [t.strip() for t in content.split("|") if t.strip()]


def _title_keys(text: str | None) -> set[str]:
    if not text:
        return set()
    keys: set[str] = set()
    for variant in (text, _strip_title_counter(text)):
        for normalized in (remove_special_characters(variant).lower(), _normalize_folder_key(variant)):
            if normalized:
                keys.add(normalized)
    return keys


async def _find_dirs_by_title(
    gallery_title: ParsedMangaTitle,
    lang: str,
    all_dirs: dict[_Language, dict[_TitleDir, list[GalleryCbzFile]]],
) -> list[tuple[_TitleDir, list[GalleryCbzFile]]]:
    if all_dirs is GalleryScanner._gallery_dirs:
        return await GalleryScanner.find_matching_dirs(gallery_title, lang)

    lang_dirs = all_dirs.get(lang, {})
    if not lang_dirs:
        return []

    main_keys = _title_keys(gallery_title["main_title"])
    if main_keys:
        direct = [(name, files) for name, files in lang_dirs.items() if files and (_title_keys(name) & main_keys)]
        if direct:
            return direct

    eng_keys = _title_keys(gallery_title.get("english_title"))
    if not eng_keys:
        return []

    candidates = [(name, files) for name, files in lang_dirs.items() if files]
    if not candidates:
        return []

    all_files = [f for _, files in candidates for f in files]
    infos = await asyncio.gather(*(f.get_info() for f in all_files), return_exceptions=True)

    matched: list[tuple[_TitleDir, list[GalleryCbzFile]]] = []
    offset = 0
    for name, files in candidates:
        slice_infos = infos[offset : offset + len(files)]
        offset += len(files)
        for info in slice_infos:
            if isinstance(info, BaseException):
                continue
            series_keys = _title_keys(info.get("series"))
            if series_keys & eng_keys:
                matched.append((name, files))
                break
    return matched


async def _make_gallery_path(
    gallery_title: ParsedMangaTitle,
    gallery_language: str,
) -> Path:
    """Create the gallery path based on the gallery information."""
    base_path = Path(Config.gallery_path) / gallery_language
    main_title = gallery_title["main_title"]

    if gallery_language not in SUPPORTED_LANGUAGES:
        raise UnsupportedLanguageError(
            f"Unsupported gallery language: {gallery_language}. "
            f"Supported languages are: {', '.join(SUPPORTED_LANGUAGES)}."
        )

    clean_title = remove_special_characters(main_title).lower()
    for path_variant in (clean_title, _normalize_folder_key(main_title)):
        if not path_variant:
            continue
        gallery_dir = await GalleryScanner.contains(gallery_language, path_variant)
        if gallery_dir:
            return gallery_dir.path

    all_dirs = await GalleryScanner.gallery_dirs()
    eng_matches = await _find_dirs_by_title(gallery_title, gallery_language, all_dirs)
    if eng_matches:
        return base_path / eng_matches[0][0]

    if not clean_title:
        raise ValueError("gallery title is empty after sanitization")

    return base_path / _sanitize_dir_name(clean_title)


@overload
async def make_gallery_path(
    *,
    gallery_title: ParsedMangaTitle,
    gallery_language: str,
    cache: Literal[False] = False,
) -> Path: ...


@overload
async def make_gallery_path(
    *,
    gallery_title: ParsedMangaTitle,
    gallery_language: str,
    cache: Literal[True],
) -> tuple[Path, Callable[[], Coroutine[None, None, None]]]: ...


async def make_gallery_path(
    *,
    gallery_title: ParsedMangaTitle,
    gallery_language: str,
    cache: bool = False,
) -> Path | tuple[Path, Callable[[], Coroutine[None, None, None]]]:
    """Create the gallery path based on the gallery information."""
    ret = await _make_gallery_path(gallery_title, gallery_language)
    if cache:
        return ret, GalleryScanner.add_gallery_dir(gallery_language, ret.name)
    return ret


async def _check_file_status(
    gallery_id: int,
    gallery_path: Path,
    gallery_title: ParsedMangaTitle | None = None,
    gallery_language: str | None = None,
) -> FileStatus:
    existing_cbz = await GalleryScanner.get_chapter_file(gallery_id)
    if existing_cbz is not None and existing_cbz.path.exists():
        return FileStatus.CONVERTED

    if not gallery_path.exists():
        return FileStatus.NOT_FOUND

    series_dir = gallery_path
    cbz_path = series_dir / f"{gallery_id}.cbz"
    if cbz_path.exists():
        return FileStatus.CONVERTED

    raw_dir = series_dir / str(gallery_id)
    if not raw_dir.exists():
        if gallery_title and gallery_language:
            main_title = gallery_title["main_title"]
            target_keys = _title_keys(main_title)
            if target_keys:
                current_resolved = os.path.normcase(str(series_dir.resolve()))
                lang_dirs = (await GalleryScanner.gallery_dirs()).get(gallery_language, {})
                for existing_name, files in lang_dirs.items():
                    if not files or not (_title_keys(existing_name) & target_keys):
                        continue
                    candidate_resolved = os.path.normcase(str(files[0].path.parent.resolve()))
                    if candidate_resolved == current_resolved:
                        continue
                    return FileStatus.AVAILABLE

        return FileStatus.NOT_FOUND

    return FileStatus.MISSING


@overload
async def check_file_status(
    gallery_id: int,
    *,
    gallery_title: ParsedMangaTitle,
    gallery_language: str,
    gallery_path: None = None,
) -> FileStatus: ...


@overload
async def check_file_status(
    gallery_id: int,
    *,
    gallery_path: Path,
    gallery_title: None = None,
    gallery_language: None = None,
) -> FileStatus: ...


async def check_file_status(
    gallery_id: int,
    *,
    gallery_title: ParsedMangaTitle | None = None,
    gallery_language: str | None = None,
    gallery_path: Path | None = None,
) -> FileStatus:
    """Check if a gallery is already downloaded based on its ID and title."""
    if not gallery_path:
        if not gallery_language or not gallery_title:
            raise ValueError("gallery_language and gallery_title must be provided if gallery_path is not.")
        gallery_path = await make_gallery_path(gallery_title=gallery_title, gallery_language=gallery_language)

    result = await _check_file_status(gallery_id, gallery_path, gallery_title, gallery_language)

    if (
        result == FileStatus.NOT_FOUND
        and gallery_title
        and gallery_language
        and await _check_other_languages(gallery_title, gallery_language)
    ):
        return FileStatus.IN_DIFF_LANG

    return result


async def check_file_status_gallery(gallery_info: GalleryDetailResponse) -> FileStatus:
    """Check if a gallery is already downloaded based on its information."""
    raw_title = (
        gallery_info["title"].get("english")
        or gallery_info["title"].get("japanese")
        or gallery_info["title"].get("pretty")
        or ""
    )
    gallery_title = clean_and_parse_title(raw_title)

    languages = [
        t["name"] for t in gallery_info.get("tags", []) if t.get("type") == "language" and t.get("name") != "translated"
    ]
    gallery_language = languages[0] if languages else "english"

    gallery_path = await make_gallery_path(gallery_title=gallery_title, gallery_language=gallery_language)

    result = await _check_file_status(
        gallery_info["id"],
        gallery_path=gallery_path,
        gallery_title=gallery_title,
        gallery_language=gallery_language,
    )

    if result == FileStatus.MISSING and gallery_path.exists() and gallery_path.is_dir():
        img_dir = gallery_path / str(gallery_info["id"])
        if img_dir.exists() and img_dir.is_dir():
            pages = gallery_info.get("pages", [])
            if not pages or not all(image.get("path") for image in pages):
                return FileStatus.MISSING

            expected_files: list[Path] = []
            for img_idx, image in enumerate(pages, start=1):
                page_num = resolve_page_number(image.get("number"), img_idx)
                ext = Path(image["path"]).suffix.lstrip(".").lower() or "jpg"
                expected_files.append(img_dir / f"{page_num}.{ext}")

            def _non_empty_file_flags(paths: list[Path]) -> list[bool]:
                flags: list[bool] = []
                for f in paths:
                    try:
                        flags.append(f.is_file() and f.stat().st_size > 0)
                    except OSError:
                        flags.append(False)
                return flags

            existing = await asyncio.to_thread(_non_empty_file_flags, expected_files)
            if all(existing):
                return FileStatus.COMPLETED
            elif any(existing):
                return FileStatus.MISSING

    elif (
        result == FileStatus.NOT_FOUND
        and gallery_title
        and gallery_language
        and await _check_other_languages(gallery_title, gallery_language)
    ):
        return FileStatus.IN_DIFF_LANG

    return result


def rewrite_cbz_comic_info(
    cbz_path: Path,
    info: GalleryDetailResponse,
    info_file: Path | None = None,
) -> int:
    """atomically replace ComicInfo.xml in an existing CBZ without re-downloading images"""
    if not cbz_path.exists():
        raise FileNotFoundError(f"CBZ file does not exist: {cbz_path}")

    tmp_path = cbz_path.with_suffix(cbz_path.suffix + ".tmp")
    total_images = 0
    folder = cbz_path.parent.name

    try:
        with zipfile.ZipFile(cbz_path, "r") as src_zip:
            if "ComicInfo.xml" in src_zip.namelist():
                try:
                    existing_xml = ComicInfoXML.from_string(src_zip.read("ComicInfo.xml").decode("utf-8"))
                    if existing_xml.folder:
                        folder = existing_xml.folder
                except Exception as e:
                    logger.warning("failed to read existing ComicInfo.xml from %s: %s", cbz_path, e)

            with zipfile.ZipFile(tmp_path, "w") as dst_zip:
                for entry in src_zip.infolist():
                    if entry.filename == "ComicInfo.xml":
                        continue
                    data = src_zip.read(entry.filename)
                    dst_zip.writestr(entry, data)
                    if _is_supported_image(entry.filename):
                        total_images += 1

                if total_images == 0:
                    raise ValueError(f"no supported image files found in CBZ {cbz_path}")

                with dst_zip.open("ComicInfo.xml", "w") as f:
                    xml_writer = XMLIOWriter()
                    xml_writer.from_gallery_info(info, folder=folder, page_count=total_images)
                    xml_writer.write_to_file(f)

        tmp_path.replace(cbz_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    if info_file is not None and info_file.exists():
        info_file.unlink(missing_ok=True)

    return total_images


async def find_series_match(
    gallery_title: ParsedMangaTitle,
    gallery_language: str,
) -> SeriesMatchResult | None:
    """find an exact-normalized local series folder matching main_title or english_title across languages"""
    await GalleryScanner._ensure_scanned()
    return GalleryScanner._build_series_match_from_index(gallery_title, gallery_language.strip().lower())


async def _check_other_languages(gallery_title: ParsedMangaTitle, current_language: str) -> bool:
    """Helper function to check if gallery exists in other languages."""
    other_languages = [lang for lang in SUPPORTED_LANGUAGES if lang != current_language]

    for lang in other_languages:
        if await GalleryScanner.find_matching_dirs(gallery_title, lang):
            return True

    return False
